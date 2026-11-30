
import pytest

from app.services.knowledge.query_router import (
    QueryRoute,
    classify_query,
    normalize_query,
    should_skip_rag,
)


@pytest.mark.parametrize(
    "query",
    [
        # English greetings
        "Hello",
        "Hi",
        "Good morning",
        "How are you?",
        "Thank you.",
        "Goodbye",

        # English personal statements
        "My name is Rahul.",
        "My name is Rahul Sharma.",
        "My city is Nashik.",
        "My city is New Delhi.",
        "My name is.",

        # English conversation recall
        "What is my name?",
        "What's my name?",
        "Do you remember my name?",
        "What is my city?",
        "Where did I say I live?",
        "What did you just tell me?",
        "Repeat your last answer.",
        "What is my name and where do I live?",
        "What is my name Where do I live?",

        # Marathi
        "नमस्कार",
        "तुम्ही कसे आहात?",
        "माझं नाव राहुल आहे.",
        "माझं नाव काय आहे?",
        "माझं नाव काय आहे आणि मी कुठे राहतो",
        "तुम्ही मला आता काय सांगितलं",
        "तुम्ही मला आत्ता काय सांगितलं?",

        # Hindi
        "नमस्ते",
        "आप कैसे हैं?",
        "मेरा नाम राहुल है।",
        "मेरा नाम क्या है?",
        "मेरा नाम क्या है और मैं किधर रहता हूं?",
        "मैंने अभी क्या पूछा था?",

        # Hinglish and mixed script
        "Mera naam Rahul hai.",
        "Mera naam kya hai?",
        "Aap kaise ho?",
        "My name is राहुल शर्मा",
        "My city is नाशिक",

        # Normalization
        "  HELLO!!!  ",
        "What   is   my   name?",
        "What’s my name?",
    ],
)
def test_conversation_queries(query):
    assert classify_query(query) == QueryRoute.CONVERSATION
    assert should_skip_rag(query) is True


@pytest.mark.parametrize(
    "query",
    [
        # Business questions
        "What is the registration fee?",
        "What are your working hours?",
        "What is the refund policy?",
        "What is the company's name?",
        "What documents are required?",
        "How can I apply for a loan?",

        # Context-dependent questions
        "What is its price?",
        "And warranty?",
        "Is it available?",
        "How much does it cost?",
        "What about the other one?",

        # Mixed conversation and business requests
        "My name is Rahul. What is the fee?",
        "My name is Rahul and I need a loan",
        "My city is Nashik. Is delivery available?",
        "Thank you. What is the refund policy?",
        "Hello, what is the registration fee?",
        "My name is Rahul please help",

        # Personal information related to business
        "How do I change my name?",
        "What is my name on the certificate?",
        "My name is incorrect",
        "My name is not updated",
        "My city is not supported",
        "My name is Rahul?",

        # Marathi business queries
        "नोंदणी शुल्क किती आहे?",
        "गाडीची किंमत किती आहे?",
        "ग्राहक सेवेची वेळ काय आहे?",
        "माझं नाव राहुल आहे आणि मला कर्ज पाहिजे",
        "माझं नाव कसं बदलायचं?",
        "तिची किंमत किती आहे?",

        # Hindi business queries
        "रजिस्ट्रेशन फीस कितनी है?",
        "रिफंड पॉलिसी क्या है?",
        "मेरा नाम राहुल है और मुझे लोन चाहिए",
        "मेरा नाम कैसे बदल सकते हैं?",
        "इसकी कीमत कितनी है?",

        # Hinglish business queries
        "Registration fee kitni hai?",
        "Mera naam Rahul hai aur loan chahiye",
        "Iski price kya hai?",

        # Unknown or ambiguous queries
        "",
        "   ",
        "Something else",
        "Yes",
        "No",
        "Can you explain?",
    ],
)
def test_knowledge_queries(query):
    assert classify_query(query) == QueryRoute.KNOWLEDGE
    assert should_skip_rag(query) is False


def test_normalize_case():
    assert normalize_query("HELLO") == "hello"


def test_normalize_whitespace():
    assert normalize_query("  how   are you  ") == "how are you"


def test_normalize_punctuation():
    assert normalize_query("Hello!!!") == "hello"


def test_normalize_hindi_punctuation():
    assert normalize_query("नमस्ते।") == "नमस्ते"


def test_normalize_apostrophe():
    assert normalize_query("What’s my name?") == "what's my name"


