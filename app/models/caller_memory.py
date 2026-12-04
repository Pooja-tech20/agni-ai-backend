import uuid

from sqlalchemy import ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.session import Base
from app.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin


class CallerMemory(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Tenant- and agent-scoped memory associated with a caller phone number."""

    __tablename__ = "caller_memories"
    __table_args__ = (
        UniqueConstraint("client_id", "agent_id", "caller_number", name="uq_caller_memory_scope"),
        Index("ix_caller_memories_agent_updated", "agent_id", "updated_at"),
    )

    client_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("clients.id", ondelete="CASCADE"), nullable=False
    )
    agent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False
    )
    caller_number: Mapped[str] = mapped_column(String(50), nullable=False)
    memory_text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    last_call_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("calls.id", ondelete="SET NULL"), nullable=True
    )
