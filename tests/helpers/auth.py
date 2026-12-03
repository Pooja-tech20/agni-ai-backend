"""Helpers for creating session-aware authentication in API tests.

These helpers mirror the production login-session contract without changing
production authentication or registration code.
"""
from datetime import datetime, timedelta, timezone

from app.core.config import settings
from app.core.security import create_access_token, create_refresh_token
from app.models.login_session import LoginSession


def attach_login_session(db, user, *, expires_at=None, revoked_at=None):
    """Create and attach a valid (or deliberately invalid) test login session."""
    now = datetime.now(timezone.utc)
    login_session = LoginSession(
        user_id=user.id,
        created_at=now,
        last_seen_at=now,
        expires_at=expires_at or now + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS),
        revoked_at=revoked_at,
    )
    db.add(login_session)
    db.flush()
    # Keep the test-only session identifier on this ORM instance so existing
    # header helpers can issue tokens without changing their call signatures.
    user._test_login_session_id = str(login_session.id)
    return login_session


def _session_id(user):
    session_id = getattr(user, "_test_login_session_id", None)
    if not session_id:
        raise ValueError(
            f"No test LoginSession attached to user {user.id}; "
            "call attach_login_session(db, user) first."
        )
    return session_id


def access_token_for_user(user):
    return create_access_token(
        user_id=str(user.id),
        role=user.role,
        session_id=_session_id(user),
    )


def refresh_token_for_user(user):
    return create_refresh_token(
        user_id=str(user.id),
        role=user.role,
        session_id=_session_id(user),
    )
