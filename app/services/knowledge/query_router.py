
"""Conservative local routing for voice knowledge retrieval."""

from __future__ import annotations

import re
import unicodedata

from enum import Enum


class QueryRoute(str, Enum):
    """Available knowledge retrieval routes."""

    CONVERSATION = "conversation"
    KNOWLEDGE = "knowledge"


# Only complete, unambiguous conversational expressions.
CONVERSATION_QUERIES = frozenset({
    # English
    "hello",
    "hi",
    "hey",
    "good morning",
    "good afternoon",
    "good evening",
    "how are you",
    "thank you",
    "thanks",
    "goodbye",
    "bye",

    # Hindi
    "नमस्ते",
    "नमस्कार",
    "आप कैसे हैं",
    "आप कैसी हैं",
    "धन्यवाद",
    "शुक्रिया",

    # Marathi
    "तुम्ही कसे आहात",
    "तुम्ही कशा आहात",
    "आभारी आहे",

    # Hinglish
    "aap kaise ho",
    "aap kaise hain",
    "shukriya",
})


# Complete conversational acknowledgements.
# Only recognized combinations are allowed to bypass RAG.

ACKNOWLEDGEMENT_PHRASES = (
    # English
    "ok",
    "okay",
    "alright",
    "all right",
    "got it",
    "understood",
    "i understand",
    "i see",
    "great",
    "perfect",
    "fine",
    "sure",
    "thank you",
    "thanks",
    "thank you so much",
    "thanks a lot",
    "many thanks",
    "thank you very much",
    "bye",
    "goodbye",

    # Hindi
    "ठीक है",
    "अच्छा",
    "समझ गया",
    "समझ गई",
    "धन्यवाद",
    "बहुत धन्यवाद",
    "शुक्रिया",
    "बहुत शुक्रिया",

    # Marathi
    "ठीक आहे",
    "बरं",
    "बरं ठीक आहे",
    "समजलं",
    "समजले",
    "धन्यवाद",
    "खूप धन्यवाद",
    "आभारी आहे",
    "छान",

    # Hinglish
    "theek hai",
    "thik hai",
    "accha",
    "achha",
    "samajh gaya",
    "samajh gayi",
    "shukriya",
    "dhanyavaad",
    "dhanyavad",
)


_ACKNOWLEDGEMENT_ALTERNATIVES = "|".join(
    re.escape(phrase)
    for phrase in sorted(
        ACKNOWLEDGEMENT_PHRASES,
        key=len,
        reverse=True,
    )
)


ACKNOWLEDGEMENT_PATTERN = re.compile(
    rf"(?:{_ACKNOWLEDGEMENT_ALTERNATIVES})"
    rf"(?: (?:{_ACKNOWLEDGEMENT_ALTERNATIVES}))*"
)


def is_conversational_acknowledgement(query: str) -> bool:
    """Recognize complete acknowledgement-only expressions."""

    if "?" in query:
        return False

    normalized = normalize_query(query)

    if not normalized or len(normalized) > 150:
        return False

    normalized = re.sub(
        r"[,.;!।]+",
        " ",
        normalized,
    )

    normalized = re.sub(
        r"\s+",
        " ",
        normalized,
    ).strip()

    return bool(
        ACKNOWLEDGEMENT_PATTERN.fullmatch(normalized)
    )

# Requests about information from the current conversation.
PERSONAL_RECALL_QUERIES = frozenset({
    # English
    "what is my name",
    "what's my name",
    "do you remember my name",
    "where did i say i live",
    "what is my city",
    "what is my name and where do i live",
    "what is my name where do i live",
    "what did i just say",
    "what did i just ask",
    "what did i ask you earlier",
    "what did you just say",
    "what did you just tell me",
    "repeat your last answer",
    "repeat your last response",
    "my name is",

    # Hindi
    "मेरा नाम क्या है",
    "मेरा नाम याद है",
    "मेरा नाम क्या है और मैं कहां रहता हूं",
    "मेरा नाम क्या है और मैं कहाँ रहता हूँ",
    "मेरा नाम क्या है और मैं किधर रहता हूं",
    "मैंने अभी क्या कहा",
    "मैंने अभी क्या पूछा था",
    "आपने अभी मुझे क्या बताया",
    "आपने अभी क्या कहा",

    # Marathi
    "माझं नाव काय आहे",
    "माझे नाव काय आहे",
    "माझं नाव काय आहे आणि मी कुठे राहतो",
    "माझं नाव काय आहे आणि मी कुठे राहते",
    "मी कुठे राहतो",
    "मी कुठे राहते",
    "तुम्ही मला आता काय सांगितलं",
    "तुम्ही मला आत्ता काय सांगितलं",
    "मी तुम्हाला काय विचारलं",
    "मी आत्ता काय विचारलं",

    # Hinglish
    "mera naam kya hai",
    "mera naam yaad hai",
    "maine abhi kya pucha",
    "aapne abhi kya bataya",
    "maine abhi kya kaha",
})


