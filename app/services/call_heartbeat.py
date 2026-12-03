"""Persistent liveness tracking and safe recovery for web-call workers.

A worker refreshes its heartbeat while its subprocess is alive. Recovery only
finalizes a web call when the heartbeat is stale AND the recorded worker PID is
no longer running on this host. Phone calls are deliberately excluded.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update

from app.db.session import SessionLocal
from app.models.call import Call
from app.services.call_lifecycle import finalize_call

logger = logging.getLogger(__name__)

HEARTBEAT_INTERVAL_SECONDS = 15
HEARTBEAT_STALE_SECONDS = 120
RECOVERY_INTERVAL_SECONDS = 30


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def is_heartbeat_stale(
    heartbeat_at: datetime | None,
    *,
    now: datetime | None = None,
    stale_seconds: int = HEARTBEAT_STALE_SECONDS,
) -> bool:
    if heartbeat_at is None:
        return False
    current = now or utcnow()
    value = heartbeat_at
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value <= current - timedelta(seconds=stale_seconds)


def worker_process_is_alive(pid: int | None) -> bool:
    """Check a local worker PID without requiring an optional dependency."""
    if not pid or pid <= 0:
        return False
    if sys.platform == "win32":
        # os.kill(pid, 0) is not a safe process-existence probe on Windows.
        # Query the process handle instead; STILL_ACTIVE is 259.
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        open_process = kernel32.OpenProcess
        open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        open_process.restype = wintypes.HANDLE
        get_exit_code = kernel32.GetExitCodeProcess
        get_exit_code.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        get_exit_code.restype = wintypes.BOOL
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [wintypes.HANDLE]
        close_handle.restype = wintypes.BOOL

        handle = open_process(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            error = ctypes.get_last_error()
            if error == 87:  # ERROR_INVALID_PARAMETER: no such PID
                return False
            if error == 5:  # ERROR_ACCESS_DENIED: process exists, access restricted
                return True
            logger.warning("Could not open worker PID %s (WinError %s)", pid, error)
            return True
        try:
            exit_code = wintypes.DWORD()
            if not get_exit_code(handle, ctypes.byref(exit_code)):
                logger.warning(
                    "Could not read worker PID %s exit code (WinError %s)",
                    pid,
                    ctypes.get_last_error(),
                )
                return True
            return exit_code.value == STILL_ACTIVE
        finally:
            close_handle(handle)

    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        logger.warning("Could not verify worker PID %s: %s", pid, exc)
        # Fail safe: uncertainty must not close a possibly-live call.
        return True
    return True


def record_worker_heartbeat(
    call_id: uuid.UUID | str,
    worker_pid: int,
    *,
    now: datetime | None = None,
) -> bool:
    """Persist worker PID/heartbeat; returns False if call is already finalized."""
    parsed_id = uuid.UUID(str(call_id))
    with SessionLocal() as db:
        result = db.execute(
            update(Call)
            .where(
                Call.id == parsed_id,
                Call.status == "in_progress",
                Call.channel == "web",
            )
            .values(
                worker_pid=int(worker_pid),
                heartbeat_at=now or utcnow(),
            )
        )
        db.commit()
        return bool(result.rowcount)


def recover_stale_web_calls(
    *,
    now: datetime | None = None,
    stale_seconds: int = HEARTBEAT_STALE_SECONDS,
) -> list[uuid.UUID]:
    """Finalize only stale web calls whose recorded local worker has exited."""
    current = now or utcnow()
    cutoff = current - timedelta(seconds=stale_seconds)
    with SessionLocal() as db:
        candidate_ids = db.execute(
            select(Call.id).where(
                Call.status == "in_progress",
                Call.channel == "web",
                Call.heartbeat_at.is_not(None),
                Call.heartbeat_at <= cutoff,
                Call.worker_pid.is_not(None),
            )
        ).scalars().all()

    recovered: list[uuid.UUID] = []
    for call_id in candidate_ids:
        with SessionLocal() as db:
            call = db.execute(
                select(Call).where(Call.id == call_id).with_for_update()
            ).scalar_one_or_none()
            if call is None or call.status != "in_progress":
                continue
            if call.channel != "web":
                continue
            if not is_heartbeat_stale(
                call.heartbeat_at, now=current, stale_seconds=stale_seconds
            ):
                continue
            if worker_process_is_alive(call.worker_pid):
                continue

            finalized = finalize_call(
                db,
                call.id,
                "failed",
                "worker_lost",
                ended_at=current,
            )
            if finalized is not None:
                recovered.append(call.id)
                logger.warning(
                    "Recovered abandoned web call %s (worker PID %s is not running)",
                    call.id,
                    call.worker_pid,
                )
    return recovered


async def run_call_recovery_loop() -> None:
    """Periodic recovery loop; safe to run in more than one API process."""
    logger.info(
        "Call recovery loop started (heartbeat stale after %ss; scan every %ss)",
        HEARTBEAT_STALE_SECONDS,
        RECOVERY_INTERVAL_SECONDS,
    )
    while True:
        try:
            recovered = await asyncio.to_thread(recover_stale_web_calls)
            if recovered:
                logger.warning("Recovered %s abandoned web call(s)", len(recovered))
                from app.services.post_call import run_post_call_pipeline

                for call_id in recovered:
                    try:
                        await run_post_call_pipeline(call_id)
                    except Exception:
                        logger.exception(
                            "Post-call pipeline failed for recovered call %s",
                            call_id,
                        )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Call recovery scan failed")
        await asyncio.sleep(RECOVERY_INTERVAL_SECONDS)


async def run_worker_heartbeat(call_id: str, worker_pid: int) -> None:
    """Worker-side heartbeat task. Exits once the call is no longer in progress."""
    while True:
        try:
            active = await asyncio.to_thread(
                record_worker_heartbeat, call_id, worker_pid
            )
            if not active:
                logger.info("Call %s is already finalized; stopping heartbeat", call_id)
                return
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Could not update heartbeat for call %s", call_id)
        await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)
