"""
Manage Agni voice-worker sessions.

Each session runs one worker process.  Where possible the worker is a
pre-warmed launcher (``warm_worker_launcher``) that has already paid the
interpreter start and heavy imports; otherwise we fall back to a cold
``python -m livekit_poc.audio_subscriber`` start.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from livekit import api

from app.voice.voice_registry import get_voice_profile


load_dotenv(".env.local", override=True)


PROJECT_ROOT = Path(__file__).resolve().parents[2]

WARM_LAUNCHER_MODULE = "warm_worker_launcher"
DEFAULT_WORKER_MODULE = "livekit_poc.audio_subscriber"

# How long to wait for a freshly spawned launcher to signal readiness.
WARM_READY_TIMEOUT_S = 30.0


SUPPORTED_AUTO_RESPONSE_LANGUAGES = {
    "english",
    "hindi",
    "hinglish",
    "marathi",
}


SUPPORTED_AGENT_LANGUAGES = {
    "auto",
    *SUPPORTED_AUTO_RESPONSE_LANGUAGES,
}


class _AgentProcess:
    """Async-friendly wrapper around Popen for Windows compatibility."""

    def __init__(self, process: subprocess.Popen[Any]) -> None:
        self._process = process

    @property
    def pid(self) -> int:
        """Operating-system PID of the session worker process."""
        return int(self._process.pid)

    @property
    def returncode(self) -> int | None:
        return self._process.poll()

    def terminate(self) -> None:
        self._process.terminate()

    def kill(self) -> None:
        self._process.kill()

    async def wait(self) -> int:
        return await asyncio.to_thread(self._process.wait)


class _WarmSlot:
    """One pre-started launcher waiting for a session handoff.

    A slot owns a ``warm_worker_launcher`` process whose stdin is still
    open.  ``handoff()`` writes the single JSON line the launcher expects
    and closes stdin; after that the launcher process *is* the worker.
    """

    def __init__(
        self,
        process: subprocess.Popen[Any],
        ready_file: Path,
    ) -> None:
        self.process = process
        self.ready_file = ready_file
        self.assigned = False

    @property
    def is_ready(self) -> bool:
        return self.ready_file.exists()

    @property
    def is_alive(self) -> bool:
        return self.process.poll() is None

    def handoff(self, session_env: dict[str, str]) -> None:
        payload = (
            json.dumps({"env": session_env}).encode("ascii") + b"\n"
        )

        stdin = self.process.stdin

        if stdin is None:
            raise RuntimeError("warm launcher has no stdin pipe")

        stdin.write(payload)
        stdin.flush()
        stdin.close()
        self.assigned = True

    def stop(self) -> None:
        if self.is_alive:
            try:
                self.process.terminate()
            except ProcessLookupError:
                pass

        self.ready_file.unlink(missing_ok=True)


@dataclass
class AgentSession:
    """Runtime state and worker handles for one voice session."""

    session_id: str
    language: str
    voice_id: str | None
    room_name: str
    frontend_identity: str
    agent_identity: str
    process: _AgentProcess
    created_at: datetime
    ready_file: Path
    runtime_file: Path

    status: str = "active"
    ended_at: datetime | None = None
    started_warm: bool = False

    # Prevent simultaneous end requests from stopping the worker twice.
    end_lock: asyncio.Lock = field(
        default_factory=asyncio.Lock,
        repr=False,
    )

    @property
    def is_ready(self) -> bool:
        """Whether the voice worker has created its readiness marker."""
        return self.ready_file.exists()

    def refresh_status(self) -> str:
        """Refresh status from the worker process."""

        if self.status == "ended":
            return self.status

        return_code = self.process.returncode

        if return_code is None:
            self.status = "active"

        elif return_code == 0:
            self.status = "ended"

            if self.ended_at is None:
                self.ended_at = datetime.now(timezone.utc)

        else:
            self.status = "failed"

            if self.ended_at is None:
                self.ended_at = datetime.now(timezone.utc)

        return self.status

    def runtime_snapshot(self) -> dict[str, Any]:
        """Read transcript and realtime state written by the worker."""

        fallback_state = (
            "ended"
            if self.status in {"ended", "failed"}
            else "starting"
        )

        fallback = {
            "transcript": [],
            "realtime": {
                "state": fallback_state,
                "last_event": None,
                "updated_at": None,
            },
        }

        try:
            with self.runtime_file.open(
                "r",
                encoding="utf-8",
            ) as handle:
                data = json.load(handle)

        except (OSError, json.JSONDecodeError):
            return fallback

        if not isinstance(data, dict):
            return fallback

        transcript = data.get("transcript", [])
        realtime = data.get("realtime", {})

        if not isinstance(transcript, list):
            transcript = []

        if not isinstance(realtime, dict):
            realtime = {}

        return {
            "transcript": transcript,
            "realtime": {
                "state": realtime.get(
                    "state",
                    fallback_state,
                ),
                "last_event": realtime.get("last_event"),
                "updated_at": realtime.get("updated_at"),
            },
        }


class AgentSessionManager:
    """In-memory manager for independent Agni voice-worker sessions."""

    def __init__(self) -> None:
        self.sessions: dict[str, AgentSession] = {}

        # Pre-started launchers.  One is consumed per session; a fresh one
        # is spawned on demand.  Kept in the manager (not module scope) so
        # test instances stay isolated.
        self._standby_slots: list[_WarmSlot] = []

    # ----------------------------------------------------------
    # LiveKit configuration
    # ----------------------------------------------------------

    @property
    def livekit_url(self) -> str:
        value = os.getenv("LIVEKIT_URL")

        if not value:
            raise RuntimeError(
                "LIVEKIT_URL is missing from .env.local"
            )

        return value

    def _livekit_credentials(self) -> tuple[str, str]:
        api_key = os.getenv("LIVEKIT_API_KEY")
        api_secret = os.getenv("LIVEKIT_API_SECRET")

        if not api_key or not api_secret:
            raise RuntimeError(
                "LIVEKIT_API_KEY or LIVEKIT_API_SECRET "
                "is missing from .env.local"
            )

        return api_key, api_secret

    # ----------------------------------------------------------
    # Frontend LiveKit token
    # ----------------------------------------------------------

    def create_frontend_token(
        self,
        *,
        room_name: str,
        participant_identity: str,
    ) -> str:
        """Create the frontend's scoped LiveKit room token."""

        api_key, api_secret = self._livekit_credentials()

        return (
            api.AccessToken(api_key, api_secret)
            .with_identity(participant_identity)
            .with_name("Agni AI Web User")
            .with_grants(
                api.VideoGrants(
                    room_join=True,
                    room=room_name,
                    can_publish=True,
                    can_subscribe=True,
                )
            )
            .to_jwt()
        )

    # ----------------------------------------------------------
    # Warm standby helpers
    # ----------------------------------------------------------

    def _warm_ready_dir(self) -> Path:
        directory = (
            Path(tempfile.gettempdir())
            / "agni-ai"
            / "warm-slots"
        )
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    async def _spawn_warm_slot(self) -> _WarmSlot | None:
        """Start one launcher and wait until it reports ready.

        Returns ``None`` if the launcher cannot be started or never
        becomes ready within ``WARM_READY_TIMEOUT_S``.  Callers should
        fall back to a cold start in that case.
        """

        ready_file = (
            self._warm_ready_dir() / f"{uuid.uuid4().hex}.ready"
        )
        ready_file.unlink(missing_ok=True)

        env = os.environ.copy()
        env.update(
            {
                "AGNI_WARM_TARGET": DEFAULT_WORKER_MODULE,
                "AGNI_WARM_READY_FILE": str(ready_file),
                "PYTHONUNBUFFERED": "1",
            }
        )

        try:
            popen = await asyncio.to_thread(
                subprocess.Popen,
                [sys.executable, "-m", WARM_LAUNCHER_MODULE],
                cwd=str(PROJECT_ROOT),
                env=env,
                stdin=subprocess.PIPE,
            )

        except OSError:
            ready_file.unlink(missing_ok=True)
            return None

        slot = _WarmSlot(popen, ready_file)
        deadline = time.monotonic() + WARM_READY_TIMEOUT_S

        while time.monotonic() < deadline:
            if slot.is_ready:
                return slot

            if not slot.is_alive:
                slot.stop()
                return None

            await asyncio.sleep(0.05)

        slot.stop()
        return None

    def _take_ready_slot(self) -> _WarmSlot | None:
        """Pop a ready, unassigned slot from the standby list, if any."""

        remaining: list[_WarmSlot] = []

        chosen: _WarmSlot | None = None

        for slot in self._standby_slots:
            if chosen is None and not slot.assigned and slot.is_alive and slot.is_ready:
                chosen = slot
            elif slot.is_alive and not slot.assigned:
                remaining.append(slot)
            else:
                # Dead or already-consumed slot: clean up and drop it.
                slot.stop()

        self._standby_slots = remaining
        return chosen

    async def _acquire_warm_slot(self) -> _WarmSlot | None:
        """Return a ready slot, spawning one if none is on standby."""

        slot = self._take_ready_slot()

        if slot is not None:
            return slot

        return await self._spawn_warm_slot()

    # ----------------------------------------------------------
    # Create session
    # ----------------------------------------------------------

    async def create_session(
        self,
        language: str,
        system_prompt: str | None = None,
        welcome_message: str | None = None,
        voice_id: str | None = None,
        call_id: str | None = None,
        speech_speed: float = 1.0,
        interruption_sensitivity: float = 0.5,
        background_sound: str = "none",
        reminder_enabled: bool = False,
        reminder_message: str | None = None,
        reminder_max_reminders: int = 0,
        reminder_interval_seconds: int = 30,
        end_call_on_silence_enabled: bool = False,
        silence_timeout_seconds: int = 10,
        functions: list[dict[str, Any]] | None = None,
    ) -> tuple[AgentSession, str]:
        """Validate settings, start one worker and return its token."""

        language = (language or "auto").strip().lower()

        if language not in SUPPORTED_AGENT_LANGUAGES:
            raise ValueError(
                "Unsupported language. "
                "Use auto, english, hindi, hinglish, or marathi."
            )

        # Validate per-session settings before starting either worker path.
        try:
            speech_speed = float(speech_speed)
            interruption_sensitivity = float(interruption_sensitivity)
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid speech runtime settings.") from exc

        if not 0.5 <= speech_speed <= 2.0:
            raise ValueError("speech_speed must be between 0.5 and 2.0.")
        if not 0.0 <= interruption_sensitivity <= 1.0:
            raise ValueError(
                "interruption_sensitivity must be between 0.0 and 1.0."
            )

        background_sound = (
            str(background_sound or "none").strip().lower() or "none"
        )
        if background_sound not in {
            "none", "office", "restaurant", "cafe", "street"
        }:
            raise ValueError("Unsupported background_sound preset.")

        reminder_message = (
            str(reminder_message or "").strip()
            or "Are you still there? I'm here if you need any help."
        )
        try:
            reminder_max_reminders = max(
                0, min(20, int(reminder_max_reminders))
            )
            reminder_interval_seconds = max(
                1, min(3600, int(reminder_interval_seconds))
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid reminder settings.") from exc

        if not isinstance(end_call_on_silence_enabled, bool):
            raise ValueError("end_call_on_silence_enabled must be boolean.")
        try:
            silence_timeout_seconds = int(silence_timeout_seconds)
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid silence timeout.") from exc
        if not 1 <= silence_timeout_seconds <= 600:
            raise ValueError("silence_timeout_seconds must be between 1 and 600.")

        functions = functions or []
        if not isinstance(functions, list):
            raise ValueError("functions must be a list.")

        try:
            functions_json = json.dumps(
                functions, separators=(",", ":"), ensure_ascii=True
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "Function configuration contains non-JSON data."
            ) from exc

        # Resolve the public voice ID to its private provider voice ID.
        selected_voice_id: str | None = None
        provider_voice_id: str | None = None
        selected_voice_gender: str | None = None

        if voice_id is not None:
            voice = get_voice_profile(voice_id)

            if voice is None:
                raise ValueError("Unknown voice_id.")

            if voice.provider != "elevenlabs":
                raise ValueError(
                    "Selected voice provider is not supported "
                    "by the current TTS runtime."
                )

            # Fixed-language sessions must match registry metadata.
            # Auto mode permits language switching during a call.
            # The eventual production voice must be tested for all
            # four languages before multilingual production use.
            if language != "auto" and language not in voice.languages:
                raise ValueError(
                    f"Selected voice does not support language '{language}'."
                )

            provider_voice_id = voice.provider_voice_id

            if provider_voice_id is None:
                raise ValueError(
                    "Selected voice is not configured. "
                    "Set its provider voice ID first."
                )

            selected_voice_id = voice.id
            selected_voice_gender = voice.gender

        # Validate LiveKit settings before starting the worker.
        _ = self.livekit_url

        session_id = uuid.uuid4().hex
        short_id = session_id[:12]

        room_name = f"agni-session-{short_id}"

        frontend_identity = f"agni-web-{short_id}"
        agent_identity = f"agni-agent-{short_id}"

        session_files_dir = (
            Path(tempfile.gettempdir()) / "agni-ai"
        )

        ready_file = (
            session_files_dir
            / "session-readiness"
            / f"{session_id}.ready"
        )

        runtime_file = (
            session_files_dir
            / "session-runtime"
            / f"{session_id}.json"
        )

        ready_file.parent.mkdir(parents=True, exist_ok=True)
        runtime_file.parent.mkdir(parents=True, exist_ok=True)

        frontend_token = self.create_frontend_token(
            room_name=room_name,
            participant_identity=frontend_identity,
        )

        # Each worker receives isolated session configuration.
        # AGNI_* names remain unchanged for worker compatibility.
        session_env = {
            "AGNI_SESSION_ROOM_NAME": room_name,
            "AGNI_SESSION_PARTICIPANT_IDENTITY": agent_identity,
            "AGNI_SESSION_LANGUAGE": language,
            "AGNI_SESSION_SYSTEM_PROMPT": system_prompt or "",
            "AGNI_SESSION_WELCOME_MESSAGE": welcome_message or "",
            "AGNI_SESSION_VOICE_ID": provider_voice_id or "",
            "AGNI_SESSION_VOICE_GENDER": selected_voice_gender or "",
            "AGNI_SESSION_CALL_ID": call_id or "",
            "AGNI_SESSION_ID": session_id,
            "AGNI_SESSION_READY_FILE": str(ready_file),
            "AGNI_SESSION_RUNTIME_FILE": str(runtime_file),
            "AGNI_SESSION_SPEECH_SPEED": str(speech_speed),
            "AGNI_SESSION_INTERRUPTION_SENSITIVITY": str(
                interruption_sensitivity
            ),
            "AGNI_SESSION_BACKGROUND_SOUND": background_sound,
            "AGNI_SESSION_REMINDER_ENABLED": (
                "true" if reminder_enabled else "false"
            ),
            "AGNI_SESSION_REMINDER_MESSAGE": reminder_message,
            "AGNI_SESSION_REMINDER_MAX": str(reminder_max_reminders),
            "AGNI_SESSION_REMINDER_INTERVAL": str(
                reminder_interval_seconds
            ),
            "AGNI_SESSION_FUNCTIONS": functions_json,
            "AGNI_SESSION_END_CALL_ON_SILENCE": (
                "true" if end_call_on_silence_enabled else "false"
            ),
            "AGNI_SESSION_SILENCE_TIMEOUT_SECONDS": str(
                silence_timeout_seconds
            ),
        }

        # Remove stale files before starting a new worker.
        ready_file.unlink(missing_ok=True)
        runtime_file.unlink(missing_ok=True)

        started_warm = False
        popen: subprocess.Popen[Any] | None = None

        # ---- Warm path ------------------------------------------------
        warm = await self._acquire_warm_slot()

        if warm is not None:
            try:
                # stdin.write can block; never do it on the event loop.
                await asyncio.to_thread(warm.handoff, session_env)
                popen = warm.process
                started_warm = True

            except (BrokenPipeError, OSError, RuntimeError):
                warm.stop()
                warm = None

        # ---- Cold fallback -------------------------------------------
        if popen is None:
            process_env = os.environ.copy()
            process_env.update(session_env)
            process_env["PYTHONUNBUFFERED"] = "1"

            try:
                popen = await asyncio.to_thread(
                    subprocess.Popen,
                    [
                        sys.executable,
                        "-m",
                        DEFAULT_WORKER_MODULE,
                    ],
                    cwd=str(PROJECT_ROOT),
                    env=process_env,
                )

            except OSError as exc:
                raise RuntimeError(
                    f"Could not start the voice worker: {exc}"
                ) from exc

        process = _AgentProcess(popen)

        session = AgentSession(
            session_id=session_id,
            language=language,
            voice_id=selected_voice_id,
            room_name=room_name,
            frontend_identity=frontend_identity,
            agent_identity=agent_identity,
            process=process,
            created_at=datetime.now(timezone.utc),
            ready_file=ready_file,
            runtime_file=runtime_file,
            started_warm=started_warm,
        )

        self.sessions[session_id] = session

        return session, frontend_token

    # ----------------------------------------------------------
    # Get session
    # ----------------------------------------------------------

    def get_session(
        self,
        session_id: str,
    ) -> AgentSession | None:
        """Return a known session and refresh its worker status."""

        session = self.sessions.get(session_id)

        if session is None:
            return None

        session.refresh_status()
        return session

    # ----------------------------------------------------------
    # End session
    # ----------------------------------------------------------

    async def end_session(
        self,
        session_id: str,
    ) -> AgentSession | None:
        """Stop a worker and retain its transcript."""

        session = self.sessions.get(session_id)

        if session is None:
            return None

        async with session.end_lock:
            return_code_before_stop = session.process.returncode

            if return_code_before_stop is None:
                try:
                    session.process.terminate()
                except ProcessLookupError:
                    pass

                try:
                    await asyncio.wait_for(
                        session.process.wait(),
                        timeout=5.0,
                    )

                except asyncio.TimeoutError:
                    try:
                        session.process.kill()
                    except ProcessLookupError:
                        pass

                    await session.process.wait()

                # A worker stopped through this API path is an intentional end.
                session.status = "ended"

            else:
                session.refresh_status()

            session.ready_file.unlink(missing_ok=True)

            if session.ended_at is None:
                session.ended_at = datetime.now(timezone.utc)

            return session

    # ----------------------------------------------------------
    # Service shutdown
    # ----------------------------------------------------------

    async def shutdown(self) -> None:
        """Stop all active workers during application shutdown."""

        active_ids = [
            session_id
            for session_id, session in self.sessions.items()
            if session.process.returncode is None
        ]

        for session_id in active_ids:
            await self.end_session(session_id)

        # Drop any pre-started launchers that were never handed a session.
        for slot in self._standby_slots:
            slot.stop()

        self._standby_slots.clear()