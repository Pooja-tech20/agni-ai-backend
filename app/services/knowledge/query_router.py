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

    # Combined greetings
    "hello how are you",
    "hi how are you",
    "hey how are you",
    "good morning how are you",
    "good afternoon how are you",
    "good evening how are you",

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

# Complete questions about the assistant's own identity.
# Mixed or business-specific requests must retain retrieval.

AGENT_IDENTITY_QUERIES = frozenset({
    # English
    "what is your name",
    "what's your name",
    "may i know your name",
    "can you tell me your name",
    "tell me your name",
    "who are you",
    "what should i call you",

    # Hindi
    "आपका नाम क्या है",
    "तुम्हारा नाम क्या है",
    "आप कौन हैं",
    "तुम कौन हो",
    "अपना नाम बताइए",
    "अपना नाम बताओ",

    # Marathi
    "तुमचं नाव काय आहे",
    "तुमचे नाव काय आहे",
    "तुमचं नाव काय",
    "तुझं नाव काय आहे",
    "तुझे नाव काय आहे",
    "तुम्ही कोण आहात",
    "तू कोण आहेस",
    "तुमचं नाव सांगा",
    "तुमचे नाव सांगा",

    # Hinglish
    "aapka naam kya hai",
    "apka naam kya hai",
    "tumhara naam kya hai",
    "aap ka naam kya hai",
    "aap kaun ho",
    "aap kaun hain",
    "tum kaun ho",
    "apna naam batao",
    "apna naam bataiye",
})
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

    # Extended English personal recall
    "what is my name now",
    "what's my name now",
    "what is my budget",
    "what's my budget",
    "what budget did i mention",
    "what budget did i mention earlier",
    "what budget did i tell you",
    "do you remember my budget",
    "how much budget did i mention",
    "how much was my budget",
    "what was my budget",
    "which city do i live in",
    "what city did i mention",
    "where do i live",
    "what is my name and my budget",
    "what is my name and what is my budget",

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

    # Extended Hindi personal recall
    "अब मेरा नाम क्या है",
    "मेरा बजट कितना है",
    "मेरा बजट क्या है",
    "मैंने आपको कितना बजट बताया था",
    "मैंने कितना बजट बताया था",
    "मेरा नाम क्या है और मेरा बजट कितना है",
    "मैं कहाँ रहता हूँ",
    "मैं कहाँ रहती हूँ",
    "मैं कहां रहता हूं",
    "मैं कहां रहती हूं",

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

    # Extended Marathi personal recall
    "आता माझं नाव काय आहे",
    "आता माझे नाव काय आहे",
    "माझं बजेट किती आहे",
    "माझे बजेट किती आहे",
    "माझा बजेट किती आहे",
    "मी किती बजेट सांगितलं",
    "मी तुम्हाला किती बजेट सांगितलं होतं",
    "माझं नाव काय आहे आणि माझं बजेट किती आहे",
    "माझे नाव काय आहे आणि माझे बजेट किती आहे",

    # Hinglish
    "mera naam kya hai",
    "mera naam yaad hai",
    "maine abhi kya pucha",
    "aapne abhi kya bataya",
    "maine abhi kya kaha",

    # Extended Hinglish personal recall
    "mera budget kitna hai",
    "mera budget kya hai",
    "maine kitna budget bataya tha",
    "ab mera naam kya hai",
    "mera naam aur budget kya hai",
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


# Restricted patterns for personal details.
# These do not contain hardcoded customer information.

PERSONAL_DETAIL_PATTERNS = (
    # English budget statements.
    re.compile(
        r"(?:my budget is|my budget was) "
        r"(?:₹ ?|inr |rs\.? )?"
        r"\d[\d,]*(?:\.\d+)?"
        r"(?: rupees| rs| inr| thousand| lakh| lakhs)?"
    ),

    # English residence statements.
    re.compile(
        r"i live in "
        r"[a-z\u0900-\u097f]+"
        r"(?: [a-z\u0900-\u097f]+){0,2}"
    ),

    # Hindi budget statements.
    re.compile(
        r"मेरा बजट "
        r"(?:₹ ?)?[\d,]+"
        r"(?: रुपये)? है"
    ),

    # Marathi budget statements.
    re.compile(
        r"(?:माझं|माझे|माझा) बजेट "
        r"(?:₹ ?)?[\d,]+"
        r"(?: रुपये)? आहे"
    ),
)


# Explicit personal name corrections.
# Supports English and Devanagari names.

