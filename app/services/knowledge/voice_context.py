"""Resolve and retrieve Knowledge Base context for voice calls.

Live-call latency rules
-----------------------
* Greetings, acknowledgements and other small talk never reach retrieval.
* Retrieval is time-boxed.  ``resolve_voice_context`` stops starting new
  network-bound stages (rewrite, embeddings, translation) once its budget
  is spent, and ``get_voice_knowledge_context_async`` stops waiting after
  ``timeout_s`` so the LLM starts without knowledge context instead of
  stalling the whole turn.
"""

import asyncio
import logging
import re
import time
import unicodedata
import uuid
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.session import SessionLocal
from app.models.agent import Agent
from app.models.call import Call

from app.services.knowledge.retrieval import (
    retrieve_knowledge,
    build_knowledge_context,
)
from app.services.knowledge.keyword_retrieval import (
    retrieve_by_keywords,
)
from app.services.knowledge.query_translation import (
    needs_translation,
    translate_query_to_english,
)
from app.services.knowledge.query_router import (
    should_skip_rag,
)
from app.services.knowledge.query_rewriter import (
    needs_context_rewrite,
    resolve_simple_followup,
)

logger = logging.getLogger(__name__)
_TRANSLATION_EXECUTOR = ThreadPoolExecutor(
    max_workers=4,
    thread_name_prefix="voice-rag-translation",
)

# Longest the LLM may wait for retrieval on a live call.
# Override with RAG_TIMEOUT_S in settings / .env if you need more.
RAG_TIMEOUT_S = float(getattr(settings, "RAG_TIMEOUT_S", 1.0))


GENERAL_CONVERSATION_QUERIES = frozenset({
    # English
    "hello",
    "hi",
    "hey",
    "good morning",
    "good afternoon",
    "good evening",
    "how are you",
    "how can you help me",
    "how may you help me",
    "thank you",
    "thanks",
    "goodbye",
    "bye",

    # Hindi
    "नमस्ते",
    "नमस्कार",
    "आप कैसे हैं",
    "आप कैसी हैं",
    "आप मेरी मदद कैसे कर सकते हैं",
    "आप मेरी मदद कैसे कर सकती हैं",
    "आप मेरी कैसे मदद कर सकते हैं",
    "धन्यवाद",
    "शुक्रिया",

    # Marathi
    "तुम्ही कसे आहात",
    "तुम्ही कशा आहात",
    "तुम्ही माझी कशी मदत करू शकता",
    "तुम्ही माझी मदत कशी करू शकता",
    "तुम्ही मला कशी मदत करू शकता",
    "आभारी आहे",

    # Hinglish
    "aap kaise ho",
    "aap meri help kaise kar sakte ho",
    "aap meri help kaise kar sakti ho",
    "aap meri madad kaise kar sakte ho",
    "aap meri madad kaise kar sakti ho",
})

# Words that carry no knowledge-base question on their own.  A short
# utterance made ONLY of these ("hello hello", "ok thanks", "haan ji")
# skips retrieval.  One real word ("hello pricing") keeps retrieval on.
SMALL_TALK_WORDS = frozenset({
    # English
    "hello", "hi", "hey", "hii", "hallo", "ok", "okay", "yes", "yeah",
    "yep", "no", "nope", "hmm", "alright", "sure", "right", "thanks",
    "thank", "you", "bye", "goodbye", "good", "morning", "afternoon",
    "evening", "night", "please", "sorry",

    # Hinglish
    "namaste", "namaskar", "haan", "han", "ji", "nahi", "nahin",
    "theek", "thik", "accha", "achha", "shukriya", "dhanyavad",

    # Hindi / Marathi
    "नमस्ते", "नमस्कार", "हेलो", "हैलो", "हाय", "हां", "हाँ", "जी",
    "नहीं", "ठीक", "अच्छा", "धन्यवाद", "शुक्रिया", "हो", "नाही",
    "आभारी",
})

_SMALL_TALK_MAX_WORDS = 6
_EDGE_PUNCTUATION = ".,!?;:।'\"“”‘’-–—…"


