import uuid
from datetime import datetime, timezone

from app.models.login_session import LoginSession
from app.core.two_factor import (
    encrypt_totp_secret,
    decrypt_totp_secret,
    generate_totp_setup,
    verify_totp_code,
)
from pydantic import Field, field_validator

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    status,
)
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.orm import Session

from app.api.dependencies import get_current_user
from app.db.session import get_db
from app.models.user import User
from app.schemas.auth import UserResponse
from app.schemas.base import BaseSchema
from app.services.audit import record_audit
from app.core.security import hash_password, verify_password
from app.models.audit_log import AuditLog

from app.api.dependencies import get_current_user, security


router = APIRouter(
    prefix="/settings",
    tags=["Settings"],
)


class ProfileUpdateRequest(BaseSchema):
    first_name: str | None = Field(default=None, min_length=1, max_length=100)
    last_name: str | None = Field(default=None, min_length=1, max_length=100)

    @field_validator("first_name", "last_name")
    @classmethod
    def validate_name(cls, value):
        if value is not None:
            value = value.strip()
            if not value:
                raise ValueError("Name cannot be empty")
        return value

class ChangePasswordRequest(BaseSchema):
    current_password: str = Field(min_length=1)
    new_password: str = Field(min_length=8, max_length=128)

    @field_validator("new_password")
    @classmethod
    def validate_new_password(cls, value):
        if value.strip() != value:
            raise ValueError("Password cannot start or end with spaces")
        if not any(char.isalpha() for char in value):
            raise ValueError("Password must contain at least one letter")
        if not any(char.isdigit() for char in value):
            raise ValueError("Password must contain at least one number")
        return value
    
class TwoFactorCodeRequest(BaseSchema):
    code: str = Field(min_length=6, max_length=6)

    @field_validator("code")
    @classmethod
    def validate_code(cls, value):
        if not value.isdigit():
            raise ValueError("2FA code must contain exactly 6 digits")
        return value


class DisableTwoFactorRequest(TwoFactorCodeRequest):
    current_password: str = Field(min_length=1)

@router.get("/profile", response_model=UserResponse)
def get_profile(
    current_user: User = Depends(get_current_user),
):
    """Get the logged-in user's profile."""
    return current_user


@router.patch("/profile", response_model=UserResponse)
def update_profile(
    request: ProfileUpdateRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Update the logged-in user's first and last name."""

    changes = request.model_dump(exclude_unset=True)

    if not changes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Provide at least one field to update",
        )

    for field, value in changes.items():
        if value is not None:
            setattr(current_user, field, value)

    record_audit(
        db,
        actor_id=current_user.id,
        action="user.profile_updated",
        client_id=current_user.client_id,
        target_type="user",
        target_id=current_user.id,
        details={"updated_fields": list(changes.keys())},
    )

    db.commit()
    db.refresh(current_user)

    return current_user


@router.get("/activity")
def get_recent_activity(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return recent audit events belonging to the current organization."""

    query = db.query(AuditLog)

    if current_user.client_id is not None:
        query = query.filter(
            AuditLog.client_id == current_user.client_id
        )
    else:
        # Accounts without an organization see only their own events.
        query = query.filter(
            AuditLog.actor_id == current_user.id
        )

    rows = (
        query
        .order_by(AuditLog.created_at.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )

    return {
        "total": query.count(),
        "items": [
            {
                "id": str(row.id),
                "action": row.action,
                "actor_id": str(row.actor_id) if row.actor_id else None,
                "client_id": str(row.client_id) if row.client_id else None,
                "target_type": row.target_type,
                "target_id": row.target_id,
                "details": row.details,
                "created_at": row.created_at,
            }
            for row in rows
        ],
    }


@router.post("/change-password")
def change_password(
    request: ChangePasswordRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Change the logged-in user's password."""

    if not verify_password(
        request.current_password,
        current_user.hashed_password,
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Current password is incorrect",
        )

    if request.current_password == request.new_password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="New password must be different from current password",
        )

    current_user.hashed_password = hash_password(request.new_password)

    record_audit(
        db,
        actor_id=current_user.id,
        action="user.password_changed",
        client_id=current_user.client_id,
        target_type="user",
        target_id=current_user.id,
    )

    db.commit()

    return {"message": "Password changed successfully"}

@router.get("/2fa/status")
def get_two_factor_status(
    current_user: User = Depends(get_current_user),
):
    return {
        "enabled": current_user.two_factor_enabled,
        "setup_pending": current_user.two_factor_pending_secret is not None,
    }


