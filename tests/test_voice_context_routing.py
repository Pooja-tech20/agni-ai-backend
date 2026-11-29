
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