def is_general_conversation(query: str) -> bool:
    """Skip RAG only for unambiguous conversational queries."""

    normalized = unicodedata.normalize(
        "NFC", query
    ).casefold().strip()

    normalized = re.sub(
        r"[?!.,।]+$", "", normalized
    ).strip()

    normalized = re.sub(
        r"\s+", " ", normalized
    )

    if normalized in GENERAL_CONVERSATION_QUERIES:
        return True

    # Word-based check.  Split on spaces (not \w+) so Devanagari words
    # are not broken at their vowel signs.
    words = [w.strip(_EDGE_PUNCTUATION) for w in normalized.split(" ")]
    words = [w for w in words if w]

    return (
        0 < len(words) <= _SMALL_TALK_MAX_WORDS
        and all(w in SMALL_TALK_WORDS for w in words)
    )



# Conservative standalone topic requests; preserve all entity tokens and digits.
_LOCAL_TOPIC = r"(?P<topic>[a-z0-9][a-z0-9 -]{1,79})"
_LOCAL_TOPIC_PATTERNS = (
    re.compile(r"(?:tell me about|give me details about|give me information about) " + _LOCAL_TOPIC),
    re.compile(r"(?:मला )?" + _LOCAL_TOPIC + r" बद्दल (?:माहिती दे|माहिती सांगा|माहिती हवी आहे|माहिती हवी होती)"),
    re.compile(r"(?:मुझे )?" + _LOCAL_TOPIC + r" के बारे में (?:बताओ|बताइए|जानकारी दो|जानकारी चाहिए)"),
    re.compile(_LOCAL_TOPIC + r" ke baare mein (?:batao|bataye|jankari chahiye)"),
)
_LOCAL_TOPIC_BLOCKERS = frozenset({
    "it", "its", "this", "that", "these", "those", "them", "they",
    "and", "or", "but", "versus", "vs", "all", "other", "your", "my",
    "our", "their", "he", "she", "his", "her", "same", "there",
    "price", "cost", "warranty", "refund", "fee", "not", "without",
    "under", "over", "between", "with", "compare", "except",
})


def local_topic_search_query(query: str) -> str | None:
    normalized = unicodedata.normalize("NFC", query).casefold().strip()
    normalized = re.sub(r"[?!.,।]+$", "", normalized).strip()
    normalized = re.sub(r"\s+", " ", normalized)
    for pattern in _LOCAL_TOPIC_PATTERNS:
        match = pattern.fullmatch(normalized)
        if match:
            topic = match.group("topic").strip()
            if not set(topic.split()) & _LOCAL_TOPIC_BLOCKERS:
                return topic
    return None


@dataclass(frozen=True)
class VoiceKnowledgeContext:
    enabled: bool = False
    context: str = ""
    chunk_count: int = 0
    failed: bool = False


def extract_knowledge_base_ids(
    config: list | None,
) -> list[uuid.UUID]:
    """Extract valid Knowledge Base IDs from agent configuration."""

    ids = []

    for item in config or []:

        if not isinstance(item, dict):
            continue

        try:
            kb_id = uuid.UUID(str(item.get("id")))

        except (ValueError, TypeError, AttributeError):
            continue

        if kb_id not in ids:
            ids.append(kb_id)

    return ids


