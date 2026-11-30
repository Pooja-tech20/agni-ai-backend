
"""Context dependency detection for voice knowledge retrieval."""

from __future__ import annotations

import re

from app.services.knowledge.query_router import (
    normalize_query,
    should_skip_rag,
)


CONTEXT_REFERENCE_WORDS = frozenset({
    # English
    "it", "its", "they", "them", "their",
    "this", "that", "these", "those",
    "he", "she", "his", "her",
    "there", "same", "other",

    # Hindi
    "इसका", "इसकी", "इसके", "इसमें",
    "उसका", "उसकी", "उसके", "उसमें",
    "इनका", "उनका", "इसकेलिए",
    "उसको", "इसको", "वही","इसकेलिए", "उसकेलिए",
    "इससे", "उससे", "उसी",
    "इसकेबाद", "उसकेबाद",

    # Marathi
    "त्याचा", "त्याची", "त्याचे",
    "त्याच्या", "त्याला", "त्याबद्दल",
    "तिचा", "तिची", "तिचे",
    "याचा", "याची", "याचे",
    "याच्या", "याबद्दल", "त्यात",
    "यात", "तेच","त्यासाठी", "यासाठी",
    "तिच्यासाठी", "त्यांच्यासाठी",
    "त्यातून", "यातून",
    "त्यामुळे", "यामुळे",
    "त्यापैकी", "यापैकी",
    "त्याचं", "याचं",

    # Hinglish
    "iska", "iski", "iske", "isme",
    "uska", "uski", "uske", "usme",
    "inko", "unko", "usko", "isko",
    "wahi","isse", "usse", "usi",
    "isi", "uska", "iska",
})


FOLLOW_UP_PREFIXES = (
    # English
    "and ",
    "what about ",
    "how about ",
    "what else",
    "anything else",
    "how much",
    "how long",

    # Hindi
    "और ",
    "फिर ",
    "तो ",
    "उसके बारे में ",
    "कितना ",
    "कितनी ",

    # Marathi
    "आणि ",
    "मग ",
    "तर ",
    "त्याबद्दल ",
    "किती ",

    # Hinglish
    "aur ",
    "phir ",
    "toh ",
    "kitna ",
    "kitni ",
)


def needs_context_rewrite(
    query: str,
    conversation_history: list[dict[str, str]] | None = None,
) -> bool:
    """Detect requests that may depend on earlier conversation."""

    if not query.strip() or not conversation_history:
        return False

    if should_skip_rag(query):
        return False

    has_previous_user_message = any(
        message.get("role") == "user"
        and message.get("content", "").strip()
        for message in conversation_history
    )

    if not has_previous_user_message:
        return False

    normalized = normalize_query(query)

    # Preserve Devanagari combining characters.
    words = set(
        re.split(r"[\s,.;:!?।]+", normalized)
    )

    if words & CONTEXT_REFERENCE_WORDS:
        return True

    if normalized.startswith(FOLLOW_UP_PREFIXES):
        return True

    # Short fragments may depend on the previous topic.
    if 1 <= len(normalized.split()) <= 3:
        return True

    return False
