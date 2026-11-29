
"""Resolve and retrieve Knowledge Base context for voice calls."""

import logging
import uuid
from dataclasses import dataclass
import re
import unicodedata

from sqlalchemy import select
from sqlalchemy.orm import Session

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
)

logger = logging.getLogger(__name__)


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

    return normalized in GENERAL_CONVERSATION_QUERIES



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
) -> VoiceKnowledgeContext:
    """Retrieve knowledge using the call's authorized agent."""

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
    # Preserve existing general conversation handling.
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

    # Stage 0: Context-aware query rewriting.
    if needs_context_rewrite(query, conversation_history):

        rewrite_attempted = True

        logger.info(
            "[RAG CONTEXT] contextual rewrite requested"
        )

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

    # Stage 1: Semantic retrieval.
    if not chunks:

        chunks = retrieve_knowledge(
            db=db,
            query=search_query,
            client_id=client_id,
            knowledge_base_ids=knowledge_base_ids,
        )

        if chunks:

            retrieval_method = (
                "contextual_semantic"
                if search_query != query
                else "semantic"
            )

    # Stage 2: Multilingual translation fallback.
    # Avoid a second rewriting API request in the same turn.
    if (
        not chunks
        and not rewrite_attempted
        and needs_translation(query)
    ):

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

            else:

                chunks = retrieve_knowledge(
                    db=db,
                    query=search_query,
                    client_id=client_id,
                    knowledge_base_ids=knowledge_base_ids,
                )

                if chunks:
                    retrieval_method = "translated_semantic"

    # Stage 3: Local keyword fallback.
    # Avoid repeating an identical keyword search.
    if not chunks and not keyword_attempted:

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
    if not chunks and rewrite_attempted and search_query != query:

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
        "Voice RAG retrieval: call=%s chunks=%s",
        call_id,
        len(chunks),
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
            )

    except Exception:

        logger.exception(
            "Voice Knowledge Base retrieval failed."
        )

        return VoiceKnowledgeContext(
            failed=True,
        )
