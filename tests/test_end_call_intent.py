from app.voice.openai_llm_provider import _is_explicit_end_call_request


def test_explicit_goodbye_forces_end_call():
    assert _is_explicit_end_call_request("Goodbye")
    assert _is_explicit_end_call_request("Okay, goodbye!")
    assert _is_explicit_end_call_request("Thank you, bye.")
    assert _is_explicit_end_call_request("Please end the call")
    assert _is_explicit_end_call_request("Hang up now")


def test_hindi_and_marathi_farewells_force_end_call():
    assert _is_explicit_end_call_request("अलविदा")
    assert _is_explicit_end_call_request("कॉल बंद करो")
    assert _is_explicit_end_call_request("आता फोन ठेवतो")


def test_non_farewell_does_not_force_end_call():
    assert not _is_explicit_end_call_request("Thank you for explaining that")
    assert not _is_explicit_end_call_request("I heard someone say goodbye")
    assert not _is_explicit_end_call_request("Can you tell me how to end the call?")
    assert not _is_explicit_end_call_request("Don't say goodbye")
    assert not _is_explicit_end_call_request("")
