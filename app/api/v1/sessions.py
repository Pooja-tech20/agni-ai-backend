
"""Authenticated LiveKit session API backed by Agent and Call records."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from app.api.dependencies import get_current_user
from app.db.session import SessionLocal, get_db
from app.models.agent import Agent
from app.models.call import Call
from app.models.function import AgentFunction
from app.models.roles import UserRole
from app.models.user import User
from app.services.agent_session_manager import (
    AgentSession,
    AgentSessionManager,
    SUPPORTED_AGENT_LANGUAGES,
)
from app.services.call_analysis import analyze_call  # noqa: F401  (kept for /calls/{id}/analyze users)
from app.services.call_lifecycle import finalize_call
from app.services.call_heartbeat import record_worker_heartbeat
from app.services.post_call import run_post_call_pipeline
from app.services.billing import ensure_can_call, ensure_concurrency_room

logger = logging.getLogger(__name__)

NOT_FOUND = "Agent session not found"


def _safe_call_setting_int(
    value: object,
    *,
    default: int,
    minimum: int,
    maximum: int,
    setting_name: str,
) -> int:
    """Normalize persisted UI values without blocking an otherwise valid web call.

    Older frontend builds may persist an empty string or null for an untouched
    slider. In that case use the documented default. Invalid/out-of-range
    values are logged and also fall back to the safe default.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return default

    # bool is an int subclass; do not accept True/False as numeric settings.
    if isinstance(value, bool):
        logger.warning("Invalid %s value in saved call settings; using default", setting_name)
        return default

    try:
        if isinstance(value, float):
            if not value.is_integer():
                raise ValueError("non-integral value")
            parsed = int(value)
        else:
            parsed = int(str(value).strip())
    except (TypeError, ValueError, OverflowError):
        logger.warning("Invalid %s value in saved call settings; using default", setting_name)
        return default

    if not minimum <= parsed <= maximum:
        logger.warning("Out-of-range %s value in saved call settings; using default", setting_name)
        return default
    return parsed


# Supports both the documented {{variable_name}} syntax and the Agent
# Builder's {variable_name} syntax. The single-brace alternative deliberately
# excludes adjacent braces so a double-brace placeholder is matched once.
_PLACEHOLDER = re.compile(
    r"(?<!\{)\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}(?!\})"
    r"|\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}"
)


def render_template(
    text: str | None,
    variables: dict[str, str],
) -> str | None:
    """Render {name} and {{name}} placeholders before LLM/TTS.

    Unknown placeholders are removed and logged rather than spoken aloud.
    Non-placeholder braces (for example JSON objects) remain unchanged.
    """
    if not text:
        return text

    unresolved: list[str] = []

    def replace(match: re.Match) -> str:
        key = match.group(1) or match.group(2)
        value = variables.get(key.lower())

        if value is None:
            unresolved.append(key)
            return ""

        return value

    rendered = _PLACEHOLDER.sub(replace, text)

    if unresolved:
        logger.warning(
            "Unresolved template placeholders removed: %s",
            ", ".join(sorted(set(unresolved))),
        )

    return rendered


class CreateSessionRequest(BaseModel):
    agent_id: uuid.UUID
    caller_name: str | None = Field(default=None, max_length=255)
    caller_number: str | None = Field(default=None, max_length=50)
    language: str | None = None
    # Per-call values override Agent Builder custom values, but never built-ins.
    variables: dict[str, str] = Field(default_factory=dict, max_length=100)

    @field_validator("variables")
    @classmethod
    def validate_variables(cls, values: dict[str, str]) -> dict[str, str]:
        normalized: dict[str, str] = {}
        for raw_key, value in values.items():
            key = raw_key.strip().lower() if isinstance(raw_key, str) else ""
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", key):
                raise ValueError(
                    "variable names must start with a letter or underscore "
                    "and contain only letters, numbers, and underscores"
                )
            if len(value) > 4000:
                raise ValueError(f"variable '{key}' exceeds 4000 characters")
            normalized[key] = value
        return normalized

    @field_validator("language")
    @classmethod
    def validate_language(cls, value: str | None) -> str | None:
        if value is None:
            return None

        normalized = value.strip().lower()

        if normalized not in SUPPORTED_AGENT_LANGUAGES:
            supported = ", ".join(sorted(SUPPORTED_AGENT_LANGUAGES))
            raise ValueError(f"language must be one of: {supported}")

        return normalized


