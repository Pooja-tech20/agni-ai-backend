import uuid
from unittest.mock import MagicMock

import pytest

from app.services.knowledge import voice_context


@pytest.fixture
def mock_environment(monkeypatch):
    client_id = uuid.uuid4()
    call_id = uuid.uuid4()
    kb_id = uuid.uuid4()

    db = MagicMock()

    db.execute.return_value.one_or_none.return_value = (
        client_id,
        [{"id": str(kb_id)}],
    )

    semantic = MagicMock(return_value=[])
    keyword = MagicMock(return_value=[])
    translation = MagicMock(return_value=None)
    needs_translation = MagicMock(return_value=False)
    build_context = MagicMock(return_value="")

    monkeypatch.setattr(
        voice_context, "retrieve_knowledge", semantic
    )

    monkeypatch.setattr(
        voice_context, "retrieve_by_keywords", keyword
    )

    monkeypatch.setattr(
        voice_context, "translate_query_to_english", translation
    )

    monkeypatch.setattr(
        voice_context, "needs_translation", needs_translation
    )

    monkeypatch.setattr(
        voice_context, "build_knowledge_context", build_context
    )

    return {
        "db": db,
        "client_id": client_id,
        "call_id": call_id,
        "kb_id": kb_id,
        "semantic": semantic,
        "keyword": keyword,
        "translation": translation,
        "needs_translation": needs_translation,
        "build_context": build_context,
    }


@pytest.mark.parametrize(
    "query",
    [
        "Hello",
        "How are you?",
        "How can you help me?",
        "My name is Rahul",
        "My city is Nashik",
        "What is my name?",
        "What did you just tell me?",
        "My name is राहुल शर्मा",
        "माझं नाव काय आहे?",
        "मेरा नाम क्या है?",
        "तुम्ही मला आता काय सांगितलं",
        "Mera naam kya hai?",
    ],
)
def test_conversation_skips_all_retrieval(
    mock_environment,
    query,
):
    env = mock_environment

    result = voice_context.resolve_voice_context(
        db=env["db"],
        call_id=env["call_id"],
        query=query,
    )

    assert result.enabled is True
    assert result.failed is False
    assert result.context == ""
    assert result.chunk_count == 0

    env["semantic"].assert_not_called()
    env["keyword"].assert_not_called()
    env["translation"].assert_not_called()
    env["needs_translation"].assert_not_called()
    env["build_context"].assert_not_called()

    # Authorization must still happen.
    env["db"].execute.assert_called_once()


@pytest.mark.parametrize(
    "query",
    [
        "What is the registration fee?",
        "What is your refund policy?",
        "What is its price?",
        "And warranty?",
        "My name is Rahul. What is the fee?",
        "My name is incorrect",
        "My city is not supported",
        "नोंदणी शुल्क किती आहे?",
        "रिफंड पॉलिसी क्या है?",
        "Registration fee kitni hai?",
    ],
)
def test_business_queries_retain_retrieval(
    mock_environment,
    query,
):
    env = mock_environment

    chunk = MagicMock()

    env["semantic"].return_value = [chunk]

    env["build_context"].return_value = (
        "Verified knowledge base information."
    )

    result = voice_context.resolve_voice_context(
        db=env["db"],
        call_id=env["call_id"],
        query=query,
    )

    assert result.enabled is True
    assert result.failed is False
    assert result.chunk_count == 1

    assert result.context == (
        "Verified knowledge base information."
    )

    env["semantic"].assert_called_once_with(
        db=env["db"],
        query=query,
        client_id=env["client_id"],
        knowledge_base_ids=[env["kb_id"]],
    )

    env["keyword"].assert_not_called()
    env["translation"].assert_not_called()


def test_unauthorized_call_skips_retrieval(
    mock_environment,
):
    env = mock_environment

    env["db"].execute.return_value.one_or_none.return_value = None

    result = voice_context.resolve_voice_context(
        db=env["db"],
        call_id=env["call_id"],
        query="What is the registration fee?",
    )

    assert result.enabled is False
    assert result.context == ""
    assert result.chunk_count == 0

    env["semantic"].assert_not_called()
    env["keyword"].assert_not_called()
    env["translation"].assert_not_called()


