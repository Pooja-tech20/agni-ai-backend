
"""Unit tests for bounded voice conversation memory."""

import pytest

from app.voice.conversation_memory import ConversationMemory


def test_empty_memory():
    memory = ConversationMemory()

    assert memory.get_history() == []
    assert memory.turn_count == 0
    assert memory.token_count == 0


def test_conversation_recall():
    memory = ConversationMemory()

    memory.add_turn(
        "My name is Rahul.",
        "Nice to meet you, Rahul.",
    )

    assert memory.get_history() == [
        {
            "role": "user",
            "content": "My name is Rahul.",
        },
        {
            "role": "assistant",
            "content": "Nice to meet you, Rahul.",
        },
    ]


def test_message_order():
    memory = ConversationMemory()

    memory.add_turn("Question 1", "Answer 1")
    memory.add_turn("Question 2", "Answer 2")

    history = memory.get_history()

    assert [message["content"] for message in history] == [
        "Question 1",
        "Answer 1",
        "Question 2",
        "Answer 2",
    ]


def test_maximum_turns():
    memory = ConversationMemory(
        max_turns=5,
        max_tokens=1000,
    )

    for i in range(1, 8):
        memory.add_turn(
            f"Question {i}",
            f"Answer {i}",
        )

    assert memory.turn_count == 5

    history = memory.get_history()

    assert history[0]["content"] == "Question 3"
    assert history[-1]["content"] == "Answer 7"
    assert len(history) == 10


def test_token_budget():
    memory = ConversationMemory(
        max_turns=100,
        max_tokens=50,
    )

    for i in range(10):
        memory.add_turn(
            f"Customer question number {i}",
            f"Assistant answer number {i}",
        )

    assert 0 < memory.turn_count < 10
    assert memory.token_count <= 50

    assert memory.get_history()[-1]["content"] == (
        "Assistant answer number 9"
    )


def test_oversized_turn():
    memory = ConversationMemory(
        max_turns=5,
        max_tokens=20,
    )

    memory.add_turn(
        "Long customer question. " * 100,
        "Long assistant answer. " * 100,
    )

    assert memory.token_count <= 20
    assert memory.turn_count == 0


def test_interrupted_response():
    memory = ConversationMemory()

    memory.add_turn(
        "Tell me about TVS Raider.",
        "TVS Raider is a motorcycle...",
        interrupted=True,
    )

    assert memory.get_history() == [
        {
            "role": "user",
            "content": "Tell me about TVS Raider.",
        }
    ]


def test_multilingual_memory():
    memory = ConversationMemory()

    turns = [
        (
            "मला TVS Raider बद्दल माहिती पाहिजे.",
            "तुम्हाला कोणती माहिती हवी आहे?",
        ),
        (
            "इसकी कीमत कितनी है?",
            "आप कौन सा मॉडल चाहते हैं?",
        ),
        (
            "Base model ki price batao.",
            "I can check the base model price.",
        ),
    ]

    for question, answer in turns:
        memory.add_turn(question, answer)

    history = memory.get_history()

    assert memory.turn_count == 3

    assert history[0]["content"] == turns[0][0]
    assert history[2]["content"] == turns[1][0]
    assert history[4]["content"] == turns[2][0]
    assert history[5]["content"] == turns[2][1]


def test_session_isolation():
    customer_a = ConversationMemory()
    customer_b = ConversationMemory()

    customer_a.add_turn(
        "I want TVS Raider.",
        "Certainly.",
    )

    customer_b.add_turn(
        "I want TVS Jupiter.",
        "Certainly.",
    )

    assert customer_a.get_history()[0]["content"] == (
        "I want TVS Raider."
    )

    assert customer_b.get_history()[0]["content"] == (
        "I want TVS Jupiter."
    )

    customer_a.clear()

    assert customer_a.turn_count == 0
    assert customer_b.turn_count == 1


def test_clear_memory():
    memory = ConversationMemory()

    memory.add_turn("Hello", "Hi")
    memory.clear()

    assert memory.turn_count == 0
    assert memory.token_count == 0
    assert memory.get_history() == []


def test_blank_user_message():
    memory = ConversationMemory()

    memory.add_turn("   ", "Hello")

    assert memory.turn_count == 0
    assert memory.get_history() == []


