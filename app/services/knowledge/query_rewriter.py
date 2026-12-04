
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

# Conservative fast path for simple English attribute questions.

_SIMPLE_ATTRIBUTE_PATTERNS = (
    re.compile(
        r"(?:what is|what's) its "
        r"(price|mileage|weight|height|width|length|engine specifications)"
    ),
    re.compile(
        r"(?:त्याची|त्याचे|त्याचा|त्याचं|याची|याचे|याचा|याचं) "
        r"(किंमत|मायलेज|वजन|इंजिन स्पेसिफिकेशन)"
        r"(?: किती आहे| काय आहे| सांगा| सांग मला| सांग)?"
    ),
    re.compile(
        r"(?:इसकी|इसके|इसका|उसकी|उसके|उसका) "
        r"(कीमत|माइलेज|वजन|इंजन)"
        r"(?: क्या है| कितना है| कितनी है| बताओ| बताइए)?"
    ),
)

_ATTRIBUTE_MAP = {
    "किंमत": "price",
    "मायलेज": "mileage",
    "वजन": "weight",
    "इंजिन स्पेसिफिकेशन": "engine specifications",
    "कीमत": "price",
    "माइलेज": "mileage",
    "इंजन": "engine",
}

_TOPIC_PATTERNS = (
    re.compile(
        r"(?:tell me about|give me details about|give me information about) "
        r"([a-z0-9][a-z0-9 -]{1,79})"
    ),
    re.compile(
        r"(?:मला )?([a-z0-9][a-z0-9 -]{1,79}) "
        r"बद्दल (?:माहिती सांगा|माहिती सांग|माहिती दे|माहिती हवी आहे|संपूर्ण माहिती सांगा)"
    ),
    re.compile(
        r"(?:मुझे )?([a-z0-9][a-z0-9 -]{1,79}) "
        r"के बारे में (?:बताओ|बताइए|जानकारी दो|जानकारी चाहिए)"
    ),
)


def resolve_simple_followup(
    query: str,
    conversation_history: list[dict[str, str]] | None = None,
) -> str | None:
    """Resolve simple follow-ups using an explicit recent topic."""

    if not conversation_history:
        return None

    normalized = normalize_query(query)
    attribute = None

    for pattern in _SIMPLE_ATTRIBUTE_PATTERNS:
        match = pattern.fullmatch(normalized)

        if match:
            attribute = _ATTRIBUTE_MAP.get(
                match.group(1),
                match.group(1),
            )
            break

    if not attribute:
        return None

    previous_query = next(
        (
            message.get("content", "")
            for message in reversed(conversation_history)
            if message.get("role") == "user"
            and message.get("content", "").strip()
        ),
        "",
    )

    topic = None

    for pattern in _TOPIC_PATTERNS:
        match = pattern.fullmatch(
            normalize_query(previous_query)
        )

        if match:
            topic = match.group(1).strip()
            break

    if not topic:
        return None

    if set(topic.split()) & {
        "it", "its", "this", "that", "these",
        "those", "them", "and", "or", "but",
        "versus", "vs", "all", "other", "your",
        "my", "our", "their", "price", "cost",
        "compare", "not", "without", "with",
        "between", "under", "over", "except",
    }:
        return None

    return f"{topic} {attribute}"