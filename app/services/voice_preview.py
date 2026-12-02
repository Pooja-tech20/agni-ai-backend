
"""Multilingual, gender-aware voice preview generation and caching."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import tempfile
import wave
from pathlib import Path

from app.voice.elevenlabs_tts_provider import ElevenLabsTTSProvider
from app.voice.voice_registry import VoiceProfile


CACHE_DIR = Path("uploads/voice_previews")


# English is gender-neutral.
ENGLISH_PREVIEW_TEXT = (
    "Hello! Welcome to Jeeva AI. "
    "I am your AI voice assistant. "
    "How can I help you today?"
)


# Gender-specific multilingual preview samples.
PREVIEW_TEXTS = {
    "english": {
        "male": ENGLISH_PREVIEW_TEXT,
        "female": ENGLISH_PREVIEW_TEXT,
    },

    "hindi": {
        "male": (
            "नमस्ते! जीवा एआई में आपका स्वागत है। "
            "मैं आपका एआई सहायक हूँ। "
            "आज मैं आपकी क्या मदद कर सकता हूँ?"
        ),
        "female": (
            "नमस्ते! जीवा एआई में आपका स्वागत है। "
            "मैं आपकी एआई सहायिका हूँ। "
            "आज मैं आपकी क्या मदद कर सकती हूँ?"
        ),
    },

    "marathi": {
        "male": (
            "नमस्कार! जीवा एआयमध्ये तुमचे स्वागत आहे. "
            "मी तुमचा सहाय्यक आहे. "
            "मी तुम्हाला कशी मदत करू शकतो?"
        ),
        "female": (
            "नमस्कार! जीवा एआयमध्ये तुमचे स्वागत आहे. "
            "मी तुमची सहाय्यिका आहे. "
            "मी तुम्हाला कशी मदत करू शकते?"
        ),
    },

    "hinglish": {
        "male": (
            "Hello! Jeeva AI में आपका स्वागत है। "
            "मैं आपका AI voice assistant हूँ। "
            "बताइए, मैं आपकी कैसे help कर सकता हूँ?"
        ),
        "female": (
            "Hello! Jeeva AI में आपका स्वागत है। "
            "मैं आपकी AI voice assistant हूँ। "
            "बताइए, मैं आपकी कैसे help कर सकती हूँ?"
        ),
    },
}


# Retain the original English sample for backward compatibility.
PREVIEW_TEXT = ENGLISH_PREVIEW_TEXT

SUPPORTED_PREVIEW_LANGUAGES = frozenset(PREVIEW_TEXTS)

PREVIEW_TIMEOUT = 30
MAX_PCM_BYTES = 16_000 * 2 * 30

_preview_lock = asyncio.Lock()


def _get_preview_text(
    language: str,
    gender: str,
) -> str:
    """Resolve preview text using language and voice gender."""

    language = language.strip().lower()
    gender = gender.strip().lower()

    if language not in SUPPORTED_PREVIEW_LANGUAGES:
        raise ValueError("Unsupported preview language.")

    if gender not in {"male", "female"}:
        raise ValueError("Unsupported voice gender.")

    return PREVIEW_TEXTS[language][gender]


def _cache_path(
    provider: ElevenLabsTTSProvider,
    sample_text: str = PREVIEW_TEXT,
) -> Path:
    config = json.dumps(
        {
            "voice": provider.voice_id,
            "model": provider.model_id,
            "format": provider.output_format,
            "text": sample_text,
        },
        sort_keys=True,
    )

    cache_key = hashlib.sha256(
        config.encode("utf-8")
    ).hexdigest()

    return CACHE_DIR / f"{cache_key}.wav"


def _pcm_to_wav(pcm_audio: bytes) -> bytes:
    if not pcm_audio or len(pcm_audio) % 2:
        raise RuntimeError("Invalid PCM preview audio.")

    buffer = io.BytesIO()

    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16_000)
        wav.writeframes(pcm_audio)

    return buffer.getvalue()


async def _generate_audio(
    provider: ElevenLabsTTSProvider,
    sample_text: str = PREVIEW_TEXT,
) -> bytes:
    pcm_audio = bytearray()

    async for chunk in provider.synthesize(sample_text):
        if (
            chunk.sample_rate != 16_000
            or chunk.channels != 1
            or chunk.encoding != "pcm_s16le"
        ):
            raise RuntimeError(
                "Unsupported preview audio format."
            )

        pcm_audio.extend(chunk.data)

        if len(pcm_audio) > MAX_PCM_BYTES:
            raise RuntimeError(
                "Preview audio exceeds size limit."
            )

    return _pcm_to_wav(bytes(pcm_audio))


def _save_cache(path: Path, audio: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)

    temp_path = None

    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent,
            delete=False,
        ) as temp:
            temp_path = Path(temp.name)
            temp.write(audio)

        os.replace(temp_path, path)

    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


async def get_voice_preview(
    voice: VoiceProfile,
    language: str = "english",
) -> bytes:
    language = language.strip().lower()

    if language not in SUPPORTED_PREVIEW_LANGUAGES:
        raise ValueError("Unsupported preview language.")

    if language not in voice.languages:
        raise ValueError(
            "Selected voice does not support this language."
        )

    if voice.provider != "elevenlabs":
        raise ValueError("Unsupported voice provider.")

    if not voice.provider_voice_id:
        raise ValueError("Voice is not configured.")

    # Resolve gender-specific text from the existing voice registry.
    sample_text = _get_preview_text(
        language=language,
        gender=voice.gender,
    )

    provider = ElevenLabsTTSProvider(
        voice_id=voice.provider_voice_id,
    )

    # Use the exact same text for caching and audio generation.
    cache_path = _cache_path(
        provider,
        sample_text=sample_text,
    )

    async with _preview_lock:
        if cache_path.is_file():
            return cache_path.read_bytes()

        audio = await asyncio.wait_for(
            _generate_audio(
                provider,
                sample_text=sample_text,
            ),
            timeout=PREVIEW_TIMEOUT,
        )

        _save_cache(cache_path, audio)

        return audio