def test_no_knowledge_base_skips_retrieval(
    mock_environment,
):
    env = mock_environment

    env["db"].execute.return_value.one_or_none.return_value = (
        env["client_id"],
        [],
    )

    result = voice_context.resolve_voice_context(
        db=env["db"],
        call_id=env["call_id"],
        query="What is the registration fee?",
    )

    assert result.enabled is False
    assert result.chunk_count == 0

    env["semantic"].assert_not_called()
    env["keyword"].assert_not_called()
    env["translation"].assert_not_called()


def test_multilingual_keyword_fallback(
    mock_environment,
):
    env = mock_environment

    env["needs_translation"].return_value = True

    env["translation"].return_value = "registration fee"

    env["keyword"].return_value = [MagicMock()]

    env["build_context"].return_value = "Registration fee information."

    result = voice_context.resolve_voice_context(
        db=env["db"],
        call_id=env["call_id"],
        query="नोंदणी शुल्क किती आहे?",
    )

    assert result.enabled is True
    assert result.chunk_count == 1

    env["semantic"].assert_called_once()
    env["translation"].assert_called_once()

    env["keyword"].assert_called_once_with(
        db=env["db"],
        query="registration fee",
        client_id=env["client_id"],
        knowledge_base_ids=[env["kb_id"]],
    )


def test_multilingual_semantic_fallback(
    mock_environment,
):
    env = mock_environment

    env["needs_translation"].return_value = True

    env["translation"].return_value = "registration fee"

    env["semantic"].side_effect = [
        [],
        [MagicMock()],
    ]

    env["keyword"].return_value = []

    result = voice_context.resolve_voice_context(
        db=env["db"],
        call_id=env["call_id"],
        query="नोंदणी शुल्क किती आहे?",
    )

    assert result.enabled is True
    assert result.chunk_count == 1

    assert env["semantic"].call_count == 2

    assert (
        env["semantic"].call_args.kwargs["query"]
        == "registration fee"
    )

    env["translation"].assert_called_once()
    env["keyword"].assert_called_once()


def test_retrieval_failure_returns_failed_context(
    monkeypatch,
):
    session_factory = MagicMock()

    monkeypatch.setattr(
        voice_context,
        "SessionLocal",
        session_factory,
    )

    resolver = MagicMock(
        side_effect=RuntimeError("Simulated retrieval failure")
    )

    monkeypatch.setattr(
        voice_context,
        "resolve_voice_context",
        resolver,
    )

    result = voice_context.get_voice_knowledge_context(
        call_id=str(uuid.uuid4()),
        query="What is the registration fee?",
    )

    assert result.failed is True
    assert result.context == ""
    assert result.chunk_count == 0

    resolver.assert_called_once()


@pytest.fixture
def conversation_history():
    return [
        {
            "role": "user",
            "content": "Tell me about TVS Raider.",
        },
        {
            "role": "assistant",
            "content": "TVS Raider is a motorcycle.",
        },
    ]


@pytest.mark.parametrize(
    "query",
    [
        "What is its price?",
        "And warranty?",
        "त्याची किंमत किती आहे?",
        "इसकी कीमत कितनी है?",
        "Iska price kya hai?",
    ],
)
def test_contextual_keyword_retrieval(
    mock_environment,
    conversation_history,
    query,
):
    env = mock_environment

    env["translation"].return_value = "TVS Raider information"
    env["keyword"].return_value = [MagicMock()]

    result = voice_context.resolve_voice_context(
        db=env["db"],
        call_id=env["call_id"],
        query=query,
        conversation_history=conversation_history,
    )

    assert result.enabled is True
    assert result.chunk_count == 1
    assert result.failed is False

    if query in {
        "What is its price?",
        "त्याची किंमत किती आहे?",
        "इसकी कीमत कितनी है?",
    }:
        env["translation"].assert_not_called()

        assert (
            env["keyword"].call_args.kwargs["query"]
            == "tvs raider price"
        )
    else:
        env["translation"].assert_called_once_with(
            query,
            conversation_history=conversation_history,
        )

    env["keyword"].assert_called_once_with(
        db=env["db"],
        query=(
            "tvs raider price"
            if query in {
                "What is its price?",
                "त्याची किंमत किती आहे?",
                "इसकी कीमत कितनी है?",
            }
            else "TVS Raider information"
        ),
        client_id=env["client_id"],
        knowledge_base_ids=[env["kb_id"]],
    )

    env["semantic"].assert_not_called()


