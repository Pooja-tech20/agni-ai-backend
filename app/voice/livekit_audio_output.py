"""
Agni AI - LiveKit Audio Output

Publishes PCM speech through LiveKit. Optional pitch-preserving tempo
processing is performed by one FFmpeg process per response, not per chunk.
"""

from __future__ import annotations

import asyncio
import math
import shutil

from livekit import rtc

from app.voice.tts_provider import TTSAudioChunk


class LiveKitAudioOutput:
    """Publish synthesized speech and preserve hard-interruption behavior."""

    def __init__(
        self,
        sample_rate: int,
        channels: int = 1,
        speech_speed: float = 1.0,
        ffmpeg_path: str | None = None,
    ) -> None:
        self.sample_rate = sample_rate
        self.channels = channels

        try:
            speed = float(speech_speed)
        except (TypeError, ValueError) as exc:
            raise ValueError("speech_speed must be a number between 0.5 and 2.0") from exc

        if not math.isfinite(speed) or not 0.5 <= speed <= 2.0:
            raise ValueError("speech_speed must be between 0.5 and 2.0")

        self.speech_speed = speed
        self.ffmpeg_path = ffmpeg_path or shutil.which("ffmpeg")

        if self.speech_speed != 1.0 and not self.ffmpeg_path:
            raise RuntimeError(
                "FFmpeg is required for Speech Speed values other than 1.0. "
                "Install a compatible FFmpeg build and make it available on PATH."
            )

        self.audio_source = rtc.AudioSource(
            sample_rate=self.sample_rate,
            num_channels=self.channels,
        )
        self.audio_track = rtc.LocalAudioTrack.create_audio_track(
            "voice-output",
            self.audio_source,
        )

        self._capture_tasks: set[asyncio.Task[None]] = set()
        self._hard_interrupted = False
        self._tempo_process: asyncio.subprocess.Process | None = None
        self._tempo_reader_task: asyncio.Task[None] | None = None
        self._processor_aborted = False

    async def publish(
        self,
        participant: rtc.LocalParticipant,
    ) -> rtc.LocalTrackPublication:
        return await participant.publish_track(self.audio_track)

    def begin_response(self) -> None:
        """Allow audio from a new response after any prior interruption."""
        self._hard_interrupted = False

    async def _capture_pcm(self, data: bytes) -> None:
        if not data or self._hard_interrupted:
            return

        if len(data) % (2 * self.channels):
            raise ValueError("Processed PCM data is not aligned to complete audio samples")

        frame = rtc.AudioFrame(
            data=data,
            sample_rate=self.sample_rate,
            num_channels=self.channels,
            samples_per_channel=len(data) // 2 // self.channels,
        )

        capture_task = asyncio.create_task(
            self.audio_source.capture_frame(frame)
        )
        self._capture_tasks.add(capture_task)

        try:
            await asyncio.shield(capture_task)
        finally:
            if capture_task.done():
                self._capture_tasks.discard(capture_task)
                if self._hard_interrupted:
                    self.audio_source.clear_queue()
            else:
                def finish_capture(task: asyncio.Task[None]) -> None:
                    self._capture_tasks.discard(task)
                    if self._hard_interrupted:
                        self.audio_source.clear_queue()
                capture_task.add_done_callback(finish_capture)

        if self._hard_interrupted:
            self.audio_source.clear_queue()

    async def _read_tempo_output(self) -> None:
        process = self._tempo_process
        if process is None or process.stdout is None:
            return

        pending = b""
        while True:
            data = await process.stdout.read(3200)
            if not data:
                break
            if self._hard_interrupted:
                return

            data = pending + data
            aligned_length = len(data) - (len(data) % (2 * self.channels))
            if aligned_length:
                await self._capture_pcm(data[:aligned_length])
            pending = data[aligned_length:]

        if pending and not self._hard_interrupted:
            raise RuntimeError("FFmpeg returned incomplete PCM sample data")

    async def _cleanup_tempo_process(self, *, abort: bool) -> None:
        process = self._tempo_process
        reader = self._tempo_reader_task

        if process is None:
            return

        if abort and process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass

        if process.stdin is not None and not process.stdin.is_closing():
            process.stdin.close()

        if reader is not None:
            if abort and not reader.done():
                reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)

        if process.returncode is None:
            try:
                await asyncio.wait_for(process.wait(), timeout=8.0)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()

        self._tempo_process = None
        self._tempo_reader_task = None

    async def _ensure_tempo_process(self) -> asyncio.subprocess.Process:
        if self._tempo_process is not None:
            reader_failed = (
                self._tempo_reader_task is not None
                and self._tempo_reader_task.done()
                and not self._tempo_reader_task.cancelled()
                and self._tempo_reader_task.exception() is not None
            )
            if (
                self._tempo_process.returncode is None
                and not self._processor_aborted
                and not reader_failed
            ):
                return self._tempo_process
            await self._cleanup_tempo_process(abort=True)
            if reader_failed:
                raise RuntimeError("Speech tempo processor output reader failed")

        if not self.ffmpeg_path:
            raise RuntimeError("FFmpeg executable is unavailable")

        process = await asyncio.create_subprocess_exec(
            self.ffmpeg_path,
            "-hide_banner",
            "-loglevel", "error",
            "-f", "s16le",
            "-ar", str(self.sample_rate),
            "-ac", str(self.channels),
            "-i", "pipe:0",
            "-af", f"atempo={self.speech_speed:.2f}",
            "-flush_packets", "1",
            "-f", "s16le",
            "-acodec", "pcm_s16le",
            "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        self._tempo_process = process
        self._processor_aborted = False
        self._tempo_reader_task = asyncio.create_task(
            self._read_tempo_output()
        )
        return process

    async def send_chunk(self, audio_chunk: TTSAudioChunk) -> None:
        if audio_chunk.channels != self.channels:
            raise ValueError(
                "TTS audio channel count does not match LiveKit audio output configuration"
            )
        if audio_chunk.encoding != "pcm_s16le":
            raise ValueError(
                "LiveKit audio output currently expects PCM 16-bit little-endian audio"
            )
        if audio_chunk.sample_rate != self.sample_rate:
            raise ValueError(
                f"TTS sample rate {audio_chunk.sample_rate} does not match "
                f"LiveKit output sample rate {self.sample_rate}"
            )
        if self._hard_interrupted or not audio_chunk.data:
            return

        if self.speech_speed == 1.0:
            await self._capture_pcm(audio_chunk.data)
            return

        process = await self._ensure_tempo_process()
        if self._hard_interrupted:
            await self._cleanup_tempo_process(abort=True)
            return
        if process.stdin is None:
            raise RuntimeError("FFmpeg stdin pipe is unavailable")

        try:
            process.stdin.write(audio_chunk.data)
            await process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as exc:
            await self._cleanup_tempo_process(abort=True)
            raise RuntimeError("Speech tempo processor stopped unexpectedly") from exc

    async def wait_for_playout(self) -> None:
        """Flush the current response's tempo processor, then await playback."""
        if self._tempo_process is not None:
            process = self._tempo_process
            reader = self._tempo_reader_task

            if process.stdin is not None and not process.stdin.is_closing():
                process.stdin.close()

            try:
                if reader is not None:
                    await reader

                return_code = await process.wait()
            except BaseException:
                await self._cleanup_tempo_process(abort=True)
                raise
            else:
                self._tempo_process = None
                self._tempo_reader_task = None
                self._processor_aborted = False

                if return_code != 0 and not self._hard_interrupted:
                    raise RuntimeError(
                        f"FFmpeg speech tempo processing failed (exit code {return_code})"
                    )

        if not self._hard_interrupted:
            await self.audio_source.wait_for_playout()

    def interrupt(self) -> None:
        """Immediately discard queued audio and terminate response processing."""
        self._hard_interrupted = True
        self._processor_aborted = True
        self.audio_source.clear_queue()

        process = self._tempo_process
        if process is not None and process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass

        reader = self._tempo_reader_task
        if reader is not None and not reader.done():
            reader.cancel()

    async def close(self) -> None:
        """Stop processing and release the LiveKit audio source."""
        self._hard_interrupted = True
        await self._cleanup_tempo_process(abort=True)

        if self._capture_tasks:
            await asyncio.gather(
                *tuple(self._capture_tasks),
                return_exceptions=True,
            )

        self.audio_source.clear_queue()
        await self.audio_source.aclose()
