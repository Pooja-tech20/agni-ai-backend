import pytest

from app.services.knowledge.query_router import (
    QueryRoute,
    classify_query,
)


@pytest.mark.parametrize("query", [
    "What is your name?",
    "What's your name?",
    "Who are you?",
    "आपका नाम क्या है?",
    "तुमचं नाव काय आहे?",
    "तुमचे नाव काय आहे?",
    "aapka naam kya hai",
    "Hello? How are you?",
])
def test_conversation_bypass(query):
    assert classify_query(query) == QueryRoute.CONVERSATION


@pytest.mark.parametrize("query", [
    "What is your name and Jupiter's price?",
    "What is the price of TVS Jupiter?",
    "What is its mileage?",
    "Hello, tell me about TVS Jupiter",
    "तुमचं नाव काय आहे आणि किंमत किती आहे?",
    "आपका नाम क्या है और बाइक की कीमत क्या है?",
    "aapka naam kya hai aur price kitna hai",
])
def test_business_queries_retain_rag(query):
    assert classify_query(query) == QueryRoute.KNOWLEDGE