def test_contextual_semantic_retrieval(
    mock_environment,
    conversation_history,
):
    env = mock_environment

    env["translation"].return_value = "TVS Raider warranty"
    env["keyword"].return_value = []
    env["semantic"].return_value = [MagicMock()]

    result = voice_context.resolve_voice_context(
        db=env["db"],
        call_id=env["call_id"],
        query="And warranty?",
        conversation_history=conversation_history,
    )

    assert result.chunk_count == 1

    env["translation"].assert_called_once()
    env["keyword"].assert_called_once()

    env["semantic"].assert_called_once_with(
        db=env["db"],
        query="TVS Raider warranty",
        client_id=env["client_id"],
        knowledge_base_ids=[env["kb_id"]],
    )


def test_standalone_topic_change(
    mock_environment,
    conversation_history,
):
    env = mock_environment

    query = "Tell me about Apache RTR 160."

    env["semantic"].return_value = [MagicMock()]

    result = voice_context.resolve_voice_context(
        db=env["db"],
        call_id=env["call_id"],
        query=query,
        conversation_history=conversation_history,
    )

    assert result.chunk_count == 1

    env["translation"].assert_not_called()

    assert env["semantic"].call_args.kwargs["query"] == query


def test_conversation_memory_query_skips_rewriting(
    mock_environment,
    conversation_history,
):
    env = mock_environment

    result = voice_context.resolve_voice_context(
        db=env["db"],
        call_id=env["call_id"],
        query="What is my name?",
        conversation_history=conversation_history,
    )

    assert result.enabled is True
    assert result.chunk_count == 0

    env["translation"].assert_not_called()
    env["semantic"].assert_not_called()
    env["keyword"].assert_not_called()


def test_context_rewrite_failure(
    mock_environment,
    conversation_history,
):
    env = mock_environment

    query = "त्याची वॉरंटी किती आहे?"

    env["translation"].return_value = None
    env["semantic"].return_value = []
    env["needs_translation"].return_value = True

    result = voice_context.resolve_voice_context(
        db=env["db"],
        call_id=env["call_id"],
        query=query,
        conversation_history=conversation_history,
    )

    assert result.enabled is True
    assert result.failed is False

    # No duplicate translation request.
    env["translation"].assert_called_once()

    assert env["semantic"].call_args.kwargs["query"] == query

    env["semantic"].assert_called_once()
    env["keyword"].assert_called_once()


def test_empty_contextual_results_fallback(
    mock_environment,
    conversation_history,
):
    env = mock_environment

    original_query = "What is its price?"
    rewritten_query = "TVS Raider price"

    env["translation"].return_value = rewritten_query
    env["keyword"].return_value = []

    env["semantic"].side_effect = [
        [],
        [MagicMock()],
    ]

    result = voice_context.resolve_voice_context(
        db=env["db"],
        call_id=env["call_id"],
        query=original_query,
        conversation_history=conversation_history,
    )

    assert result.chunk_count == 1

    env["translation"].assert_called_once()

    semantic_queries = [
        call.kwargs["query"]
        for call in env["semantic"].call_args_list
    ]

    assert semantic_queries == [
        rewritten_query,
        original_query,
    ]


def test_no_history_skips_context_rewrite(
    mock_environment,
):
    env = mock_environment

    env["semantic"].return_value = [MagicMock()]

    result = voice_context.resolve_voice_context(
        db=env["db"],
        call_id=env["call_id"],
        query="What is its price?",
        conversation_history=[],
    )

    assert result.chunk_count == 1

    env["translation"].assert_not_called()
    env["semantic"].assert_called_once()


