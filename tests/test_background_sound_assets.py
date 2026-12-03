from __future__ import annotations

import hashlib

import pytest

from app.voice.livekit_ambience import LiveKitAmbience, SOUND_ASSETS


def test_none_preset_does_not_load_or_enable_background_audio() -> None:
    ambience = LiveKitAmbience("none")

    assert ambience.load_pcm() == b""
    with pytest.raises(ValueError, match="does not have an audio asset"):
        _ = ambience.asset_path


@pytest.mark.parametrize(
    ("preset", "expected_file"),
    [
        ("cafe", "cafe.wav"),
        ("office", "office.wav"),
        ("restaurant", "restaurant.wav"),
        ("street", "street.wav"),
    ],
)
def test_each_preset_loads_its_own_asset(preset: str, expected_file: str) -> None:
    ambience = LiveKitAmbience(preset)

    assert SOUND_ASSETS[preset] == expected_file
    assert ambience.asset_path.name == expected_file
    assert ambience.load_pcm()


def test_all_background_presets_have_distinct_audio_content() -> None:
    fingerprints = {
        preset: hashlib.sha256(LiveKitAmbience(preset).load_pcm()).hexdigest()
        for preset in ("cafe", "office", "restaurant", "street")
    }

    assert len(set(fingerprints.values())) == 4