def resolve_voice_context(
    db: Session,
    call_id: uuid.UUID,
    query: str,
    *,
    conversation_history: list[dict[str, str]] | None = None,
    budget_s: float | None = None,
) -> VoiceKnowledgeContext:
    """Retrieve knowledge using the call's authorized agent.

    ``budget_s`` caps how long this function keeps starting new
    network-bound stages.  A stage already running is not interrupted
    (use ``get_voice_knowledge_context_async`` for a hard wall-clock cap).
    """

    started = time.monotonic()
    budget_logged = False

    def out_of_budget() -> bool:
        nonlocal budget_logged

        if budget_s is None:
            return False

        if time.monotonic() - started < budget_s:
            return False

        if not budget_logged:
            budget_logged = True
            logger.warning(
                "[RAG BUDGET] %.2fs spent (budget %.2fs); "
                "skipping remaining network stages",
                time.monotonic() - started,
                budget_s,
            )

        return True

    row = db.execute(
        select(
            Call.client_id,
            Agent.knowledge_base,
        )
        .join(
            Agent,
            Agent.id == Call.agent_id,
        )
        .where(
            Call.id == call_id,
            Call.status == "in_progress",
            Agent.client_id == Call.client_id,
            Agent.status == "active",
        )
    ).one_or_none()

    if row is None:
        return VoiceKnowledgeContext()

    client_id, knowledge_base_config = row

    knowledge_base_ids = extract_knowledge_base_ids(
        knowledge_base_config
    )

    if not knowledge_base_ids:
        return VoiceKnowledgeContext()

    # Skip retrieval for recognized conversation-only requests.
    if is_general_conversation(query) or should_skip_rag(query):
        logger.info(
            "[RAG ROUTER] route=conversation | retrieval=skipped"
        )

        return VoiceKnowledgeContext(
            enabled=True,
            context="",
            chunk_count=0,
            failed=False,
        )

    logger.info(
        "[RAG ROUTER] route=knowledge | retrieval=enabled"
    )

    search_query = query
    retrieval_method = "none"
    chunks = []
    rewrite_attempted = False
    keyword_attempted = False

    # Explicit standalone topics can use a local, authorized keyword lookup.
    # On a miss preserve the existing multilingual and semantic fallback.
    local_query = None
    if not out_of_budget():
        local_query = local_topic_search_query(query)
        if local_query:
            local_chunks = retrieve_by_keywords(
                db=db,
                query=local_query,
                client_id=client_id,
                knowledge_base_ids=knowledge_base_ids,
            )
            if local_chunks:
                logger.info("[RAG CONTEXT] standalone local keyword hit")
                return VoiceKnowledgeContext(
                    enabled=True,
                    context=build_knowledge_context(local_chunks),
                    chunk_count=len(local_chunks),
                )

    # Stage 0: Context-aware query rewriting (one LLM call).
    if (
        needs_context_rewrite(query, conversation_history)
        and not out_of_budget()
    ):

        rewrite_attempted = True

        logger.info(
            "[RAG CONTEXT] contextual rewrite requested"
        )

        rewritten_query = resolve_simple_followup(
            query,
            conversation_history,
        )

        if rewritten_query:
            logger.info(
                "[RAG CONTEXT] local rewrite successful"
            )

            local_chunks = retrieve_by_keywords(
                db=db,
                query=rewritten_query,
                client_id=client_id,
                knowledge_base_ids=knowledge_base_ids,
            )

            if local_chunks:
                context = build_knowledge_context(local_chunks)

                return VoiceKnowledgeContext(
                    enabled=True,
                    context=context,
                    chunk_count=len(local_chunks),
                )

        # Preserve the existing rewriting fallback.
        rewritten_query = translate_query_to_english(
            query,
            conversation_history=conversation_history,
        )

        if rewritten_query:

            search_query = rewritten_query

            logger.info(
                "[RAG CONTEXT] rewrite successful"
            )

            # Try local keyword retrieval first.
            keyword_attempted = True

            chunks = retrieve_by_keywords(
                db=db,
                query=search_query,
                client_id=client_id,
                knowledge_base_ids=knowledge_base_ids,
            )

            if chunks:
                retrieval_method = "contextual_keyword"

        else:
            logger.info(
                "[RAG CONTEXT] rewrite unavailable; "
                "using original query"
            )

    # Stage 1: Semantic retrieval with optional parallel translation.
    translation_future = None

    parallel_translation_enabled = (
        os.getenv(
            "VOICE_RAG_PARALLEL_TRANSLATION",
            "false",
        ).strip().lower() == "true"
    )

    if not chunks and not out_of_budget():

        if (
            parallel_translation_enabled
            and not rewrite_attempted
            and needs_translation(query)
        ):
            logger.info(
                "[RAG PARALLEL] Starting translation alongside "
                "semantic retrieval"
            )

            translation_future = _TRANSLATION_EXECUTOR.submit(
                translate_query_to_english,
                query,
            )

        try:
            chunks = retrieve_knowledge(
                db=db,
                query=search_query,
                client_id=client_id,
                knowledge_base_ids=knowledge_base_ids,
            )

        except Exception:
            if translation_future is not None:
                translation_future.cancel()
            raise

        if chunks:
            retrieval_method = (
                "contextual_semantic"
                if search_query != query
                else "semantic"
            )

            if chunks and translation_future is not None:
                translation_future.cancel()

                logger.info(
                    "[RAG PARALLEL] Semantic retrieval succeeded; "
                    "translation result not required"
                )

    # Stage 2: Multilingual translation fallback (LLM + embeddings).
    # Avoid a second rewriting API request in the same turn.
    if (
        not chunks
        and not rewrite_attempted
        and not out_of_budget()
        and needs_translation(query)
    ):

        if translation_future is not None:
            translated_query = translation_future.result()

            logger.info(
                "[RAG PARALLEL] Using parallel translation result"
            )

        else:
            translated_query = translate_query_to_english(
                query
            )

        if translated_query:

            search_query = translated_query

            logger.info(
                "Voice RAG using multilingual query fallback."
            )

            keyword_attempted = True

            chunks = retrieve_by_keywords(
                db=db,
                query=search_query,
                client_id=client_id,
                knowledge_base_ids=knowledge_base_ids,
            )

            if chunks:
                retrieval_method = "translated_keyword"

            elif not out_of_budget():

                chunks = retrieve_knowledge(
                    db=db,
                    query=search_query,
                    client_id=client_id,
                    knowledge_base_ids=knowledge_base_ids,
                )

                if chunks:
                    retrieval_method = "translated_semantic"

    # Stage 3: Local keyword fallback (database only, always cheap).
    # Avoid repeating an identical keyword search.
    if (
        not chunks
        and not keyword_attempted
        and (
            local_query is None
            or search_query.strip().casefold() != local_query.casefold()
        )
    ):

        chunks = retrieve_by_keywords(
            db=db,
            query=search_query,
            client_id=client_id,
            knowledge_base_ids=knowledge_base_ids,
        )

        if chunks:
            retrieval_method = "keyword"

    # Stage 4: Original query fallback.
    # A rewritten query may fail to retrieve relevant chunks.
    if (
        not chunks
        and rewrite_attempted
        and search_query != query
        and not out_of_budget()
    ):

        logger.info(
            "[RAG CONTEXT] rewritten retrieval empty; "
            "trying original query"
        )

        chunks = retrieve_knowledge(
            db=db,
            query=query,
            client_id=client_id,
            knowledge_base_ids=knowledge_base_ids,
        )

        if chunks:
            retrieval_method = "original_semantic_fallback"

        else:

            chunks = retrieve_by_keywords(
                db=db,
                query=query,
                client_id=client_id,
                knowledge_base_ids=knowledge_base_ids,
            )

            if chunks:
                retrieval_method = "original_keyword_fallback"

    logger.info(
        "Voice RAG retrieval method: %s",
        retrieval_method,
    )

    context = build_knowledge_context(chunks)

    logger.info(
        "Voice RAG retrieval: call=%s chunks=%s elapsed=%.0f ms",
        call_id,
        len(chunks),
        (time.monotonic() - started) * 1000,
    )

    return VoiceKnowledgeContext(
        enabled=True,
        context=context,
        chunk_count=len(chunks),
    )