# Restricted patterns for simple personal introductions.
# Uncertain or compound statements must retain retrieval.

PERSONAL_STATEMENT_PATTERNS = (
    # English and mixed-script names.
    re.compile(
        r"my name is "
        r"[a-z\u0900-\u097f]+"
        r"(?: [a-z\u0900-\u097f]+){0,2}"
    ),
    re.compile(
        r"my city is "
        r"[a-z\u0900-\u097f]+"
        r"(?: [a-z\u0900-\u097f]+){0,2}"
    ),

    # Hindi
    re.compile(
        r"मेरा नाम "
        r"[\u0900-\u097f]+"
        r"(?: [\u0900-\u097f]+){0,2} है"
    ),

    # Marathi
    re.compile(
        r"(?:माझं|माझे) नाव "
        r"[\u0900-\u097f]+"
        r"(?: [\u0900-\u097f]+){0,2} आहे"
    ),

    # Hinglish
    re.compile(
        r"mera naam [a-z]+(?: [a-z]+){0,2} hai"
    ),
)


# Additional guard for question words, conjunctions,
# and potentially compound statements.

PERSONAL_STATEMENT_BLOCKERS = frozenset({
    # English question words and conjunctions
    "and", "or", "but", "what", "why", "how",
    "where", "when", "which", "who",
    "please", "tell", "need", "want",

    # Business-related terms
    "price", "fee", "policy", "loan",
    "registration", "account", "change",
    "update", "correct", "help", "required",
    "certificate", "document", "application",
    "delivery", "service", "payment",

    # Complaints, negation and status descriptions
    "not", "never", "incorrect", "wrong",
    "updated", "supported", "unsupported",
    "invalid", "missing", "blocked",
    "rejected", "pending", "unavailable",
    "available", "registered", "changed",
    "verified", "unverified", "problem",
    "issue", "error", "different",
    "eligible", "ineligible", "listed",
    "recorded", "deleted", "displayed",

    # Hindi
    "क्या", "क्यों", "कैसे", "कहाँ",
    "और", "लेकिन", "बताओ", "चाहिए",
    "गलत", "सही", "नहीं", "बदला",
    "समस्या", "दिक्कत", "उपलब्ध",
    "अपडेट", "अमान्य", "दर्ज",

    # Marathi
    "काय", "कसे", "कशी", "कुठे",
    "आणि", "पण", "सांगा", "पाहिजे",
    "किती", "किंमत", "शुल्क", "फी",
    "चुकीचे", "चुकीचं", "चुकीचा",
    "नाही", "चूक", "बदलले",
    "अडचण", "उपलब्ध", "नोंदवले",

    # Hinglish
    "kya", "kaise", "aur", "lekin",
    "batao", "chahiye", "kitna", "kitni",
    "galat", "sahi", "nahi", "nahin",
    "badalna", "dikkat", "samasya",
})



def is_personal_statement(query: str) -> bool:
    """Recognize narrowly scoped personal introductions."""

    # Questions should not be treated as introductions.
    if "?" in query:
        return False

    normalized = normalize_query(query)

    words = set(normalized.split())

    if words & PERSONAL_STATEMENT_BLOCKERS:
        return False

    return any(
        pattern.fullmatch(normalized)
        for pattern in PERSONAL_STATEMENT_PATTERNS
    )


def normalize_query(query: str) -> str:
    """Normalize text without changing its original meaning."""

    normalized = unicodedata.normalize(
        "NFC",
        query,
    ).casefold().strip()

    normalized = normalized.replace("’", "'")

    normalized = re.sub(
        r"[?!.,।]+$",
        "",
        normalized,
    ).strip()

    normalized = re.sub(
        r"\s+",
        " ",
        normalized,
    )

    return normalized



def classify_query(query: str) -> QueryRoute:
    """
    Identify clearly conversation-only requests.

    Unrecognized, mixed, ambiguous, and business-specific
    requests retain normal knowledge retrieval.
    """

    normalized = normalize_query(query)

    if normalized in CONVERSATION_QUERIES:
        return QueryRoute.CONVERSATION

    if is_conversational_acknowledgement(query):
        return QueryRoute.CONVERSATION

    if normalized in PERSONAL_RECALL_QUERIES:
        return QueryRoute.CONVERSATION

    if is_personal_statement(query):
        return QueryRoute.CONVERSATION

    # Conservative default.
    return QueryRoute.KNOWLEDGE



def should_skip_rag(query: str) -> bool:
    """Return True only for recognized conversation-only queries."""

    return classify_query(query) == QueryRoute.CONVERSATION
