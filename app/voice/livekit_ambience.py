"""Loop a selected ambient WAV on a dedicated LiveKit audio track."""
from __future__ import annotations

import asyncio
import wave
from pathlib import Path

from livekit import rtc


SOUND_NAMES = {"office", "restaurant", "cafe", "street"}
DEFAULT_ASSET_DIR = Path(__file__).resolve().parents[2] / "assets" / "background_sounds"


class LiveKitAmbience:
    """Publish low-level ambient audio as a separate, continuously looping track."""

    def __init__(
        self,
        sound: str,
        *,
        asset_dir: Path | str | None = None,
        sample_rate: int = 16_000,
        channels: int = 1,
        frame_ms: int = 20,
        gain: float = 0.18,
    ) -> None:
        self.sound = (sound or "none").strip().lower()
        if self.sound not in SOUND_NAMES | {"none"}:
            raise ValueError(f"Unsupported background sound: {sound}")
        self.asset_dir = Path(asset_dir) if asset_dir else DEFAULT_ASSET_DIR
        self.sample_rate = sample_rate
        self.channels = channels
        self.frame_ms = frame_ms
        self.gain = max(0.0, min(float(gain), 1.0))
        self.source: rtc.AudioSource | None = None
        self.track: rtc.LocalAudioTrack | None = None
        self.task: asyncio.Task | None = None
        self._pcm: bytes | None = None
        self._closed = False

    def _load_audio(self) -> bytes:
        path = self.asset_dir / f"{self.sound}.wav"
        if not path.is_file():
            raise FileNotFoundError(f"Background sound asset not found: {path}")
        with wave.open(str(path), "rb") as wav:
            if wav.getnchannels() != self.channels:
                raise ValueError(f"{path.name} must be {self.channels}-channel audio")
            if wav.getsampwidth() != 2:
                raise ValueError(f"{path.name} must be 16-bit PCM")
            if wav.getframerate() != self.sample_rate:
                raise ValueError(f"{path.name} must be {self.sample_rate} Hz")
            pcm = wav.readframes(wav.getnframes())
        if not pcm:
            raise ValueError(f"Background sound asset is empty: {path}")
        if self.gain < 1.0:
            import array
            samples = array.array("h")
            samples.frombytes(pcm)
            for index, sample in enumerate(samples):
                samples[index] = max(-32768, min(32767, int(sample * self.gain)))
            pcm = samples.tobytes()
        return pcm

    async def start(self, participant: rtc.LocalParticipant) -> str | None:
        if self.sound == "none":
            return None
        self._pcm = self._load_audio()
        self.source = rtc.AudioSource(self.sample_rate, self.channels)
        self.track = rtc.LocalAudioTrack.create_audio_track(
            f"background-{self.sound}", self.source
        )
        publication = await participant.publish_track(self.track)
        self.task = asyncio.create_task(self._loop_audio(), name="agni-background-audio")
        return publication.sid

    async def _loop_audio(self) -> None:
        assert self.source is not None and self._pcm is not None
        samples_per_frame = self.sample_rate * self.frame_ms // 1000
        bytes_per_frame = samples_per_frame * self.channels * 2
        offset = 0
        try:
            while not self._closed:
                if offset + bytes_per_frame > len(self._pcm):
                    remaining = self._pcm[offset:]
                    chunk = remaining + self._pcm[:bytes_per_frame - len(remaining)]
                    offset = bytes_per_frame - len(remaining)
                else:
                    chunk = self._pcm[offset:offset + bytes_per_frame]
                    offset += bytes_per_frame
                frame = rtc.AudioFrame(
                    data=chunk,
                    sample_rate=self.sample_rate,
                    num_channels=self.channels,
                    samples_per_channel=samples_per_frame,
                )
                await self.source.capture_frame(frame)
                await asyncio.sleep(self.frame_ms / 1000)
        except asyncio.CancelledError:
            raise

    async def close(self) -> None:
        self._closed = True
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        if self.source is not None:
            self.source.clear_queue()
            await self.source.aclose()
            self.source = None
        self.track = None
        self._pcm = None