def get_voice_knowledge_context(
    call_id: str | None,
    query: str,
    *,
    conversation_history: list[dict[str, str]] | None = None,
    budget_s: float | None = RAG_TIMEOUT_S,
) -> VoiceKnowledgeContext:
    """Retrieve voice knowledge using an independent DB session."""

    if not call_id or not query.strip():
        return VoiceKnowledgeContext()

    try:
        parsed_call_id = uuid.UUID(str(call_id))

        with SessionLocal() as db:

            return resolve_voice_context(
                db=db,
                call_id=parsed_call_id,
                query=query,
                conversation_history=conversation_history,
                budget_s=budget_s,
            )

    except Exception:

        logger.exception(
            "Voice Knowledge Base retrieval failed."
        )

        return VoiceKnowledgeContext(
            failed=True,
        )


async def get_voice_knowledge_context_async(
    call_id: str | None,
    query: str,
    *,
    conversation_history: list[dict[str, str]] | None = None,
    timeout_s: float | None = None,
) -> VoiceKnowledgeContext:
    """Run retrieval in a thread and never wait longer than ``timeout_s``.

    Use this from the voice worker instead of calling
    ``get_voice_knowledge_context`` directly.  On timeout the LLM starts
    without knowledge context; the thread finishes in the background.
    """

    limit = RAG_TIMEOUT_S if timeout_s is None else timeout_s

    try:
        return await asyncio.wait_for(
            asyncio.to_thread(
                get_voice_knowledge_context,
                call_id,
                query,
                conversation_history=conversation_history,
                budget_s=limit,
            ),
            timeout=limit,
        )

    except asyncio.TimeoutError:
        logger.warning(
            "[RAG TIMEOUT] retrieval exceeded %.2fs; "
            "continuing without knowledge context",
            limit,
        )

        return VoiceKnowledgeContext(
            enabled=True,
            context="",
            chunk_count=0,
            failed=True,
        )
