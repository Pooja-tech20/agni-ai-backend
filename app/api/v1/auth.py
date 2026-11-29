
import uuid

from app.models.client import Client
from sqlalchemy.exc import IntegrityError
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from datetime import datetime, timedelta, timezone
from fastapi import Request
from app.models.login_session import LoginSession

from app.api.dependencies import get_current_user
from app.core.config import settings
from app.core.security import (
    create_access_token,
    create_refresh_token,
    decode_refresh_token,
    hash_password,
    verify_password,
)
from app.db.session import get_db
from app.models.roles import UserRole
from app.models.user import User
from app.schemas.auth import (
    LoginRequest,
    RefreshRequest,
    RegisterRequest,
    TokenResponse,
    UserResponse,
)


from decimal import Decimal

from app.core.config import settings
from app.models.billing import TxType
from app.services.billing import apply_transaction

from app.services.audit import record_audit

from app.core.two_factor import (
    decrypt_totp_secret,
    verify_totp_code,
)

router = APIRouter(
    prefix="/auth",
    tags=["Authentication"],
)

@router.post(
    "/register",
    response_model=UserResponse,
    status_code=status.HTTP_201_CREATED,
)
def register(
    request: RegisterRequest,
    db: Session = Depends(get_db),
):
    # Check if email already exists
    existing_user = (
        db.query(User)
        .filter(User.email == request.email)
        .first()
    )

    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email already registered",
        )

    # Create a Client for the organization
    client = Client(
        name=request.organization_name,
        email=request.email,
        phone=f"{request.phone_country_code}{request.phone_number}",
        credit_balance=Decimal("0"),  # signup credits go through the ledger below
    )

    db.add(client)
    db.flush()
    if settings.DEFAULT_SIGNUP_CREDITS > 0:
        apply_transaction(
            db, client.id, type=TxType.GRANT,
            amount=Decimal(str(settings.DEFAULT_SIGNUP_CREDITS)), description="Signup credits",
        )

    # Create new user and link it to the Client
    user = User(
        client_id=client.id,  # IMPORTANT: link user to client
        role=UserRole.ADMIN.value,  # first user of a new org owns it
        email=request.email,
        hashed_password=hash_password(request.password),
        first_name=request.first_name,
        last_name=request.last_name,
        organization_name=request.organization_name,
        phone_country_code=request.phone_country_code,
        phone_number=request.phone_number,
        referral_source=(
            request.referral_source.value
            if request.referral_source
            else None
        ),
    )

    db.add(user)

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email already registered",
        )

    db.refresh(user)

    return user



def _token_response(
    user: User,
    session_id: str,
) -> TokenResponse:
    return TokenResponse(
        access_token=create_access_token(
            user_id=str(user.id),
            role=user.role,
            session_id=session_id,
        ),
        refresh_token=create_refresh_token(
            user_id=str(user.id),
            role=user.role,
            session_id=session_id,
        ),
        expires_in=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        user=user,
    )

def _verify_user_2fa(user: User, code: str | None):
    if not user.two_factor_enabled:
        return

    if not code:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Two-factor authentication code required",
        )

    if not user.two_factor_secret:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Two-factor authentication is not configured correctly",
        )

    try:
        secret = decrypt_totp_secret(user.two_factor_secret)
        valid = verify_totp_code(secret, code)
    except (ValueError, RuntimeError):
        valid = False

    if not valid:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid two-factor authentication code",
        )


@router.post(
    "/login",
    response_model=TokenResponse,
)
@router.post(
    "/login",
    response_model=TokenResponse,
)
def login(
    request: LoginRequest,
    http_request: Request,
    db: Session = Depends(get_db),
):
    user = (
        db.query(User)
        .filter(User.email == request.email)
        .first()
    )

    if not user or not verify_password(
        request.password,
        user.hashed_password,
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
        )

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is inactive",
        )

    # Verify 2FA when enabled
    _verify_user_2fa(user, request.totp_code)

    # Create login session
    now = datetime.now(timezone.utc)

    login_session = LoginSession(
        user_id=user.id,
        created_at=now,
        last_seen_at=now,
        expires_at=now + timedelta(
            days=settings.REFRESH_TOKEN_EXPIRE_DAYS
        ),
        ip_address=(
            http_request.client.host
            if http_request.client
            else None
        ),
        user_agent=http_request.headers.get("user-agent"),
    )

    db.add(login_session)
    db.flush()

    # Record successful login
    record_audit(
        db,
        actor_id=user.id,
        action="auth.login_success",
        client_id=user.client_id,
        target_type="user",
        target_id=user.id,
    )

    db.commit()

    return _token_response(
        user,
        session_id=str(login_session.id),
    )

@router.post(
    "/refresh",
    response_model=TokenResponse,
)
def refresh(
    request: RefreshRequest,
    db: Session = Depends(get_db),
):
    invalid = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired refresh token or session",
        headers={"WWW-Authenticate": "Bearer"},
    )

    try:
        payload = decode_refresh_token(request.refresh_token)
        user_id = uuid.UUID(str(payload.get("sub")))
        session_id = uuid.UUID(str(payload.get("sid")))
    except (ValueError, TypeError):
        raise invalid

    user = db.get(User, user_id)

    if user is None or not user.is_active:
        raise invalid

    login_session = (
        db.query(LoginSession)
        .filter(
            LoginSession.id == session_id,
            LoginSession.user_id == user.id,
        )
        .first()
    )

    now = datetime.now(timezone.utc)

    if login_session is None or login_session.revoked_at is not None:
        raise invalid

    expires_at = login_session.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)

    if expires_at <= now:
        raise invalid

    # Enforce 2FA during refresh when enabled.
    _verify_user_2fa(user, request.totp_code)

    # Extend the session expiry and update activity.
    login_session.last_seen_at = now
    login_session.expires_at = now + timedelta(
        days=settings.REFRESH_TOKEN_EXPIRE_DAYS
    )

    db.commit()

    return _token_response(
        user,
        session_id=str(login_session.id),
    )

@router.get(
    "/me",
    response_model=UserResponse,
)
def get_me(
    current_user: User = Depends(get_current_user),
):
    return current_user