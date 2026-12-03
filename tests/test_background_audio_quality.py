from __future__ import annotations

import array

import pytest

from app.voice.livekit_audio_output import _crossfade_loop_pcm


def test_crossfade_loop_shortens_loop_by_overlap_and_keeps_pcm_aligned() -> None:
    sample_rate = 1_000
    samples = array.array("h", [1000] * 1_000 + [-1000] * 1_000)
    result = _crossfade_loop_pcm(
        samples.tobytes(), sample_rate=sample_rate, channels=1, crossfade_ms=100
    )
    output = array.array("h")
    output.frombytes(result)
    assert len(output) == 1_900
    assert len(result) % 2 == 0


def test_crossfade_blends_end_into_start_without_hard_loop_jump() -> None:
    samples = array.array("h", [12000] * 900 + [-12000] * 100)
    result = _crossfade_loop_pcm(
        samples.tobytes(), sample_rate=1_000, channels=1, crossfade_ms=100
    )
    output = array.array("h")
    output.frombytes(result)
    assert output[0] == -12000
    assert output[99] == 12000
    assert abs(output[100] - output[99]) < 300


def test_crossfade_rejects_misaligned_pcm() -> None:
    with pytest.raises(ValueError, match="not aligned"):
        _crossfade_loop_pcm(bytes([0]), sample_rate=16_000, channels=1)


def test_crossfade_is_noop_for_too_short_pcm() -> None:
    pcm = array.array("h", [1, 2, 3]).tobytes()
    assert _crossfade_loop_pcm(pcm, sample_rate=16_000, channels=1) == pcm