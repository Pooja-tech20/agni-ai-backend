from datetime import datetime, timedelta, timezone

from app.services.call_heartbeat import (
    HEARTBEAT_STALE_SECONDS,
    is_heartbeat_stale,
    worker_process_is_alive,
)


def test_missing_heartbeat_is_not_recovered():
    assert not is_heartbeat_stale(None)


def test_recent_heartbeat_is_not_stale():
    now = datetime.now(timezone.utc)
    assert not is_heartbeat_stale(now, now=now)


def test_old_heartbeat_is_stale():
    now = datetime.now(timezone.utc)
    old = now - timedelta(seconds=HEARTBEAT_STALE_SECONDS + 1)
    assert is_heartbeat_stale(old, now=now)


def test_naive_heartbeat_is_treated_as_utc():
    now = datetime.now(timezone.utc)
    old = (now - timedelta(seconds=HEARTBEAT_STALE_SECONDS + 1)).replace(tzinfo=None)
    assert is_heartbeat_stale(old, now=now)


def test_invalid_pid_is_not_alive():
    assert not worker_process_is_alive(None)
    assert not worker_process_is_alive(0)



def test_current_process_is_alive():
    import os

    assert worker_process_is_alive(os.getpid())