@pytest.mark.parametrize(
    "query",
    [
        "My name is wrong",
        "My name is missing",
        "My name is invalid",
        "My name is not verified",
        "My name is already registered",
        "My name is incorrectly displayed",
        "My city is unavailable",
        "My city is not listed",
        "My city is unsupported",
        "मेरा नाम गलत है",
        "मेरा नाम सही नहीं है",
        "माझं नाव चुकीचं आहे",
        "माझे नाव चुकीचे आहे",
        "Mera naam galat hai",
        "Mera naam sahi nahi hai",
    ],
)
def test_personal_statement_false_bypass(query):
    assert classify_query(query) == QueryRoute.KNOWLEDGE
    assert should_skip_rag(query) is False


@pytest.mark.parametrize(
    "query",
    [
        "OK",
        "Okay",
        "Ok thanks",
        "Ok thank you",
        "OK, thank you!",
        "Alright, thank you so much",
        "Great, thanks",
        "Perfect thank you",
        "Thanks a lot",
        "Got it, thanks",
        "Understood, thank you",
        "Okay thank you bye",
        "ठीक है धन्यवाद",
        "अच्छा शुक्रिया",
        "ठीक आहे धन्यवाद",
        "बरं धन्यवाद",
        "समजलं धन्यवाद",
        "Okay shukriya",
        "Theek hai thanks",
        "Okay ठीक आहे धन्यवाद",
    ],
)
def test_acknowledgement_combinations(query):
    from app.services.knowledge.query_router import (
        should_skip_rag,
    )

    assert should_skip_rag(query) is True


@pytest.mark.parametrize(
    "query",
    [
        "OK what is the price?",
        "Thanks tell me the refund policy",
        "Okay how much?",
        "OK warranty",
        "Thanks for the registration information",
        "OK but I need a refund",
        "Great what documents are required",
        "Okay is it available?",
        "ठीक है इसकी कीमत कितनी है",
        "धन्यवाद लेकिन रिफंड कब मिलेगा",
        "ठीक आहे त्याची किंमत किती आहे",
        "बरं मग वॉरंटी किती",
        "Okay iska price kya hai",
        "Thanks aur documents",
        "Okay?",
    ],
)
def test_acknowledgement_business_guard(query):
    from app.services.knowledge.query_router import (
        should_skip_rag,
    )

    assert should_skip_rag(query) is False

@pytest.mark.parametrize(
    "query",
    [
        "त्यासाठी किती पैसे द्यावे लागतील?",
        "यासाठी कोणते documents लागतील?",
        "त्यापैकी कोणती चांगली आहे?",
        "त्यामुळे काय फायदा होईल?",
        "उससे कितना फायदा होगा?",
        "इससे क्या फायदा होगा?",
        "Usse kitna fayda hoga?",
        "Isse kya benefit milega?",
    ],
)
def test_extended_multilingual_context_references(query):

    from app.services.knowledge.query_rewriter import (
        needs_context_rewrite,
    )

    history = [
        {
            "role": "user",
            "content": "Tell me about TVS Raider.",
        },
        {
            "role": "assistant",
            "content": "TVS Raider is a motorcycle.",
        },
    ]

    assert needs_context_rewrite(query, history) is True
    assert needs_context_rewrite(query, []) is False


@pytest.mark.parametrize(
    "query",
    [
        "Hello. How are you?",
        "Hi, how are you?",
        "What is my budget?",
        "What budget did I mention?",
        "What budget did I mention earlier?",
        "What is my name now?",
        "My budget is 90,000 rupees.",
        "My budget is 75000.",
        "I live in Nashik.",
        "Actually, my name is Amit, not Rahul.",
        "Actually, my name is अमित, not Rahul.",
        "What is my name and what is my budget?",
        "माझं नाव काय आहे आणि माझं बजेट किती आहे",
        "माझं बजेट किती आहे?",
        "मेरा बजट कितना है?",
        "मैंने आपको कितना बजट बताया था?",
        "Mera budget kitna hai?",
        "Which city do I live in?",
    ],
)
def test_extended_personal_conversation_routing(query):

    from app.services.knowledge.query_router import (
        should_skip_rag,
    )

    assert should_skip_rag(query) is True


@pytest.mark.parametrize(
    "query",
    [
        "Hello, what is the registration fee?",
        "How are you processing my refund?",
        "What products are available within my budget?",
        "My budget is 90000, what bike should I buy?",
        "My name is Rahul and I need a loan.",
        "My name is incorrect in the registration document.",
        "Actually, my name is Amit, not Rahul. Change my account.",
        "I live in Nashik and need customer service.",
        "माझं बजेट 90000 आहे कोणती गाडी मिळेल?",
        "मेरा बजट 90000 है कौन सी बाइक मिलेगी?",
        "What is my remaining loan amount?",
        "How can I update my name in your records?",
    ],
)
def test_personal_business_queries_retain_rag(query):

    from app.services.knowledge.query_router import (
        should_skip_rag,
    )

    assert should_skip_rag(query) is False
