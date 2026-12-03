"""Loop a selected ambient WAV on a dedicated LiveKit audio track."""
from __future__ import annotations

import array
import asyncio
import hashlib
import logging
import os
import wave
from pathlib import Path

from livekit import rtc

logger = logging.getLogger(__name__)

SOUND_ASSETS = {
    "office": "office.wav",
    "restaurant": "restaurant.wav",
    "cafe": "cafe.wav",
    "street": "street.wav",
}
SOUND_NAMES = frozenset(SOUND_ASSETS)
DEFAULT_ASSET_DIR = Path(__file__).resolve().parents[2] / "assets" / "background_sounds"


def _configured_gain() -> float:
    """Read internal playback gain; no frontend setting is required."""
    raw = os.getenv("AGNI_BACKGROUND_SOUND_GAIN", "0.45")
    try:
        gain = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("AGNI_BACKGROUND_SOUND_GAIN must be a number from 0 to 1") from exc
    if not 0.0 <= gain <= 1.0:
        raise ValueError("AGNI_BACKGROUND_SOUND_GAIN must be between 0 and 1")
    return gain


class LiveKitAmbience:
    """Load and optionally publish a looping ambient WAV."""

    def __init__(
        self,
        sound: str,
        *,
        asset_dir: Path | str | None = None,
        sample_rate: int = 16_000,
        channels: int = 1,
        frame_ms: int = 20,
        gain: float | None = None,
    ) -> None:
        self.sound = (sound or "none").strip().lower()
        if self.sound not in SOUND_NAMES | {"none"}:
            raise ValueError(f"Unsupported background sound: {sound}")
        self.asset_dir = Path(asset_dir) if asset_dir else DEFAULT_ASSET_DIR
        self.sample_rate = sample_rate
        self.channels = channels
        self.frame_ms = frame_ms
        self.gain = _configured_gain() if gain is None else float(gain)
        if not 0.0 <= self.gain <= 1.0:
            raise ValueError("Background sound gain must be between 0 and 1")
        self.source: rtc.AudioSource | None = None
        self.track: rtc.LocalAudioTrack | None = None
        self.task: asyncio.Task | None = None
        self._pcm: bytes | None = None
        self._closed = False

    @property
    def asset_path(self) -> Path:
        if self.sound not in SOUND_ASSETS:
            raise ValueError("The 'none' preset does not have an audio asset")
        return self.asset_dir / SOUND_ASSETS[self.sound]

    def _load_audio(self) -> bytes:
        path = self.asset_path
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

        samples = array.array("h")
        samples.frombytes(pcm)
        if self.gain != 1.0:
            for index, sample in enumerate(samples):
                samples[index] = max(-32768, min(32767, round(sample * self.gain)))
            pcm = samples.tobytes()

        logger.info(
            "Loaded background sound: preset=%s duration=%.2fs sample_rate=%d "
            "gain=%.2f asset=%s sha256=%s",
            self.sound,
            len(pcm) / (self.sample_rate * self.channels * 2),
            self.sample_rate,
            self.gain,
            path,
            hashlib.sha256(pcm).hexdigest()[:12],
        )
        return pcm

    def load_pcm(self) -> bytes:
        """Return gain-adjusted PCM for mixing into the existing voice-output track."""
        if self.sound == "none":
            return b""
        return self._load_audio()

    def _on_task_done(self, task: asyncio.Task) -> None:
        if task.cancelled() or self._closed:
            return
        error = task.exception()
        if error is not None:
            logger.exception(
                "Background sound '%s' publisher task stopped unexpectedly",
                self.sound,
                exc_info=(type(error), error, error.__traceback__),
            )
        else:
            logger.error("Background sound '%s' publisher task exited unexpectedly", self.sound)

    async def start(self, participant: rtc.LocalParticipant) -> str | None:
        if self.sound == "none":
            logger.info("Background sound disabled; no ambience track will be published")
            return None
        if self.task is not None:
            raise RuntimeError("Background sound publisher is already started")

        self._closed = False
        self._pcm = self.load_pcm()
        self.source = rtc.AudioSource(self.sample_rate, self.channels)
        self.track = rtc.LocalAudioTrack.create_audio_track(
            f"background-{self.sound}", self.source
        )
        try:
            publication = await participant.publish_track(self.track)
            self.task = asyncio.create_task(
                self._loop_audio(), name=f"agni-background-audio-{self.sound}"
            )
            self.task.add_done_callback(self._on_task_done)
        except Exception:
            await self.close()
            logger.exception("Failed to publish background sound '%s'", self.sound)
            raise

        logger.info(
            "Background sound '%s' published: track_sid=%s",
            self.sound,
            publication.sid,
        )
        return publication.sid

    async def _loop_audio(self) -> None:
        assert self.source is not None and self._pcm is not None
        samples_per_frame = self.sample_rate * self.frame_ms // 1000
        bytes_per_frame = samples_per_frame * self.channels * 2
        if bytes_per_frame <= 0 or len(self._pcm) < bytes_per_frame:
            raise ValueError("Background sound asset is shorter than one audio frame")

        offset = 0
        frames_sent = 0
        try:
            while not self._closed:
                end = offset + bytes_per_frame
                if end <= len(self._pcm):
                    chunk = self._pcm[offset:end]
                    offset = end
                    if offset == len(self._pcm):
                        offset = 0
                else:
                    tail = self._pcm[offset:]
                    head_size = bytes_per_frame - len(tail)
                    chunk = tail + self._pcm[:head_size]
                    offset = head_size

                frame = rtc.AudioFrame(
                    data=chunk,
                    sample_rate=self.sample_rate,
                    num_channels=self.channels,
                    samples_per_channel=samples_per_frame,
                )
                await self.source.capture_frame(frame)
                frames_sent += 1
                if frames_sent == 1 or frames_sent % 500 == 0:
                    logger.info(
                        "Background sound '%s' streaming: %d frames sent",
                        self.sound,
                        frames_sent,
                    )
                await asyncio.sleep(self.frame_ms / 1000)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Background sound '%s' audio loop failed", self.sound)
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
        logger.info("Background sound '%s' publisher closed", self.sound)
