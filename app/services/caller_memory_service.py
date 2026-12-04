"""Cross-call caller memory, isolated by tenant, agent and normalized phone."""
from __future__ import annotations

import re
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.agent import Agent
from app.models.call import Call
from app.models.caller_memory import CallerMemory

MAX_MEMORY_CHARS = 6000


def normalize_caller_number(value: str | None) -> str | None:
    if not value:
        return None
    raw = value.strip()
    if not raw:
        return None
    # Preserve a leading + and digits only; reject extensions/garbage rather than
    # accidentally merging unrelated caller identities.
    digits = re.sub(r"\D", "", raw)
    if len(digits) < 7 or len(digits) > 15:
        return None
    return ("+" if raw.startswith("+") else "") + digits


def get_caller_memory(
    db: Session, *, client_id: uuid.UUID, agent_id: uuid.UUID, caller_number: str | None
) -> str:
    number = normalize_caller_number(caller_number)
    if not number:
        return ""
    row = db.execute(select(CallerMemory).where(
        CallerMemory.client_id == client_id,
        CallerMemory.agent_id == agent_id,
        CallerMemory.caller_number == number,
    )).scalar_one_or_none()
    return row.memory_text if row else ""


def update_memory_after_call(db: Session, call_id: uuid.UUID) -> bool:
    """Append the completed call's existing AI summary; no transcript guessing."""
    call = db.get(Call, call_id)
    if call is None:
        return False
    agent = db.get(Agent, call.agent_id)
    if agent is None or not agent.memory_enabled:
        return False
    number = normalize_caller_number(call.caller_number)
    summary = (call.summary or "").strip()
    if not number or not summary or call.status != "completed":
        return False

    row = db.execute(select(CallerMemory).where(
        CallerMemory.client_id == call.client_id,
        CallerMemory.agent_id == call.agent_id,
        CallerMemory.caller_number == number,
    ).with_for_update()).scalar_one_or_none()
    if row is None:
        row = CallerMemory(
            client_id=call.client_id,
            agent_id=call.agent_id,
            caller_number=number,
            memory_text="",
        )
        db.add(row)
        db.flush()

    entry = f"Call {call.ended_at.date().isoformat() if call.ended_at else 'recent'}: {summary}"
    existing = row.memory_text.strip()
    # Avoid duplicate appends if the post-call pipeline is retried.
    if row.last_call_id == call.id:
        return False
    combined = (existing + "\n" + entry).strip() if existing else entry
    row.memory_text = combined[-MAX_MEMORY_CHARS:]
    row.last_call_id = call.id
    db.commit()
    return True