class LiveKitConnectionResponse(BaseModel):
    url: str
    room_name: str
    token: str


class TrackContractResponse(BaseModel):
    microphone: str
    agent_audio: str


class CreateSessionResponse(BaseModel):
    session_id: str
    call_id: uuid.UUID
    agent_id: uuid.UUID
    status: str
    language: str
    voice_id: str | None
    livekit: LiveKitConnectionResponse
    tracks: TrackContractResponse
    created_at: datetime


class TranscriptMessageResponse(BaseModel):
    role: str
    content: str
    created_at: datetime
    interrupted: bool = False


class RealtimeStateResponse(BaseModel):
    state: str
    last_event: str | None = None
    updated_at: datetime | None = None


class SessionResponse(BaseModel):
    session_id: str
    call_id: uuid.UUID
    agent_id: uuid.UUID
    status: str
    call_status: str
    language: str
    voice_id: str | None
    room_name: str
    frontend_identity: str
    agent_identity: str
    created_at: datetime
    ended_at: datetime | None
    ready: bool = False
    transcript: list[TranscriptMessageResponse] = Field(default_factory=list)
    realtime: RealtimeStateResponse | None = None


class EndSessionResponse(BaseModel):
    session_id: str
    call_id: uuid.UUID
    status: str


def _is_super(user: User) -> bool:
    return user.role == UserRole.SUPERADMIN.value


def _user_display_name(user: User) -> str | None:
    name = (
        f"{getattr(user, 'first_name', '') or ''} "
        f"{getattr(user, 'last_name', '') or ''}"
    ).strip()

    return name or None



def _agent_display_name(agent: Agent) -> str:
    """Name spoken for {{agent_name}}.  Change `name` if your column differs."""
    name = str(getattr(agent, "name", "") or "").strip()

    return name or "your AI assistant"


def _template_variables(
    *,
    agent: Agent,
    org: object,
    caller_name: str | None,
    caller_number: str | None,
    language: str,
) -> dict[str, str]:
    """Values available as {{placeholders}} in the prompt and welcome text."""
    company = str(getattr(org, "name", "") or "").strip()
    agent_name = _agent_display_name(agent)

    # Built-ins are authoritative and are merged last so a caller cannot
    # spoof agent/company/caller metadata through custom variables.
    custom = getattr(agent, "prompt_variables", None) or {}
    variables: dict[str, str] = {}
    if isinstance(custom, dict):
        for raw_key, raw_value in custom.items():
            if not isinstance(raw_key, str) or not isinstance(raw_value, str):
                continue
            key = raw_key.strip().lower()
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", key):
                variables[key] = raw_value

    return {
        **variables,
        "agent_name": agent_name,
        "agent": agent_name,
        # "there" keeps greetings natural: "Hi {{caller_name}}" -> "Hi there"
        "caller_name": (caller_name or "").strip() or "there",
        "caller_number": (caller_number or "").strip(),
        "language": language,
        "company_name": company,
        "organization_name": company,
    }

