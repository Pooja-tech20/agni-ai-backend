"""Tests for tolerant normalization of persisted Call Settings."""


import pytest

from app.api.v1.sessions import _safe_call_setting_int


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, 10),
        ("", 10),
        ("   ", 10),
        (10, 10),
        ("15", 15),
        (15.0, 15),
        ("600", 600),
    ],
)
def test_safe_call_setting_int_accepts_valid_and_empty_values(value, expected):
    assert _safe_call_setting_int(
        value,
        default=10,
        minimum=1,
        maximum=600,
        setting_name="test_setting",
    ) == expected


@pytest.mark.parametrize("value", ["abc", "10.5", True, False, 0, 601, -1, 1.5])
def test_safe_call_setting_int_uses_default_for_invalid_values(value):
    assert _safe_call_setting_int(
        value,
        default=10,
        minimum=1,
        maximum=600,
        setting_name="test_setting",
    ) == 10


def test_safe_call_setting_int_uses_custom_default():
    assert _safe_call_setting_int(
        "",
        default=30,
        minimum=1,
        maximum=240,
        setting_name="max_duration.duration_minutes",
    ) == 30