@router.post("/2fa/setup")
def setup_two_factor(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.two_factor_enabled:
        raise HTTPException(
            status_code=400,
            detail="Two-factor authentication is already enabled",
        )

    setup = generate_totp_setup(current_user.email)

    current_user.two_factor_pending_secret = encrypt_totp_secret(
        setup["secret"]
    )

    db.commit()

    return {
        "message": "Scan the QR code with your authenticator app, then verify it",
        **setup,
    }


@router.post("/2fa/verify")
def verify_two_factor_setup(
    request: TwoFactorCodeRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.two_factor_enabled:
        raise HTTPException(
            status_code=400,
            detail="Two-factor authentication is already enabled",
        )

    if not current_user.two_factor_pending_secret:
        raise HTTPException(
            status_code=400,
            detail="Please complete 2FA setup first",
        )

    secret = decrypt_totp_secret(
        current_user.two_factor_pending_secret
    )

    if not verify_totp_code(secret, request.code):
        raise HTTPException(
            status_code=400,
            detail="Invalid authentication code",
        )

    current_user.two_factor_secret = current_user.two_factor_pending_secret
    current_user.two_factor_pending_secret = None
    current_user.two_factor_enabled = True

    record_audit(
        db,
        actor_id=current_user.id,
        action="user.two_factor_enabled",
        client_id=current_user.client_id,
        target_type="user",
        target_id=current_user.id,
    )

    db.commit()

    return {"message": "Two-factor authentication enabled successfully"}


@router.post("/2fa/disable")
def disable_two_factor(
    request: DisableTwoFactorRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if not current_user.two_factor_enabled or not current_user.two_factor_secret:
        raise HTTPException(
            status_code=400,
            detail="Two-factor authentication is not enabled",
        )

    if not verify_password(
        request.current_password,
        current_user.hashed_password,
    ):
        raise HTTPException(
            status_code=400,
            detail="Current password is incorrect",
        )

    secret = decrypt_totp_secret(current_user.two_factor_secret)

    if not verify_totp_code(secret, request.code):
        raise HTTPException(
            status_code=400,
            detail="Invalid authentication code",
        )

    current_user.two_factor_enabled = False
    current_user.two_factor_secret = None
    current_user.two_factor_pending_secret = None

    record_audit(
        db,
        actor_id=current_user.id,
        action="user.two_factor_disabled",
        client_id=current_user.client_id,
        target_type="user",
        target_id=current_user.id,
    )

    db.commit()

    return {"message": "Two-factor authentication disabled successfully"}

@router.get("/sessions")
def get_active_sessions(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    now = datetime.now(timezone.utc)

    sessions = (
        db.query(LoginSession)
        .filter(
            LoginSession.user_id == current_user.id,
            LoginSession.revoked_at.is_(None),
            LoginSession.expires_at > now,
        )
        .order_by(LoginSession.last_seen_at.desc())
        .all()
    )

    return {
        "total": len(sessions),
        "items": [
            {
                "id": str(session.id),
                "ip_address": session.ip_address,
                "user_agent": session.user_agent,
                "created_at": session.created_at,
                "last_seen_at": session.last_seen_at,
                "expires_at": session.expires_at,
            }
            for session in sessions
        ],
    }


@router.delete("/sessions/{session_id}")
def revoke_login_session(
    session_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    session = (
        db.query(LoginSession)
        .filter(
            LoginSession.id == session_id,
            LoginSession.user_id == current_user.id,
        )
        .first()
    )

    if session is None:
        raise HTTPException(
            status_code=404,
            detail="Login session not found",
        )

    if session.revoked_at is None:
        session.revoked_at = datetime.now(timezone.utc)
        db.commit()

    return {"message": "Login session revoked successfully"}


@router.post("/sessions/logout-all")
def revoke_other_login_sessions(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    from app.core.security import decode_access_token

    try:
        payload = decode_access_token(credentials.credentials)
        current_session_id = uuid.UUID(str(payload.get("sid")))
    except (ValueError, TypeError):
        raise HTTPException(
            status_code=401,
            detail="Invalid login session",
        )

    now = datetime.now(timezone.utc)

    updated = (
        db.query(LoginSession)
        .filter(
            LoginSession.user_id == current_user.id,
            LoginSession.id != current_session_id,
            LoginSession.revoked_at.is_(None),
        )
        .update(
            {LoginSession.revoked_at: now},
            synchronize_session=False,
        )
    )

    db.commit()

    return {
        "message": "Other login sessions revoked successfully",
        "revoked_count": updated,
    }