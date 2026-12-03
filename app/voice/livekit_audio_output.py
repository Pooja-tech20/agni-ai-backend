"""
Agni AI - LiveKit Audio Output

Publishes PCM speech through LiveKit. Optional pitch-preserving tempo
processing is performed by one FFmpeg process per response, not per chunk.
"""

from __future__ import annotations

import array
import asyncio
import logging
import math
import shutil

from livekit import rtc

from app.voice.tts_provider import TTSAudioChunk


logger = logging.getLogger(__name__)


def _crossfade_loop_pcm(
    pcm: bytes,
    *,
    sample_rate: int,
    channels: int,
    crossfade_ms: int = 100,
) -> bytes:
    """Blend the end of a PCM asset into its beginning for seamless looping."""
    if not pcm or sample_rate <= 0 or channels <= 0 or crossfade_ms <= 0:
        return pcm
    if len(pcm) % (2 * channels):
        raise ValueError("Background PCM is not aligned to complete samples")

    samples = array.array("h")
    samples.frombytes(pcm)
    total_frames = len(samples) // channels
    fade_frames = min(sample_rate * crossfade_ms // 1000, total_frames // 4)
    if fade_frames < 2:
        return pcm

    fade_values = fade_frames * channels
    tail_start = len(samples) - fade_values
    blended = array.array("h")
    for frame_index in range(fade_frames):
        fade_in = frame_index / (fade_frames - 1)
        fade_out = 1.0 - fade_in
        base = frame_index * channels
        tail_base = tail_start + base
        for channel in range(channels):
            value = (
                samples[tail_base + channel] * fade_out
                + samples[base + channel] * fade_in
            )
            blended.append(max(-32768, min(32767, round(value))))

    # Store the overlapped tail/head once, then continue after the head overlap.
    return (blended + samples[fade_values:tail_start]).tobytes()


class LiveKitAudioOutput:
    """Publish synthesized speech and preserve hard-interruption behavior."""

    def __init__(
        self,
        sample_rate: int,
        channels: int = 1,
        speech_speed: float = 1.0,
        ffmpeg_path: str | None = None,
        background_pcm: bytes | None = None,
        background_frame_ms: int = 20,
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

        self._background_pcm: bytes | None = None
        self._background_offset = 0
        self._background_frame_ms = background_frame_ms
        self._background_frame_bytes = (
            self.sample_rate * background_frame_ms // 1000 * self.channels * 2
        )
        self._speech_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=100)
        self._mixer_pending = bytearray()
        self._mixer_task: asyncio.Task[None] | None = None
        self._mixer_drain_requested = asyncio.Event()
        self._mixer_paused = asyncio.Event()
        self._mixer_resume = asyncio.Event()
        self._mixer_closed = False

        if background_frame_ms <= 0 or self._background_frame_bytes <= 0:
            raise ValueError("background_frame_ms must produce a positive audio frame")
        if background_pcm is not None:
            self.set_background_audio(background_pcm)

    def set_background_audio(self, pcm: bytes) -> None:
        """Enable background mixing before the LiveKit output track is published."""
        if self._mixer_task is not None:
            raise RuntimeError("Background audio cannot be changed after publishing")
        if (
            not pcm
            or len(pcm) % (2 * self.channels)
            or len(pcm) < self._background_frame_bytes
        ):
            raise ValueError(
                "Background audio must contain at least one aligned mixer frame "
                "of 16-bit PCM samples"
            )
        self._background_pcm = _crossfade_loop_pcm(
            bytes(pcm),
            sample_rate=self.sample_rate,
            channels=self.channels,
            crossfade_ms=100,
        )
        self._background_offset = 0

    async def publish(
        self,
        participant: rtc.LocalParticipant,
    ) -> rtc.LocalTrackPublication:
        publication = await participant.publish_track(self.audio_track)
        if self._background_pcm is not None:
            self._mixer_closed = False
            self._mixer_task = asyncio.create_task(
                self._run_background_mixer(),
                name="agni-background-audio-mixer",
            )
            self._mixer_task.add_done_callback(self._on_mixer_done)
            logger.info("Background sound mixer started on voice-output track")
        return publication

    def _on_mixer_done(self, task: asyncio.Task[None]) -> None:
        if task.cancelled() or self._mixer_closed:
            return
        error = task.exception()
        if error is not None:
            logger.error(
                "Background sound mixer stopped unexpectedly",
                exc_info=(type(error), error, error.__traceback__),
            )
        else:
            logger.error("Background sound mixer exited unexpectedly")

    def _clear_speech_queue(self) -> None:
        while True:
            try:
                self._speech_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        self._mixer_pending.clear()

    async def _capture_mixed_frame(self, speech: bytes) -> None:
        if self._background_pcm is None:
            return

        frame_bytes = self._background_frame_bytes
        start = self._background_offset
        end = start + frame_bytes
        if end <= len(self._background_pcm):
            background = self._background_pcm[start:end]
            self._background_offset = end
            if self._background_offset == len(self._background_pcm):
                self._background_offset = 0
        else:
            tail = self._background_pcm[start:]
            head_size = frame_bytes - len(tail)
            background = tail + self._background_pcm[:head_size]
            self._background_offset = head_size

        if len(speech) < frame_bytes:
            speech += b"\x00" * (frame_bytes - len(speech))
        elif len(speech) > frame_bytes:
            raise ValueError("Mixer speech frame exceeds configured frame size")

        background_samples = array.array("h")
        background_samples.frombytes(background)
        speech_samples = array.array("h")
        speech_samples.frombytes(speech)

        speech_peak = max((abs(sample) for sample in speech_samples), default=0)
        background_duck = 0.25 if speech_peak > 600 else 1.0

        mixed = array.array("h")
        for bg_sample, speech_sample in zip(background_samples, speech_samples):
            mixed_sample = round(bg_sample * background_duck) + speech_sample
            mixed.append(max(-32768, min(32767, mixed_sample)))

        frame = rtc.AudioFrame(
            data=mixed.tobytes(),
            sample_rate=self.sample_rate,
            num_channels=self.channels,
            samples_per_channel=frame_bytes // (2 * self.channels),
        )
        await self.audio_source.capture_frame(frame)

    async def _run_background_mixer(self) -> None:
        """Continuously publish ambience and mix speech into the same audio track."""
        frame_bytes = self._background_frame_bytes
        frame_seconds = self._background_frame_ms / 1000
        loop = asyncio.get_running_loop()
        next_frame_at = loop.time()

        while not self._mixer_closed:
            if (
                self._mixer_drain_requested.is_set()
                and not self._mixer_pending
                and self._speech_queue.empty()
            ):
                self._mixer_paused.set()
                await self._mixer_resume.wait()
                self._mixer_resume.clear()
                self._mixer_paused.clear()
                continue

            # Emit ambience on schedule even when no speech is queued. Waiting
            # here and sleeping below doubled idle frame spacing to ~40 ms.
            if len(self._mixer_pending) < frame_bytes:
                try:
                    self._mixer_pending.extend(self._speech_queue.get_nowait())
                except asyncio.QueueEmpty:
                    pass

            if self._hard_interrupted:
                self._clear_speech_queue()

            speech = bytes(self._mixer_pending[:frame_bytes])
            del self._mixer_pending[:frame_bytes]

            await self._capture_mixed_frame(speech)

            # Pace against a monotonic deadline so event-loop delays do not
            # accumulate into progressively larger gaps between frames.
            next_frame_at += frame_seconds
            delay = next_frame_at - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
            else:
                # Avoid a burst of catch-up frames after a missed deadline.
                next_frame_at = loop.time()

    async def _drain_mixed_playout(self) -> None:
        """Pause ambience only while the queued speech audio drains."""
        if self._mixer_task is None:
            return
        self._mixer_drain_requested.set()
        try:
            await self._mixer_paused.wait()
            await self.audio_source.wait_for_playout()
        finally:
            self._mixer_drain_requested.clear()
            self._mixer_paused.clear()
            self._mixer_resume.set()

    def begin_response(self) -> None:
        """Allow audio from a new response after any prior interruption."""
        self._hard_interrupted = False

    async def _capture_pcm(self, data: bytes) -> None:
        if not data or self._hard_interrupted:
            return

        if len(data) % (2 * self.channels):
            raise ValueError("Processed PCM data is not aligned to complete audio samples")

        if self._mixer_task is not None:
            if self._mixer_task.done():
                error = self._mixer_task.exception()
                if error is not None:
                    raise RuntimeError("Background audio mixer failed") from error
                raise RuntimeError("Background audio mixer is not running")
            await self._speech_queue.put(data)
            if self._hard_interrupted:
                self._clear_speech_queue()
            return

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
            if self._mixer_task is not None:
                await self._drain_mixed_playout()
            else:
                await self.audio_source.wait_for_playout()

    def interrupt(self) -> None:
        """Immediately discard queued audio and terminate response processing."""
        self._hard_interrupted = True
        self._processor_aborted = True
        self._clear_speech_queue()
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
        self._mixer_closed = True
        self._clear_speech_queue()
        if self._mixer_task is not None:
            self._mixer_task.cancel()
            await asyncio.gather(self._mixer_task, return_exceptions=True)
            self._mixer_task = None
        await self._cleanup_tempo_process(abort=True)

        if self._capture_tasks:
            await asyncio.gather(
                *tuple(self._capture_tasks),
                return_exceptions=True,
            )

        self.audio_source.clear_queue()
        await self.audio_source.aclose()