def _agent_language(agent: Agent) -> str:
    """Resolve the primary language selected in Agent Builder."""
    builder = (agent.agent_metadata or {}).get("builder", {})

    primary_language = builder.get("accent_language")

    if isinstance(primary_language, str):
        normalized = primary_language.strip().lower()

        aliases = {
            "en": "english",
            "hi": "hindi",
            "mr": "marathi",
        }

        normalized = aliases.get(normalized, normalized)

        if normalized in SUPPORTED_AGENT_LANGUAGES:
            return normalized

    accent_languages = builder.get("accent_languages", [])

    if isinstance(accent_languages, str):
        accent_languages = [accent_languages]

    for label in accent_languages:
        if not isinstance(label, str):
            continue

        normalized = label.strip().lower()

        for language in ("hinglish", "hindi", "marathi", "english", "auto"):
            if language in normalized:
                return language

    return "english"


def _finish_call(
    call_id: uuid.UUID,
    call_status: str,
    end_reason: str | None = None,
) -> None:
    """Close the call once: duration, credit billing, campaign progress."""
    with SessionLocal() as db:
        finalize_call(db, call_id, call_status, end_reason)


def create_sessions_router(session_manager: AgentSessionManager) -> APIRouter:
    router = APIRouter(prefix="/sessions", tags=["sessions"])

    calls: dict[str, uuid.UUID] = {}
    ended_by_api: set[str] = set()
    timed_out: set[str] = set()
    watcher_tasks: dict[str, asyncio.Task] = {}

    async def watch(
        session: AgentSession,
        call_id: uuid.UUID,
        max_seconds: int | None,
    ) -> None:
        """Wait for worker termination, persist the call, then run analysis."""
        session_id = session.session_id

        try:
            try:
                await asyncio.wait_for(
                    session.process.wait(),
                    timeout=max_seconds,
                )

            except asyncio.TimeoutError:
                timed_out.add(session_id)
                ended_by_api.add(session_id)

                await session_manager.end_session(session_id)

            clean = (
                session.process.returncode == 0
                or session_id in ended_by_api
            )

            worker_end_reason = None
            runtime_file = getattr(session, "runtime_file", None)
            if runtime_file:
                try:
                    with open(runtime_file, "r", encoding="utf-8") as handle:
                        runtime_data = json.load(handle)
                    worker_end_reason = (
                        (runtime_data.get("realtime") or {}).get("last_event")
                    )
                except (OSError, ValueError, TypeError):
                    worker_end_reason = None

            if session_id in timed_out:
                end_reason = "max_duration"
            elif worker_end_reason == "silence_timeout":
                end_reason = "silence_timeout"
            elif session_id in ended_by_api:
                end_reason = "user_hangup"
            else:
                end_reason = "user_hangup" if clean else "error"

            _finish_call(
                call_id,
                "completed" if clean else "failed",
                end_reason,
            )

            # call_analysis owns summary, sentiment and post-call extraction.
            # It reads the persisted CallMessage transcript.
            # Analysis, then the signed `call.completed` webhook.
            await run_post_call_pipeline(call_id)

        except Exception:
            logger.exception(
                "Failed while finalizing session %s",
                session_id,
            )

            try:
                _finish_call(call_id, "failed", "error")

            except Exception:
                logger.exception(
                    "Could not persist failed call %s",
                    call_id,
                )

        finally:
            ended_by_api.discard(session_id)
            timed_out.discard(session_id)

    def owned_call(
        db: Session,
        session_id: str,
        user: User,
    ) -> Call:
        call_id = calls.get(session_id)
        call = db.get(Call, call_id) if call_id else None

        if call is None or (
            not _is_super(user)
            and call.client_id != user.client_id
        ):
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                NOT_FOUND,
            )

        return call

    @router.post(
        "",
        response_model=CreateSessionResponse,
        status_code=status.HTTP_201_CREATED,
    )
    async def create_session(
        request: CreateSessionRequest,
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user),
    ):
        agent = db.get(Agent, request.agent_id)

        if agent is None or (
            not _is_super(current_user)
            and agent.client_id != current_user.client_id
        ):
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                "Agent not found",
            )

        if agent.status != "active":
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "Agent is inactive",
            )

        org = ensure_can_call(db, agent.client_id)
        ensure_concurrency_room(db, org)

        caller_name = (
            (request.caller_name or "").strip()
            or _user_display_name(current_user)
        )
        caller_number = (request.caller_number or "").strip() or None
        language = request.language or _agent_language(agent)

        # Fill {{agent_name}} etc. BEFORE the worker sees the text, so the
        # LLM never repeats a raw placeholder and TTS never reads braces.
        template_variables = _template_variables(
            agent=agent,
            org=org,
            caller_name=caller_name,
            caller_number=caller_number,
            language=language,
        )
        # Request-supplied dynamic values override saved custom variables.
        # Built-in values remain protected and cannot be spoofed.
        request_variables = request.variables or {}
        for key, value in request_variables.items():
            if key not in {
                "agent_name", "agent", "caller_name", "caller_number",
                "language", "company_name", "organization_name",
            }:
                template_variables[key] = value

        system_prompt = render_template(
            agent.system_prompt,
            template_variables,
        )
        welcome_message = render_template(
            agent.welcome_message,
            template_variables,
        )

        # Cross-call memory is opt-in at the Agent level and keyed by the
        # caller's normalized number within this tenant + agent only.
        if agent.memory_enabled and caller_number:
            from app.services.caller_memory_service import get_caller_memory
            caller_memory = get_caller_memory(
                db,
                client_id=agent.client_id,
                agent_id=agent.id,
                caller_number=caller_number,
            )
            if caller_memory:
                system_prompt = (
                    (system_prompt or "").rstrip()
                    + "\\n\\n[MEMORY FROM PREVIOUS CALLS — use only when relevant; "
                    "do not claim the caller said this in the current call]\\n"
                    + caller_memory
                )


        call = Call(
            client_id=agent.client_id,
            agent_id=agent.id,
            status="in_progress",
            direction="inbound",
            channel="web",
            caller_name=caller_name,
            caller_number=caller_number,
            model_name=agent.llm_model,
            started_at=datetime.now(timezone.utc),
        )

        db.add(call)
        db.commit()
        db.refresh(call)

        speech_settings = agent.speech_settings or {}
        if not isinstance(speech_settings, dict):
            speech_settings = {}

        raw_speech_speed = speech_settings.get("speed")
        if raw_speech_speed is None:
            raw_speech_speed = speech_settings.get("speech_speed", 1.0)
        try:
            speech_speed = float(raw_speech_speed)
        except (TypeError, ValueError):
            logger.warning(
                "Invalid speech speed for agent %s; using 1.0",
                agent.id,
            )
            speech_speed = 1.0

        if not 0.5 <= speech_speed <= 2.0:
            logger.warning(
                "Speech speed %.3f for agent %s is outside 0.5-2.0; using 1.0",
                speech_speed,
                agent.id,
            )
            speech_speed = 1.0

        raw_interruption_sensitivity = speech_settings.get(
            "interruption_sensitivity",
            0.5,
        )
        try:
            interruption_sensitivity = float(
                raw_interruption_sensitivity
            )
        except (TypeError, ValueError):
            logger.warning(
                "Invalid interruption sensitivity for agent %s; using 0.5",
                agent.id,
            )
            interruption_sensitivity = 0.5

        if not 0.0 <= interruption_sensitivity <= 1.0:
            logger.warning(
                "Interruption sensitivity %.3f for agent %s is outside 0.0-1.0; using 0.5",
                interruption_sensitivity,
                agent.id,
            )
            interruption_sensitivity = 0.5

        raw_background_sound = speech_settings.get("background_sound", "none")
        background_sound = str(raw_background_sound or "none").strip().lower() or "none"
        if background_sound not in {"none", "office", "restaurant", "cafe", "street"}:
            logger.warning(
                "Unsupported background sound %r for agent %s; disabling",
                background_sound,
                agent.id,
            )
            background_sound = "none"

        logger.info(
            "Resolved agent background sound: agent_id=%s call_id=%s preset=%s",
            agent.id,
            call.id,
            background_sound,
        )

        reminder_settings = speech_settings.get("reminder_message") or {}
        if not isinstance(reminder_settings, dict):
            reminder_settings = {}
        reminder_enabled = bool(reminder_settings.get("enabled", False))
        reminder_text = str(reminder_settings.get("message") or "").strip()
        if reminder_enabled and not reminder_text:
            reminder_text = "Are you still there? I'm here if you need any help."
        try:
            reminder_max = max(0, min(20, int(reminder_settings.get("max_reminders", 0))))
            reminder_interval = max(1, min(3600, int(reminder_settings.get("interval_seconds", 30))))
        except (TypeError, ValueError):
            reminder_max, reminder_interval = 0, 30

        # Agent.functions stores references only; resolve the tenant-owned
        # function records here and pass immutable configs to the worker.
        function_refs = agent.functions or []
        function_ids: list[uuid.UUID] = []
        for ref in function_refs:
            if not isinstance(ref, dict) or not ref.get("id") or ref.get("enabled", True) is False:
                continue
            try:
                function_ids.append(uuid.UUID(str(ref["id"])))
            except (TypeError, ValueError):
                logger.warning("Ignoring invalid function reference on agent %s", agent.id)

        function_rows = (
            db.query(AgentFunction)
            .filter(
                AgentFunction.id.in_(function_ids),
                AgentFunction.client_id == agent.client_id,
                AgentFunction.enabled.is_(True),
            )
            .all()
            if function_ids else []
        )
        runtime_functions = [
            {
                "id": str(row.id),
                "name": row.name,
                "description": row.description,
                "type": row.type,
                "config": row.config or {},
                "enabled": row.enabled,
            }
            for row in function_rows
        ]

        call_settings = agent.call_settings or {}
        if not isinstance(call_settings, dict):
            call_settings = {}

        silence_config = call_settings.get("end_call_on_silence") or {}
        duration_config = call_settings.get("max_duration") or {}
        if not isinstance(silence_config, dict):
            silence_config = {}
        if not isinstance(duration_config, dict):
            duration_config = {}

        silence_enabled = silence_config.get("enabled") is True
        # Call Settings are optional UI preferences. An empty slider value from
        # an older/incomplete frontend save must never prevent a web call from
        # starting. Use schema defaults for missing, blank, malformed or
        # out-of-range values while preserving valid configured values.
        silence_timeout = _safe_call_setting_int(
            silence_config.get("timeout_seconds"),
            default=10,
            minimum=1,
            maximum=600,
            setting_name="end_call_on_silence.timeout_seconds",
        )
        max_duration_minutes = _safe_call_setting_int(
            duration_config.get("duration_minutes"),
            default=30,
            minimum=1,
            maximum=240,
            setting_name="max_duration.duration_minutes",
        )

        try:
            session, frontend_token = await session_manager.create_session(
                language=language,
                system_prompt=system_prompt,
                welcome_message=welcome_message,
                voice_id=agent.voice,
                call_id=str(call.id),
                speech_speed=speech_speed,
                interruption_sensitivity=interruption_sensitivity,
                background_sound=background_sound,
                reminder_enabled=reminder_enabled,
                reminder_message=reminder_text,
                reminder_max_reminders=reminder_max,
                reminder_interval_seconds=reminder_interval,
                end_call_on_silence_enabled=silence_enabled,
                silence_timeout_seconds=silence_timeout,
                functions=runtime_functions,
            )

        except (ValueError, RuntimeError) as exc:
            _finish_call(call.id, "failed", "error")

            code = (
                status.HTTP_422_UNPROCESSABLE_CONTENT
                if isinstance(exc, ValueError)
                else status.HTTP_500_INTERNAL_SERVER_ERROR
            )

            raise HTTPException(code, str(exc)) from exc

        except Exception as exc:
            _finish_call(call.id, "failed", "error")

            logger.exception(
                "Could not create session for call %s",
                call.id,
            )

            raise HTTPException(
                status.HTTP_500_INTERNAL_SERVER_ERROR,
                "Could not start the voice session",
            ) from exc

        # Register the worker PID from the API process immediately after
        # process creation. This is the authoritative first heartbeat: it
        # covers cold and warm workers, including cases where the worker
        # fails before its own asyncio heartbeat task gets scheduled.
        try:
            heartbeat_saved = await asyncio.to_thread(
                record_worker_heartbeat,
                str(call.id),
                session.process.pid,
            )
            if not heartbeat_saved:
                logger.warning(
                    "Initial worker heartbeat was not recorded for call %s "
                    "(worker PID %s); the call may already have ended",
                    call.id,
                    session.process.pid,
                )
        except Exception:
            # Do not fail an otherwise-created voice session because liveness
            # metadata could not be written. The worker retries its heartbeat.
            logger.exception(
                "Could not register worker PID for call %s",
                call.id,
            )

        calls[session.session_id] = call.id

        max_seconds = (
            max_duration_minutes * 60
            if duration_config.get("enabled") is True
            else None
        )

        watcher = asyncio.create_task(
            watch(session, call.id, max_seconds or None)
        )

        watcher_tasks[session.session_id] = watcher

        def remove_watcher(
            done_task: asyncio.Task,
            sid: str = session.session_id,
        ) -> None:
            if watcher_tasks.get(sid) is done_task:
                watcher_tasks.pop(sid, None)

        watcher.add_done_callback(remove_watcher)

        return CreateSessionResponse(
            session_id=session.session_id,
            call_id=call.id,
            agent_id=agent.id,
            status=session.status,
            language=session.language,
            voice_id=session.voice_id,
            livekit=LiveKitConnectionResponse(
                url=session_manager.livekit_url,
                room_name=session.room_name,
                token=frontend_token,
            ),
            tracks=TrackContractResponse(
                microphone="microphone",
                agent_audio="voice-output",
            ),
            created_at=session.created_at,
        )

    @router.get("/{session_id}", response_model=SessionResponse)
    async def get_session(
        session_id: str,
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user),
    ):
        call = owned_call(db, session_id, current_user)

        session = session_manager.get_session(session_id)

        if session is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                NOT_FOUND,
            )

        runtime = session.runtime_snapshot()

        return SessionResponse(
            session_id=session.session_id,
            call_id=call.id,
            agent_id=call.agent_id,
            status=session.status,
            call_status=call.status,
            language=session.language,
            voice_id=session.voice_id,
            room_name=session.room_name,
            frontend_identity=session.frontend_identity,
            agent_identity=session.agent_identity,
            created_at=session.created_at,
            ended_at=session.ended_at,
            ready=session.is_ready,
            transcript=[
                TranscriptMessageResponse(
                    role=message["role"],
                    content=message["content"],
                    created_at=message["created_at"],
                    interrupted=message.get("interrupted", False),
                )
                for message in runtime["transcript"]
                if isinstance(message, dict)
                and message.get("role")
                and message.get("content")
                and message.get("created_at")
            ],
            realtime=RealtimeStateResponse(**runtime["realtime"]),
        )

    @router.delete("/{session_id}", response_model=EndSessionResponse)
    async def end_session(
        session_id: str,
        db: Session = Depends(get_db),
        current_user: User = Depends(get_current_user),
    ):
        call = owned_call(db, session_id, current_user)

        session = session_manager.get_session(session_id)

        if session is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                NOT_FOUND,
            )

        ended_by_api.add(session_id)

        await session_manager.end_session(session_id)

        watcher = watcher_tasks.get(session_id)

        if watcher is not None:
            await watcher

        ended_by_api.discard(session_id)
        timed_out.discard(session_id)

        return EndSessionResponse(
            session_id=session.session_id,
            call_id=call.id,
            status=session.status,
        )

    return router

