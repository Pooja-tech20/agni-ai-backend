
"""Bounded, per-session conversation memory for voice agents."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

import tiktoken


@dataclass(frozen=True)
class ConversationTurn:
    """One processed user turn and its completed assistant response."""

    user: str
    assistant: str = ""


class ConversationMemory:
    """Maintain recent conversation history within one voice session."""

    def __init__(
        self,
        max_turns: int = 5,
        max_tokens: int = 1000,
    ) -> None:

        if max_turns < 1:
            raise ValueError("max_turns must be positive.")

        if max_tokens < 1:
            raise ValueError("max_tokens must be positive.")

        self.max_turns = max_turns
        self.max_tokens = max_tokens

        self._turns: deque[ConversationTurn] = deque()

        self._encoding = tiktoken.get_encoding("o200k_base")

    def _count_tokens(self, text: str) -> int:
        """Estimate the number of tokens in text."""

        return len(
            self._encoding.encode(
                text,
                disallowed_special=(),
            )
        )

    def _turn_tokens(self, turn: ConversationTurn) -> int:
        """Estimate turn tokens including message-format overhead."""

        total = self._count_tokens(turn.user) + 4

        if turn.assistant:
            total += self._count_tokens(turn.assistant) + 4

        return total

    @property
    def token_count(self) -> int:
        """Return the estimated tokens retained in memory."""

        return sum(
            self._turn_tokens(turn)
            for turn in self._turns
        )

    @property
    def turn_count(self) -> int:
        """Return the number of retained conversation turns."""

        return len(self._turns)

    def add_turn(
        self,
        user: str,
        assistant: str = "",
        *,
        interrupted: bool = False,
    ) -> None:
        """Store a user question and a completed assistant answer."""

        user = user.strip()
        assistant = assistant.strip()

        if not user:
            return

        # Do not treat interrupted assistant text as delivered speech.
        if interrupted:
            assistant = ""

        self._turns.append(
            ConversationTurn(
                user=user,
                assistant=assistant,
            )
        )

        self._trim()

    def _trim(self) -> None:
        """Remove oldest turns until both memory limits are satisfied."""

        while len(self._turns) > self.max_turns:
            self._turns.popleft()

        while self._turns and self.token_count > self.max_tokens:
            self._turns.popleft()

    def get_history(self) -> list[dict[str, str]]:
        """Return a fresh list of messages in chronological order."""

        history: list[dict[str, str]] = []

        for turn in self._turns:

            history.append({
                "role": "user",
                "content": turn.user,
            })

            if turn.assistant:
                history.append({
                    "role": "assistant",
                    "content": turn.assistant,
                })

        return history

    def clear(self) -> None:
        """Reset the conversation history."""

        self._turns.clear()
