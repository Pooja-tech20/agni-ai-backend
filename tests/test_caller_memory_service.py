from app.services.caller_memory_service import normalize_caller_number


def test_normalize_caller_number_keeps_country_prefix():
    assert normalize_caller_number("+1 (415) 555-2671") == "+14155552671"


def test_normalize_caller_number_normalizes_local_digits():
    assert normalize_caller_number("020 7946 0958") == "02079460958"


def test_normalize_caller_number_rejects_short_or_missing_values():
    assert normalize_caller_number(None) is None
    assert normalize_caller_number("12345") is None
    assert normalize_caller_number("   ") is None