PERSONAL_NAME_CORRECTION_PATTERN = re.compile(
    r"(?:actually[,]? )?"
    r"my name is "
    r"(?P<new>[a-z\u0900-\u097f]+"
    r"(?: [a-z\u0900-\u097f]+){0,2})"
    r"[,]? not "
    r"(?P<old>[a-z\u0900-\u097f]+"
    r"(?: [a-z\u0900-\u097f]+){0,2})"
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


def is_conversational_greeting(query: str) -> bool:
    """Recognize complete greetings with STT punctuation."""

    normalized = normalize_query(query)

    normalized = re.sub(
        r"[,.;!?।]+",
        " ",
        normalized,
    )

    normalized = re.sub(
        r"\s+",
        " ",
        normalized,
    ).strip()

    return normalized in CONVERSATION_QUERIES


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


def is_personal_detail(query: str) -> bool:
    """Recognize personal details and explicit name corrections."""

    if "?" in query:
        return False

    normalized = normalize_query(query)

    # Check explicit corrections separately because "not"
    # is intentionally blocked in ordinary personal statements.
    correction = PERSONAL_NAME_CORRECTION_PATTERN.fullmatch(
        normalized
    )

    if correction:
        names = (
            correction.group("new")
            + " "
            + correction.group("old")
        )

        words = set(names.split())

        return not bool(
            words & PERSONAL_STATEMENT_BLOCKERS
        )

    # Reject statements containing potentially business-related
    # requests, questions, or compound instructions.
    words = set(
        re.split(
            r"[\s,.;:!?।]+",
            normalized,
        )
    )

    if words & PERSONAL_STATEMENT_BLOCKERS:
        return False

    return any(
        pattern.fullmatch(normalized)
        for pattern in PERSONAL_DETAIL_PATTERNS
    )



# Only entire identity requests with optional polite introductory phrases.
_IDENTITY_REQUEST_PATTERN = re.compile(
    r"(?:(?:please|first|first of all|okay|ok) )*"
    r"(?:tell me your name|what is your name|what's your name|who are you)"
    r"(?: please)?"
)
_MARATHI_IDENTITY_PATTERN = re.compile(
    r"(?:(?:सगळ्यात पहिले|सर्वात पहिले|सर्वप्रथम|आधी|पहिले|कृपया|मला) )*"
    r"(?:तुझं|तुझे|तुमचं|तुमचे) नाव (?:सांग|सांगा|सांगशील का|सांगाल का|काय आहे|काय)"
)
_HINDI_IDENTITY_PATTERN = re.compile(
    r"(?:(?:पहले|सबसे पहले|कृपया|मुझे) )*"
    r"(?:अपना|आपका|तुम्हारा) नाम (?:बताओ|बताइए|बताएं|क्या है)"
)


def is_agent_identity_request(query: str) -> bool:
    normalized = normalize_query(query)
    return normalized in AGENT_IDENTITY_QUERIES or any(
        pattern.fullmatch(normalized)
        for pattern in (
            _IDENTITY_REQUEST_PATTERN,
            _MARATHI_IDENTITY_PATTERN,
            _HINDI_IDENTITY_PATTERN,
        )
    )

def is_conversation_recall(query: str) -> bool:
    normalized = normalize_query(query)

    if normalized in PERSONAL_RECALL_QUERIES:
        return True

    patterns = (
        # English
        r"what (?:was|is) the first question i asked(?: you)?",
        r"what did i ask(?: you)? (?:first|initially)",
        r"what was my first question",

        # Marathi
        r"मी (?:तुला |तुम्हाला )?"
        r"(?:सगळ्यात पहिला|सर्वात पहिला|पहिला) "
        r"प्रश्न (?:कोणता|कुठला|काय) विचारला(?: होता)?",

        r"मी (?:तुला |तुम्हाला )?"
        r"(?:कोणता|कुठला|काय) प्रश्न विचारला(?: होता)? "
        r"(?:सगळ्यात पहिले|सर्वात पहिले|पहिले)",

        # Hindi
        r"मैंने (?:आपसे |तुमसे )?"
        r"(?:सबसे पहले|पहले) क्या पूछा(?: था)?",

        r"मेरा पहला सवाल क्या था",

        # Hinglish
        r"maine (?:aapse |tumse )?"
        r"(?:sabse pehle|pehle) kya pucha(?: tha)?",
    )

    return any(
        re.fullmatch(pattern, normalized)
        for pattern in patterns
    )

def classify_query(query: str) -> QueryRoute:
    """
    Identify clearly conversation-only requests.

    Unrecognized, mixed, ambiguous, and business-specific
    requests retain normal knowledge retrieval.
    """

    normalized = normalize_query(query)

    # Simple and combined greetings.
    if is_conversational_greeting(query):
        return QueryRoute.CONVERSATION

    # Complete conversational acknowledgements.
    if is_conversational_acknowledgement(query):
        return QueryRoute.CONVERSATION

    # Agent identity is already available in the system prompt.
    if is_agent_identity_request(query):
        return QueryRoute.CONVERSATION

    # Recall information from the current conversation.
    if is_conversation_recall(query):
        return QueryRoute.CONVERSATION

    # Simple personal introductions.
    if is_personal_statement(query):
        return QueryRoute.CONVERSATION

    # Personal budgets, residence and explicit name corrections.
    if is_personal_detail(query):
        return QueryRoute.CONVERSATION

    # Conservative default: retain knowledge retrieval.
    return QueryRoute.KNOWLEDGE


def should_skip_rag(query: str) -> bool:
    """Return True only for recognized conversation-only queries."""

    return classify_query(query) == QueryRoute.CONVERSATION
