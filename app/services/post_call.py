"""After a call ends: AI analysis, then call-completed webhooks."""
import logging
import uuid

from app.db.session import SessionLocal
from app.services.call_analysis import analyze_call
from app.services.call_lifecycle import emit_call_completed
from app.services.agent_webhook_service import enqueue_agent_webhooks

logger = logging.getLogger(__name__)


async def run_post_call_pipeline(call_id: uuid.UUID) -> None:
    try:
        await analyze_call(call_id)
    except Exception:
        logger.exception("After-call analysis failed for call %s", call_id)

    # Persist opt-in cross-call memory only after the analysis summary exists.
    try:
        with SessionLocal() as db:
            from app.services.caller_memory_service import update_memory_after_call
            update_memory_after_call(db, call_id)
    except Exception:
        logger.exception("Could not update caller memory for call %s", call_id)

    # Always notify, even if analysis failed: transcript and duration still matter.
    # Keep organization and Agent Builder queues independent so a failure in
    # one event family cannot suppress delivery to the other.
    try:
        with SessionLocal() as db:
            emit_call_completed(db, call_id)
    except Exception:
        logger.exception(
            "Could not queue organization call.completed webhook for call %s", call_id
        )

    try:
        with SessionLocal() as db:
            enqueue_agent_webhooks(db, call_id, "call.completed")
    except Exception:
        logger.exception("Could not queue Agent call.completed webhook for call %s", call_id)
