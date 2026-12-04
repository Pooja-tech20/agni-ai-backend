from app.services.knowledge.query_rewriter import resolve_simple_followup


def history(text):
    return [{"role": "user", "content": text}]


def test_local_price_rewrite():
    assert resolve_simple_followup(
        "What is its price?",
        history("Tell me about TVS Jupiter."),
    ) == "tvs jupiter price"


def test_generic_product_rewrite():
    assert resolve_simple_followup(
        "What is its weight?",
        history("Tell me about Samsung Galaxy."),
    ) == "samsung galaxy weight"


def test_ambiguous_topic():
    assert resolve_simple_followup(
        "What is its price?",
        history("Tell me about Jupiter and Activa."),
    ) is None


def test_no_history():
    assert resolve_simple_followup(
        "What is its price?", []
    ) is None


def test_explicit_topic_change():
    assert resolve_simple_followup(
        "Tell me about Honda Activa.",
        history("Tell me about TVS Jupiter."),
    ) is None


def test_marathi_local_rewrite():
    assert resolve_simple_followup(
        "त्याची किंमत किती आहे?",
        history("Tell me about TVS Jupiter."),
    ) == "tvs jupiter price"


def test_hindi_local_rewrite():
    assert resolve_simple_followup(
        "इसकी कीमत कितनी है?",
        history("Tell me about TVS Jupiter."),
    ) == "tvs jupiter price"


def test_multilingual_fallback():
    assert resolve_simple_followup(
        "त्याची वॉरंटी किती आहे?",
        history("Tell me about TVS Jupiter."),
    ) is None


def test_unknown_previous_topic():
    assert resolve_simple_followup(
        "What is its price?",
        history("What is your name?"),
    ) is None