def test_translation_does_not_repeat_original_search(
    mock_environment,
):
    env = mock_environment

    env["needs_translation"].return_value = True
    env["translation"].return_value = "registration fee"

    result = voice_context.resolve_voice_context(
        db=env["db"],
        call_id=env["call_id"],
        query="नोंदणी शुल्क किती आहे?",
    )

    assert result.chunk_count == 0

    env["translation"].assert_called_once()

    assert env["semantic"].call_count == 2
    env["keyword"].assert_called_once()


def test_local_rewrite_keyword_miss_falls_back(
    mock_environment,
    conversation_history,
):
    env = mock_environment
    chunk = MagicMock()
    env["translation"].return_value = "TVS Raider information"
    env["keyword"].side_effect = [[], [chunk]]
    env["build_context"].return_value = "Verified knowledge base information."

    result = voice_context.resolve_voice_context(
        db=env["db"],
        call_id=env["call_id"],
        query="What is its price?",
        conversation_history=conversation_history,
    )

    assert result.enabled is True
    assert result.chunk_count == 1
    assert result.failed is False
    assert result.context == "Verified knowledge base information."

    env["translation"].assert_called_once_with(
        "What is its price?",
        conversation_history=conversation_history,
    )
    assert env["keyword"].call_count == 2
    for call, expected_query in zip(
        env["keyword"].call_args_list,
        ["tvs raider price", "TVS Raider information"],
    ):
        assert call.kwargs == {
            "db": env["db"],
            "query": expected_query,
            "client_id": env["client_id"],
            "knowledge_base_ids": [env["kb_id"]],
        }
    env["semantic"].assert_not_called()
    env["build_context"].assert_called_once_with([chunk])


@pytest.mark.parametrize("query", [
    "सगळ्यात पहिले मला तुझं नाव सांग.",
    "कृपया तुमचं नाव सांगा",
    "पहले मुझे अपना नाम बताओ",
    "First of all tell me your name.",
])
def test_natural_identity_skips_retrieval(mock_environment, query):
    env = mock_environment
    result = voice_context.resolve_voice_context(
        db=env["db"], call_id=env["call_id"], query=query
    )
    assert result.enabled and result.chunk_count == 0
    env["semantic"].assert_not_called()
    env["keyword"].assert_not_called()
    env["translation"].assert_not_called()


@pytest.mark.parametrize("query", [
    "मला तुझं नाव सांग आणि किंमत सांग",
    "Tell me your name and the price",
    "मुझे अपना नाम बताओ और फीस बताओ",
])
def test_mixed_identity_keeps_retrieval(mock_environment, query):
    env = mock_environment
    env["semantic"].return_value = [MagicMock()]
    result = voice_context.resolve_voice_context(
        db=env["db"], call_id=env["call_id"], query=query
    )
    assert result.chunk_count == 1
    env["semantic"].assert_called_once()


@pytest.mark.parametrize("query", [
    "Tell me about TVS Jupiter 125.",
    "मला TVS Jupiter 125 बद्दल माहिती हवी आहे.",
    "मुझे TVS Jupiter 125 के बारे में जानकारी चाहिए",
    "TVS Jupiter 125 ke baare mein batao",
])
def test_standalone_local_keyword_hit(mock_environment, query):
    env = mock_environment
    env["keyword"].return_value = [MagicMock()]
    result = voice_context.resolve_voice_context(
        db=env["db"], call_id=env["call_id"], query=query
    )
    assert result.chunk_count == 1
    env["keyword"].assert_called_once_with(
        db=env["db"], query="tvs jupiter 125",
        client_id=env["client_id"], knowledge_base_ids=[env["kb_id"]]
    )
    env["semantic"].assert_not_called()
    env["translation"].assert_not_called()


def test_standalone_local_keyword_miss_keeps_semantic(mock_environment):
    env = mock_environment
    query = "Tell me about TVS Jupiter."
    env["semantic"].return_value = [MagicMock()]
    result = voice_context.resolve_voice_context(
        db=env["db"], call_id=env["call_id"], query=query
    )
    assert result.chunk_count == 1
    env["keyword"].assert_called_once()
    env["semantic"].assert_called_once_with(
        db=env["db"], query=query,
        client_id=env["client_id"], knowledge_base_ids=[env["kb_id"]]
    )
