
"""Full-session history with bounded LLM context."""

from __future__ import annotations

import re
import unicodedata

from dataclasses import dataclass

import tiktoken


@dataclass(frozen=True)
class ConversationTurn:
    """One processed user turn and completed assistant response."""

    user: str
    assistant: str = ""


class ConversationMemory:
    """Retain session history and select bounded LLM context."""

    def __init__(
        self,
        max_turns: int | None = None,
        max_tokens: int = 4000,
        recent_turns: int = 10,
    ) -> None:

        if max_turns is not None and max_turns < 1:
            raise ValueError("max_turns must be positive.")

        if max_tokens < 1:
            raise ValueError("max_tokens must be positive.")

        if recent_turns < 1:
            raise ValueError("recent_turns must be positive.")

        self.max_turns = max_turns
        self.max_tokens = max_tokens
        self.recent_turns = recent_turns

        self._turns: list[ConversationTurn] = []
        self._token_costs: list[int] = []

        self._encoding = tiktoken.get_encoding("o200k_base")

    def _count_tokens(self, text: str) -> int:

        return len(
            self._encoding.encode(
                text,
                disallowed_special=(),
            )
        )

    def _turn_tokens(self, turn: ConversationTurn) -> int:

        total = self._count_tokens(turn.user) + 4

        if turn.assistant:
            total += self._count_tokens(turn.assistant) + 4

        return total

    @property
    def total_turn_count(self) -> int:
        """Return all processed turns in the session."""

        return len(self._turns)

    @property
    def total_token_count(self) -> int:
        """Return estimated tokens across the complete history."""

        return sum(self._token_costs)

    @property
    def turn_count(self) -> int:
        """Return turns selected for default LLM context."""

        return len(self._select_indices())

    @property
    def token_count(self) -> int:
        """Return estimated tokens in default LLM context."""

        return sum(
            self._token_costs[index]
            for index in self._select_indices()
        )

    def add_turn(
        self,
        user: str,
        assistant: str = "",
        *,
        interrupted: bool = False,
    ) -> None:

        user = user.strip()
        assistant = assistant.strip()

        if not user:
            return

        if interrupted:
            assistant = ""

        turn = ConversationTurn(
            user=user,
            assistant=assistant,
        )

        self._turns.append(turn)
        self._token_costs.append(
            self._turn_tokens(turn)
        )

    @staticmethod
    def _normalize(text: str) -> str:

        return unicodedata.normalize(
            "NFC", text
        ).casefold()

    @classmethod
    def _words(cls, text: str) -> set[str]:

        return {
            word
            for word in re.split(
                r"[\s,.;:!?।]+",
                cls._normalize(text),
            )
            if len(word) >= 3
        }

    @classmethod
    def _relevance_score(
        cls,
        query: str,
        turn: ConversationTurn,
    ) -> int:

        query_words = cls._words(query)
        user_words = cls._words(turn.user)
        assistant_words = cls._words(turn.assistant)

        return (
            2 * len(query_words & user_words)
            + len(query_words & assistant_words)
        )

    def _select_indices(
        self,
        query: str = "",
    ) -> list[int]:
        """Select recent and relevant older turns."""

        if not self._turns:
            return []

        limit = (
            self.max_turns
            if self.max_turns is not None
            else len(self._turns)
        )

        # Return complete history when it fits.
        if (
            len(self._turns) <= limit
            and self.total_token_count <= self.max_tokens
        ):
            return list(range(len(self._turns)))

        selected: set[int] = set()
        used_tokens = 0

        def include(index: int) -> bool:

            nonlocal used_tokens

            if index in selected:
                return False

            if len(selected) >= limit:
                return False

            cost = self._token_costs[index]

            if used_tokens + cost > self.max_tokens:
                return False

            selected.add(index)
            used_tokens += cost

            return True

        # Preserve immediate conversation continuity.
        recent_start = max(
            0,
            len(self._turns) - self.recent_turns,
        )

        for index in range(
            len(self._turns) - 1,
            recent_start - 1,
            -1,
        ):

            if not include(index):
                break

        # Retrieve relevant older turns locally.
        if query.strip():

            scored = [
                (
                    self._relevance_score(query, turn),
                    index,
                )
                for index, turn in enumerate(self._turns)
                if index not in selected
            ]

            scored.sort(reverse=True)

            for score, index in scored:

                if score <= 0:
                    break

                include(index)

        # Fill remaining budget with recent available turns.
        for index in range(
            len(self._turns) - 1,
            -1,
            -1,
        ):
            include(index)

        return sorted(selected)

    @staticmethod
    def _build_history(
        turns: list[ConversationTurn],
    ) -> list[dict[str, str]]:

        history: list[dict[str, str]] = []

        for turn in turns:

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

    def get_history(
        self,
        query: str = "",
    ) -> list[dict[str, str]]:
        """Return bounded context relevant to the latest query."""

        indices = self._select_indices(query)

        return self._build_history([
            self._turns[index]
            for index in indices
        ])

    def get_full_history(self) -> list[dict[str, str]]:
        """Return the complete session conversation."""

        return self._build_history(self._turns)

    def get_context_stats(
        self,
        query: str = "",
    ) -> dict[str, int]:

        indices = self._select_indices(query)

        return {
            "total_turns": self.total_turn_count,
            "total_tokens": self.total_token_count,
            "selected_turns": len(indices),
            "selected_tokens": sum(
                self._token_costs[index]
                for index in indices
            ),
        }

    def clear(self) -> None:

        self._turns.clear()
        self._token_costs.clear()
