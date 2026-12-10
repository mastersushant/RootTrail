"""Task roles: callers name a role, never a model or a serving engine (R7)."""

from enum import StrEnum


class TaskRole(StrEnum):
    """The model-using roles of the investigation pipeline and incident memory."""

    PLANNER = "planner"
    ANALYST = "analyst"
    VERIFIER = "verifier"
    SUMMARIZER = "summarizer"
    EMBEDDING = "embedding"

    @property
    def is_chat(self) -> bool:
        """Whether the role is served by a chat (structured output) profile."""
        return self is not TaskRole.EMBEDDING


CHAT_ROLES: tuple[TaskRole, ...] = tuple(role for role in TaskRole if role.is_chat)
