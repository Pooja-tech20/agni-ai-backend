"""One place that turns "a call ended" into all of its consequences.

finalize_call()        status/duration -> billing -> campaign progress
emit_call_completed()  after post-call analysis -> signed webhook event
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.call import Call
from app.models.agent import Agent
from app.models.call_message import CallMessage
from app.models.campaign import Campaign
from app.models.campaign_contact import CampaignContact
from app.models.contact import Contact
from app.services.billing import settle_call
from app.services.webhook_service import enqueue_event

logger = logging.getLogger(__name__)

# end reasons where trying the contact again later makes sense
RETRYABLE_REASONS = {"no_answer", "busy", "provider_error", "failed", "unreachable"}

# The call never connected (or we cannot tell): never charge for ring/stuck time.
UNBILLED_REASONS = {"no_answer", "busy", "canceled", "provider_error", "unreachable", "timeout"}


def _aware(dt: datetime | None) -> datetime | None:
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def finalize_call(
    db: Session,
    call_id: uuid.UUID,
    status: str,
    end_reason: str | None = None,
    *,
    provider_duration: int | None = None,
    recording_url: str | None = None,
    ended_at: datetime | None = None,
) -> Call | None:
    """Close a call exactly once. Safe to call repeatedly (later calls no-op)."""
    call = db.execute(
        select(Call).where(Call.id == call_id).with_for_update()
    ).scalar_one_or_none()
    if call is None or call.status != "in_progress":
        return None

    now = ended_at or datetime.now(timezone.utc)
    call.status = status
    call.ended_at = now
    call.end_reason = end_reason
    if recording_url:
        call.recording_url = recording_url

    if provider_duration is not None:
        call.duration_seconds = max(0, int(provider_duration))
    elif end_reason in UNBILLED_REASONS:
        call.duration_seconds = 0
    elif call.started_at is not None:
        call.duration_seconds = max(0, int((now - _aware(call.started_at)).total_seconds()))
    else:
        call.duration_seconds = 0

    db.flush()
    # Only calls that actually connected cost anything (duration > 0).
    settle_call(db, call)
    _advance_campaign(db, call)
    if status == "failed":
        enqueue_event(db, call.client_id, "call.failed", _call_summary(call))
        # Agent Builder webhooks are queued in the same transaction as finalization.
        try:
            from app.services.agent_webhook_service import enqueue_agent_webhooks
            enqueue_agent_webhooks(db, call.id, "call.failed", commit=False)
        except Exception:
            logger.exception("Could not queue Agent call.failed webhook for call %s", call.id)
    db.commit()
    return call


def _advance_campaign(db: Session, call: Call) -> None:
    if call.campaign_id is None:
        return
    campaign = db.get(Campaign, call.campaign_id)
    if campaign is None:
        return

    campaign.running_calls = max(0, (campaign.running_calls or 0) - 1)
    if call.status == "completed":
        campaign.successful_calls = (campaign.successful_calls or 0) + 1

    cc = db.execute(
        select(CampaignContact).where(CampaignContact.last_call_id == call.id)
    ).scalar_one_or_none()
    if cc is not None:
        cfg = campaign.settings or {}
        max_attempts = int(cfg.get("max_attempts", 3))
        retry_minutes = int(cfg.get("retry_delay_minutes", 30))
        if call.status == "completed":
            cc.status = "completed"
        elif (call.end_reason in RETRYABLE_REASONS or call.status == "failed") and cc.attempts < max_attempts:
            cc.status = "pending"
            cc.next_attempt_at = datetime.now(timezone.utc) + timedelta(minutes=retry_minutes)
        else:
            cc.status = "no_answer" if call.end_reason in ("no_answer", "busy") else "failed"
        db.flush()

    _complete_campaign_if_done(db, campaign)


def _complete_campaign_if_done(db: Session, campaign: Campaign) -> None:
    if campaign.status != "active":
        return
    open_rows = db.execute(
        select(func.count()).select_from(CampaignContact).where(
            CampaignContact.campaign_id == campaign.id,
            CampaignContact.status.in_(("pending", "calling")),
        )
    ).scalar_one()
    if open_rows == 0:
        campaign.status = "completed"
        enqueue_event(
            db, campaign.client_id, "campaign.completed",
            {
                "campaign_id": str(campaign.id),
                "name": campaign.name,
                "total_calls": campaign.total_calls,
                "successful_calls": campaign.successful_calls,
            },
        )


def _call_summary(call: Call) -> dict:
    return {
        "call_id": str(call.id),
        "agent_id": str(call.agent_id),
        "campaign_id": str(call.campaign_id) if call.campaign_id else None,
        "direction": call.direction,
        "channel": call.channel,
        "status": call.status,
        "end_reason": call.end_reason,
        "caller_number": call.caller_number,
        "started_at": call.started_at.isoformat() if call.started_at else None,
        "ended_at": call.ended_at.isoformat() if call.ended_at else None,
        "duration_seconds": call.duration_seconds,
    }


def build_call_payload(db: Session, call: Call) -> dict:
    """Existing organization-webhook payload; retained for compatibility."""
    messages = db.execute(
        select(CallMessage).where(CallMessage.call_id == call.id).order_by(CallMessage.created_at)
    ).scalars().all()
    payload = _call_summary(call)
    payload.update({
        "recording_url": call.recording_url,
        "summary": call.summary,
        "sentiment": call.sentiment,
        "converted": call.converted,
        "post_call_extraction": call.post_call_extraction_result,
        "transcript": [
            {"role": message.role, "content": message.content, "interrupted": message.interrupted}
            for message in messages
        ],
    })
    return payload


def build_agent_call_payload(db: Session, call: Call) -> dict:
    """Build the documented Agent after-call webhook payload from persisted data.

    Fields not represented in the current database are emitted as null/omitted;
    values are never guessed from unrelated fields.
    """
    messages = db.execute(
        select(CallMessage).where(CallMessage.call_id == call.id).order_by(CallMessage.created_at)
    ).scalars().all()
    agent = db.get(Agent, call.agent_id)
    campaign_contact = db.execute(
        select(CampaignContact, Contact)
        .join(Contact, Contact.id == CampaignContact.contact_id)
        .where(CampaignContact.last_call_id == call.id)
    ).first() if call.campaign_id else None
    contact_link = campaign_contact[0] if campaign_contact else None
    contact = campaign_contact[1] if campaign_contact else None
    extraction = call.post_call_extraction_result or {}
    if not isinstance(extraction, dict):
        extraction = {}

    # Keep the documented analysis object stable while deriving only values
    # that the current post-call pipeline actually stores.
    analysis = {
        "sentiment": call.sentiment,
        "disposition": extraction.get("disposition"),
        "goals_met": extraction.get("goals_met"),
        "next_steps": extraction.get("next_steps"),
    }
    transcripts = [
        {
            "id": str(message.id),
            "timestamp_ms": max(0, int((_aware(message.created_at) - _aware(call.started_at)).total_seconds() * 1000))
            if message.created_at and call.started_at else None,
            "role": message.role,
            "message": {"content": message.content, "format": "text"},
            "created_at": message.created_at.isoformat() if message.created_at else None,
        }
        for message in messages
    ]
    data = {
        "campaign_id": str(call.campaign_id) if call.campaign_id else None,
        "contact_id": str(contact.id) if contact else None,
        "phone": contact.phone if contact else call.caller_number,
        "status": call.status,
        "duration_sec": call.duration_seconds,
        "call_session_id": str(call.id),
        "attempt": contact_link.attempts if contact_link else None,
        "summary": call.summary,
        "recording_url": call.recording_url,
        "caller_number": call.caller_number,
        "callee_number": None,
        "caller_name": call.caller_name or (contact.name if contact else None),
        "caller_email": contact.email if contact else None,
        "agent_name": agent.name if agent else None,
        "channel": "voice" if call.channel == "phone" else call.channel,
        "disconnect_reason": call.end_reason,
        "cost_total": None,
        "call_latency_ms": None,
        "started_at": call.started_at.isoformat() if call.started_at else None,
        "ended_at": call.ended_at.isoformat() if call.ended_at else None,
        "created_at": call.created_at.isoformat() if call.created_at else None,
        "post_call_analysis": analysis,
        "transcripts": transcripts,
        # Preserve existing backend-specific data for existing consumers.
        "call_id": str(call.id),
        "duration_seconds": call.duration_seconds,
        "end_reason": call.end_reason,
        "sentiment": call.sentiment,
        "converted": call.converted,
        "post_call_extraction": extraction,
        "transcript": [
            {"role": message.role, "content": message.content, "interrupted": message.interrupted}
            for message in messages
        ],
    }
    return {"org_id": str(call.client_id), "data": data}


def emit_call_completed(db: Session, call_id: uuid.UUID) -> int:
    """Queue `call.completed` (after analysis) for every subscribed endpoint."""
    call = db.get(Call, call_id)
    if call is None:
        return 0
    n = enqueue_event(db, call.client_id, "call.completed", build_call_payload(db, call))
    db.commit()
    return n