def test_history_is_independent_copy():
    memory = ConversationMemory()

    memory.add_turn("Hello", "Hi")

    history = memory.get_history()
    history[0]["content"] = "Modified externally"
    history.clear()

    assert memory.get_history()[0]["content"] == "Hello"
    assert memory.turn_count == 1


@pytest.mark.parametrize(
    "max_turns,max_tokens",
    [
        (0, 1000),
        (-1, 1000),
        (5, 0),
        (5, -1),
    ],
)
def test_invalid_configuration(max_turns, max_tokens):
    with pytest.raises(ValueError):
        ConversationMemory(
            max_turns=max_turns,
            max_tokens=max_tokens,
        )


@pytest.mark.parametrize("turns", [10, 20, 50])
def test_full_session_retention(turns):

    memory = ConversationMemory()

    for i in range(turns):
        memory.add_turn(
            f"Question {i}",
            f"Answer {i}",
        )

    assert memory.total_turn_count == turns
    assert len(memory.get_full_history()) == turns * 2

    assert memory.get_full_history()[0]["content"] == (
        "Question 0"
    )


def test_complete_context_when_budget_allows():

    memory = ConversationMemory(
        max_tokens=2000,
    )

    for i in range(20):
        memory.add_turn(
            f"Question {i}",
            f"Answer {i}",
        )

    assert memory.turn_count == 20
    assert memory.get_history() == memory.get_full_history()


def test_old_information_retrieval():

    memory = ConversationMemory(
        max_tokens=300,
        recent_turns=3,
    )

    memory.add_turn(
        "My name is Rahul.",
        "Nice to meet you, Rahul.",
    )

    for i in range(50):
        memory.add_turn(
            f"Question about product number {i}",
            f"Information about product number {i}",
        )

    history = memory.get_history(
        query="What is my name?"
    )

    assert any(
        message["content"] == "My name is Rahul."
        for message in history
    )

    assert memory.total_turn_count == 51

    assert memory.get_context_stats(
        query="What is my name?"
    )["selected_tokens"] <= 300


def test_old_multilingual_information():

    memory = ConversationMemory(
        max_tokens=300,
        recent_turns=3,
    )

    memory.add_turn(
        "माझं नाव राहुल आहे.",
        "नमस्कार राहुल.",
    )

    for i in range(30):
        memory.add_turn(
            f"Question about product {i}",
            f"Product information {i}",
        )

    history = memory.get_history(
        query="माझं नाव काय आहे?"
    )

    assert any(
        message["content"] == "माझं नाव राहुल आहे."
        for message in history
    )


def test_complete_history_survives_context_limit():

    memory = ConversationMemory(
        max_turns=5,
        max_tokens=1000,
    )

    for i in range(20):
        memory.add_turn(
            f"Question {i}",
            f"Answer {i}",
        )

    assert memory.turn_count == 5
    assert memory.total_turn_count == 20

    assert len(memory.get_full_history()) == 40


def test_interrupted_full_history():

    memory = ConversationMemory()

    memory.add_turn(
        "Tell me about refunds.",
        "Unfinished assistant answer",
        interrupted=True,
    )

    assert memory.get_full_history() == [
        {
            "role": "user",
            "content": "Tell me about refunds.",
        }
    ]


def test_clear_complete_history():

    memory = ConversationMemory()

    memory.add_turn("Hello", "Hi")
    memory.clear()

    assert memory.total_turn_count == 0
    assert memory.total_token_count == 0
    assert memory.get_full_history() == []
    assert memory.get_history() == []

@pytest.mark.parametrize("turns", [50, 100, 200])
def test_long_session_memory(turns):

    memory = ConversationMemory(
        max_turns=None,
        max_tokens=4000,
        recent_turns=10,
    )

    memory.add_turn(
        "My name is Rahul and my budget is 90000 rupees.",
        "I understand your requirements.",
    )

    for i in range(turns):
        memory.add_turn(
            f"Tell me about product number {i}.",
            f"Here are the available product details for item {i}.",
        )

    assert memory.total_turn_count == turns + 1

    for query in [
        "What is my name?",
        "What is my budget?",
    ]:
        history = memory.get_history(query=query)

        assert any(
            message["content"] ==
            "My name is Rahul and my budget is 90000 rupees."
            for message in history
        )

        stats = memory.get_context_stats(query=query)

        assert stats["selected_tokens"] <= 4000