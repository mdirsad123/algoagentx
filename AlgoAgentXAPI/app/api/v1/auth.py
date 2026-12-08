"""Authentication: password login, signup + email verification, Google sign-in,
admin email OTP (MFA), password reset, sessions and logout.

Security properties (see tests/test_auth_security*.py):
  * Sessions live in an HttpOnly cookie; the token is never returned to page script.
  * Normal users must have a verified email to log in with a password.
  * Admin sessions are only ever issued after a second factor (email OTP), for password
    and Google sign-in alike. A non-MFA session never carries admin privileges.
  * OTPs, reset tokens and verification tokens are consumed with one conditional UPDATE,
    so a value can be used once even under concurrent requests.
  * Every flow is rate limited per account and per client address.
  * Password reset/change, role changes and deactivation revoke all existing sessions.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import logging
import os
import secrets
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import SQLAlchemyError

from ...core import rate_limit
from ...core.account_status import DEACTIVATED_DETAIL, invalidate_account_cache, load_account_state, revoke_user_sessions
from ...core.config import settings
from ...core.dependencies import get_current_user
from ...core.passwords import hash_password, needs_rehash, validate_new_password, verify_password
from ...core.security import (
    SAFE_METHODS,
    clear_session_cookies,
    csrf_valid,
    extract_token,
    get_user_from_token,
    issue_session_token,
    revoke_jti,
    set_session_cookies,
)
from ...db.models import AdminLoginOtp, EmailVerificationToken, User
from ...db.models.password_reset_tokens import PasswordResetToken
from ...db.session import async_session
from ...services.credits.starter_credits import SOURCE_GOOGLE_SIGNUP, SOURCE_SIGNUP, provision_new_user_safely
from ...schemas import (
    AdminOtpResendRequest,
    AdminOtpVerifyRequest,
    ForgotPasswordRequest,
    GoogleLoginRequest,
    ResendVerificationRequest,
    ResetPasswordRequest,
    UserCreate,
    UserLogin,
    VerifyEmailRequest,
)

logger = logging.getLogger(__name__)
router = APIRouter()

GENERIC_LOGIN_ERROR = "Invalid email or password"
RESET_GENERIC_MESSAGE = "If this email exists, password reset instructions have been sent."
VERIFY_GENERIC_MESSAGE = "If this account needs verification, a new verification email has been sent."
GENERIC_OTP_ERROR = "Invalid or expired OTP session"
INVALID_RESET_TOKEN = "Invalid or expired reset token"
INVALID_VERIFY_TOKEN = "Invalid or expired verification link"
OTP_PURPOSE_PASSWORD = "ADMIN_LOGIN"
OTP_PURPOSE_GOOGLE = "ADMIN_GOOGLE_LOGIN"
GOOGLE_ISSUERS = {"accounts.google.com", "https://accounts.google.com"}

_DUMMY_HASH: Optional[str] = None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _client_ip(request: Request) -> Optional[str]:
    """Client address. Only the hops appended by our own reverse proxy are trusted:
    the left-most X-Forwarded-For entries are client-controlled and are ignored."""
    hops = int(getattr(settings, "auth_trusted_proxy_hops", 1) or 0)
    forwarded = [part.strip() for part in (request.headers.get("x-forwarded-for") or "").split(",") if part.strip()]
    if hops > 0 and len(forwarded) >= hops:
        return forwarded[-hops]
    return request.client.host if request.client else None


def _normalize_email(email: Optional[str]) -> str:
    return (email or "").strip().lower()


def _token_hash(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _otp_hash(otp: str, session_id: str) -> str:
    message = f"{str(session_id)}:{str(otp).strip()}".encode("utf-8")
    return hmac.new(settings.jwt_secret_key.encode("utf-8"), message, hashlib.sha256).hexdigest()


def _generate_otp() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def _dev_secret_delivery_enabled() -> bool:
    """Local development only, explicit opt-in: return/log one-time links and OTPs when no
    SMTP server is configured. Never in staging or production."""
    return (
        settings.is_development
        and not settings.is_production
        and os.getenv("AUTH_DEV_EXPOSE_SECRETS", "").strip().lower() == "true"
    )


def _is_admin(user: Optional[User]) -> bool:
    return str(getattr(user, "role", "user") or "user").lower() == "admin"


def _user_response(user: User) -> dict:
    return {
        "id": str(user.id),
        "email": user.email,
        "role": "admin" if _is_admin(user) else "user",
        "fullname": user.fullname,
        "avatar_url": getattr(user, "avatar_url", None),
        "auth_provider": getattr(user, "auth_provider", "local") or "local",
        "email_verified": bool(getattr(user, "email_verified", False)),
    }


def _create_access_token(user: User, remember_me: bool = False, mfa_verified: bool = False) -> str:
    """Signed session token for ``user`` (tests and internal callers). Admin privileges
    are only present when ``mfa_verified`` is True."""
    return issue_session_token(
        user_id=str(user.id),
        email=user.email,
        role=str(user.role or "user"),
        session_version=int(getattr(user, "session_version", 0) or 0),
        mfa_verified=mfa_verified,
        remember_me=remember_me,
    ).token


def _start_session(response: Response, user: User, *, remember_me: bool, mfa_verified: bool) -> dict:
    issued = issue_session_token(
        user_id=str(user.id),
        email=user.email,
        role=str(user.role or "user"),
        session_version=int(getattr(user, "session_version", 0) or 0),
        mfa_verified=mfa_verified,
        remember_me=remember_me,
    )
    set_session_cookies(response, issued)
    return {
        "token_type": "cookie",
        "user": _user_response(user),
        "csrf_token": issued.csrf_token,
        "session_expires_at": issued.expires_at.isoformat(),
        "remember_me": issued.persistent,
    }


async def _find_user_by_email(db, email: str) -> Optional[User]:
    stmt = select(User).where(func.lower(User.email) == _normalize_email(email))
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


def _dummy_password_check(password: str) -> None:
    """Spend the same bcrypt time for unknown accounts so timing does not reveal them."""
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = hash_password(secrets.token_urlsafe(16))
    verify_password(password, _DUMMY_HASH)


async def _increment_failed_login(db, user: Optional[User]) -> None:
    if not user:
        return
    try:
        user.failed_login_count = int(getattr(user, "failed_login_count", 0) or 0) + 1
        await db.commit()
    except Exception as exc:
        await db.rollback()
        logger.warning("[AUTH] Failed login counter update skipped: %s", type(exc).__name__)


async def _mark_login_success(db, user: User, provider: str) -> None:
    user.failed_login_count = 0
    user.last_login_at = _utcnow()
    user.last_login_provider = provider
    await db.commit()
    await db.refresh(user)


async def _send_login_alert(db, user: User, request: Request) -> None:
    try:
        from app.services.email_service import send_login_alert

        await send_login_alert(db, user, _client_ip(request), request.headers.get("user-agent"))
    except Exception as exc:
        logger.warning("[AUTH] Login alert email skipped: %s", type(exc).__name__)


# --------------------------------------------------------------------------- admin OTP (MFA)

async def _create_admin_otp_session(db, user: User, request: Request, purpose: str = OTP_PURPOSE_PASSWORD) -> AdminLoginOtp:
    now = _utcnow()
    max_sessions = int(getattr(settings, "admin_otp_max_sessions_per_hour", 5) or 5)
    recent = (
        await db.execute(
            select(func.count(AdminLoginOtp.id)).where(
                AdminLoginOtp.user_id == user.id, AdminLoginOtp.created_at > now - timedelta(hours=1)
            )
        )
    ).scalar() or 0
    if int(recent) >= max_sessions:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Too many OTP requests. Please try again later.")

    # A new challenge supersedes every open one for this admin.
    await db.execute(
        update(AdminLoginOtp)
        .where(AdminLoginOtp.user_id == user.id, AdminLoginOtp.used_at.is_(None))
        .values(used_at=now)
    )
    session_id = uuid.uuid4()
    otp = _generate_otp()
    expires_minutes = int(getattr(settings, "admin_otp_expire_minutes", 10) or 10)
    cooldown_seconds = int(getattr(settings, "admin_otp_resend_cooldown_seconds", 60) or 60)
    otp_row = AdminLoginOtp(
        id=session_id,
        user_id=user.id,
        email=user.email,
        otp_hash=_otp_hash(otp, str(session_id)),
        purpose=purpose,
        attempts=0,
        resend_count=0,
        max_attempts=int(getattr(settings, "admin_otp_max_attempts", 5) or 5),
        expires_at=now + timedelta(minutes=expires_minutes),
        resend_available_at=now + timedelta(seconds=cooldown_seconds),
        last_sent_at=now,
        ip_address=_client_ip(request),
        user_agent=(request.headers.get("user-agent") or "")[:512],
    )
    db.add(otp_row)
    await db.commit()
    await db.refresh(otp_row)
    await _deliver_otp(user.email, otp, expires_minutes, request)
    logger.info("[AUTH] Admin first factor verified; OTP challenge created for user_id=%s", user.id)
    return otp_row


async def _deliver_otp(email: str, otp: str, expires_minutes: int, request: Request) -> None:
    sent = False
    try:
        from app.services.email_service import send_admin_login_otp_email

        sent = await send_admin_login_otp_email(email, otp, expires_minutes, _client_ip(request), request.headers.get("user-agent"))
    except Exception as exc:
        logger.warning("[AUTH] Admin OTP email failed: %s", type(exc).__name__)
    if not sent and _dev_secret_delivery_enabled():
        logger.warning("[AUTH DEV] Admin OTP for %s: %s (AUTH_DEV_EXPOSE_SECRETS=true, development only)", email, otp)


def _otp_challenge_response(otp_row: AdminLoginOtp) -> dict:
    return {
        "requires_otp": True,
        "otp_session_id": str(otp_row.id),
        "message": "OTP sent to admin email",
        "resend_cooldown_seconds": int(getattr(settings, "admin_otp_resend_cooldown_seconds", 60) or 60),
    }


def _parse_uuid(value: str) -> Optional[uuid.UUID]:
    try:
        return uuid.UUID(str(value))
    except Exception:
        return None


# --------------------------------------------------------------------------- password login

@router.post("/login")
async def login(login_data: UserLogin, request: Request, response: Response):
    email = _normalize_email(login_data.email)
    ip = _client_ip(request)
    await rate_limit.enforce(rate_limit.LOGIN_PER_IP, ip)
    await rate_limit.enforce(rate_limit.LOGIN_PER_ACCOUNT, email)
    try:
        async with async_session() as db:
            user = await _find_user_by_email(db, email)
            if not user or not user.password_hash:
                _dummy_password_check(login_data.password)
                await _increment_failed_login(db, user)
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=GENERIC_LOGIN_ERROR)

            if not verify_password(login_data.password, user.password_hash):
                await _increment_failed_login(db, user)
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=GENERIC_LOGIN_ERROR)

            # Checked only after the password is proven, so they reveal nothing to guessers.
            if not (await load_account_state(db, user.id, use_cache=False)).is_active:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=DEACTIVATED_DETAIL)

            if needs_rehash(user.password_hash):
                user.password_hash = hash_password(login_data.password)

            if _is_admin(user):
                if not bool(getattr(settings, "admin_otp_enabled", True)):
                    # MFA is mandatory for admins; the old switch no longer disables it.
                    logger.warning("[AUTH] ADMIN_OTP_ENABLED=false is ignored: admin MFA is always required")
                await db.commit()
                otp_row = await _create_admin_otp_session(db, user, request, OTP_PURPOSE_PASSWORD)
                await rate_limit.clear(rate_limit.LOGIN_PER_ACCOUNT, email)
                return _otp_challenge_response(otp_row)

            if bool(getattr(settings, "require_email_verification", True)) and not bool(user.email_verified):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={
                        "code": "EMAIL_NOT_VERIFIED",
                        "message": "Please verify your email address before signing in. Check your inbox or request a new verification email.",
                    },
                )

            await _mark_login_success(db, user, "local")
            await rate_limit.clear(rate_limit.LOGIN_PER_ACCOUNT, email)
            body = _start_session(response, user, remember_me=bool(login_data.remember_me), mfa_verified=False)
            await _send_login_alert(db, user, request)
            return body
    except HTTPException:
        raise
    except SQLAlchemyError as e:
        logger.error("[AUTH] Database error during login: %s", type(e).__name__)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Database unavailable")


@router.post("/admin/verify-otp")
async def verify_admin_otp(body: AdminOtpVerifyRequest, request: Request, response: Response):
    ip = _client_ip(request)
    await rate_limit.enforce(rate_limit.OTP_VERIFY_PER_IP, ip)
    otp = str(body.otp or "").strip()
    session_uuid = _parse_uuid(body.otp_session_id)
    if not session_uuid or not otp.isdigit() or len(otp) != 6:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=GENERIC_OTP_ERROR)

    async with async_session() as db:
        owner = (await db.execute(select(AdminLoginOtp.user_id).where(AdminLoginOtp.id == session_uuid))).scalar_one_or_none()
        if owner is None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=GENERIC_OTP_ERROR)
        await rate_limit.enforce(rate_limit.OTP_VERIFY_PER_ACCOUNT, str(owner))

        now = _utcnow()
        # Atomic consume: only one request can flip used_at for a matching, live challenge.
        consumed = (
            await db.execute(
                update(AdminLoginOtp)
                .where(
                    AdminLoginOtp.id == session_uuid,
                    AdminLoginOtp.used_at.is_(None),
                    AdminLoginOtp.expires_at > now,
                    AdminLoginOtp.attempts < AdminLoginOtp.max_attempts,
                    AdminLoginOtp.otp_hash == _otp_hash(otp, str(session_uuid)),
                )
                .values(used_at=now)
                .returning(AdminLoginOtp.user_id, AdminLoginOtp.purpose)
            )
        ).first()
        if consumed is None:
            # Count the failed guess; burn the challenge once attempts are exhausted or expired.
            await db.execute(
                update(AdminLoginOtp)
                .where(AdminLoginOtp.id == session_uuid, AdminLoginOtp.used_at.is_(None))
                .values(
                    attempts=AdminLoginOtp.attempts + 1,
                    used_at=text(
                        "CASE WHEN attempts + 1 >= max_attempts OR expires_at <= now() THEN now() ELSE NULL END"
                    ),
                )
            )
            await db.commit()
            logger.warning("[AUTH] Admin OTP verification failed for user_id=%s", owner)
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=GENERIC_OTP_ERROR)

        user = (await db.execute(select(User).where(User.id == consumed[0]))).scalar_one_or_none()
        if not user or not _is_admin(user):
            await db.commit()
            logger.warning("[AUTH] Admin OTP consumed for a non-admin account user_id=%s", consumed[0])
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=GENERIC_OTP_ERROR)
        if not (await load_account_state(db, user.id, use_cache=False)).is_active:
            await db.commit()
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=DEACTIVATED_DETAIL)

        provider = "google_otp" if consumed[1] == OTP_PURPOSE_GOOGLE else "local_otp"
        await _mark_login_success(db, user, provider)  # commits the consumed challenge too
        await rate_limit.clear(rate_limit.OTP_VERIFY_PER_ACCOUNT, str(owner))
        result = _start_session(response, user, remember_me=False, mfa_verified=True)
        await _send_login_alert(db, user, request)
        logger.info("[AUTH] Admin OTP verified for user_id=%s", user.id)
        return result


@router.post("/admin/resend-otp")
async def resend_admin_otp(body: AdminOtpResendRequest, request: Request):
    await rate_limit.enforce(rate_limit.OTP_RESEND_PER_IP, _client_ip(request))
    session_uuid = _parse_uuid(body.otp_session_id)
    if not session_uuid:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=GENERIC_OTP_ERROR)

    async with async_session() as db:
        now = _utcnow()
        row = (await db.execute(select(AdminLoginOtp).where(AdminLoginOtp.id == session_uuid))).scalar_one_or_none()
        if not row or row.used_at is not None or row.expires_at <= now:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=GENERIC_OTP_ERROR)
        max_resends = int(getattr(settings, "admin_otp_max_resends", 3) or 3)
        if int(row.resend_count or 0) >= max_resends:
            raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="OTP resend limit reached. Please sign in again.")
        if row.resend_available_at and row.resend_available_at > now:
            remaining = max(1, int((row.resend_available_at - now).total_seconds()))
            raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=f"Please wait {remaining} seconds before requesting a new OTP")

        user = (await db.execute(select(User).where(User.id == row.user_id))).scalar_one_or_none()
        if not user or not _is_admin(user):
            row.used_at = now
            await db.commit()
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=GENERIC_OTP_ERROR)

        otp = _generate_otp()
        expires_minutes = int(getattr(settings, "admin_otp_expire_minutes", 10) or 10)
        cooldown_seconds = int(getattr(settings, "admin_otp_resend_cooldown_seconds", 60) or 60)
        # Conditional update: concurrent resends cannot exceed the cap or skip the cooldown.
        # Failed attempts are NOT reset, so resending never buys extra guesses.
        updated = (
            await db.execute(
                update(AdminLoginOtp)
                .where(
                    AdminLoginOtp.id == session_uuid,
                    AdminLoginOtp.used_at.is_(None),
                    AdminLoginOtp.resend_count < max_resends,
                    (AdminLoginOtp.resend_available_at.is_(None)) | (AdminLoginOtp.resend_available_at <= now),
                )
                .values(
                    otp_hash=_otp_hash(otp, str(session_uuid)),
                    resend_count=AdminLoginOtp.resend_count + 1,
                    expires_at=now + timedelta(minutes=expires_minutes),
                    last_sent_at=now,
                    resend_available_at=now + timedelta(seconds=cooldown_seconds),
                )
                .returning(AdminLoginOtp.id)
            )
        ).first()
        await db.commit()
        if updated is None:
            raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Please wait before requesting a new OTP")
        await _deliver_otp(user.email, otp, expires_minutes, request)
        logger.info("[AUTH] Admin OTP resent for user_id=%s", user.id)
        return {"message": "OTP sent to admin email", "resend_cooldown_seconds": cooldown_seconds}


# --------------------------------------------------------------------------- signup + email verification

async def _issue_verification_email(db, user: User, request: Request) -> Optional[str]:
    """Create a verification token (respecting the per-account hourly cap) and send it.
    Returns the link only when development secret delivery is explicitly enabled."""
    now = _utcnow()
    cap = int(getattr(settings, "email_verification_max_per_hour", 3) or 3)
    recent = (
        await db.execute(
            select(func.count(EmailVerificationToken.id)).where(
                EmailVerificationToken.user_id == user.id, EmailVerificationToken.created_at > now - timedelta(hours=1)
            )
        )
    ).scalar() or 0
    if int(recent) >= cap:
        logger.info("[AUTH] Verification email cap reached for user_id=%s", user.id)
        return None
    await db.execute(
        update(EmailVerificationToken)
        .where(EmailVerificationToken.user_id == user.id, EmailVerificationToken.used_at.is_(None))
        .values(used_at=now)
    )
    raw_token = secrets.token_urlsafe(32)
    minutes = int(getattr(settings, "email_verification_token_minutes", 1440) or 1440)
    db.add(
        EmailVerificationToken(
            user_id=user.id,
            email=_normalize_email(user.email),
            token_hash=_token_hash(raw_token),
            expires_at=now + timedelta(minutes=minutes),
            request_ip=_client_ip(request),
        )
    )
    await db.commit()
    link = f"{_email_link_base_url()}/auth/verify-email?token={raw_token}"
    sent = False
    try:
        from app.services.email_service import send_email_verification_email

        sent = await send_email_verification_email(user.email, link, minutes)
    except Exception as exc:
        logger.warning("[AUTH] Verification email failed: %s", type(exc).__name__)
    if not sent and _dev_secret_delivery_enabled():
        return link
    return None


@router.post("/signup")
async def signup(user_data: UserCreate, request: Request):
    await rate_limit.enforce(rate_limit.SIGNUP_PER_IP, _client_ip(request))
    email = _normalize_email(user_data.email)
    validate_new_password(user_data.password, email=email)
    try:
        async with async_session() as db:
            if await _find_user_by_email(db, email):
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="User with this email already exists")
            if user_data.mobile:
                result = await db.execute(select(User).where(User.mobile == user_data.mobile))
                if result.scalar_one_or_none():
                    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="User with this mobile number already exists")

            new_user = User(
                email=email,
                password_hash=hash_password(user_data.password),
                role="user",  # signup can never create privileged accounts
                fullname=user_data.fullname,
                mobile=user_data.mobile,
                auth_provider="local",
                email_verified=False,
                session_version=0,
            )
            db.add(new_user)
            await db.flush()
            # One-time free starter credits + wallet initialisation (idempotent).
            await provision_new_user_safely(db, str(new_user.id), source=SOURCE_SIGNUP)
            await db.commit()
            await db.refresh(new_user)
            if not bool(getattr(settings, "require_email_verification", True)):
                # Verification disabled: the account stays unverified (email_verified=False);
                # login simply does not require it. No token is issued.
                return {
                    "message": "Account created. You can now sign in.",
                    "verification_required": False,
                    "user": _user_response(new_user),
                }
            dev_link = await _issue_verification_email(db, new_user, request)
            body = {
                "message": "Account created. Check your email to verify your address before signing in.",
                "verification_required": True,
                "user": _user_response(new_user),
            }
            if dev_link:
                body["dev_verification_link"] = dev_link
            return body
    except HTTPException:
        raise
    except SQLAlchemyError as e:
        logger.error("[AUTH] Database error during signup: %s", type(e).__name__)
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Database unavailable")


@router.post("/verify-email")
async def verify_email(body: VerifyEmailRequest, request: Request):
    await rate_limit.enforce(rate_limit.RESET_CONFIRM_PER_IP, _client_ip(request))
    raw_token = (body.token or "").strip()
    if not raw_token:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=INVALID_VERIFY_TOKEN)
    async with async_session() as db:
        now = _utcnow()
        consumed = (
            await db.execute(
                update(EmailVerificationToken)
                .where(
                    EmailVerificationToken.token_hash == _token_hash(raw_token),
                    EmailVerificationToken.used_at.is_(None),
                    EmailVerificationToken.expires_at > now,
                )
                .values(used_at=now)
                .returning(EmailVerificationToken.user_id, EmailVerificationToken.email)
            )
        ).first()
        if consumed is None:
            await db.rollback()
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=INVALID_VERIFY_TOKEN)
        user = (await db.execute(select(User).where(User.id == consumed[0]))).scalar_one_or_none()
        if not user or _normalize_email(user.email) != _normalize_email(consumed[1]):
            await db.commit()
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=INVALID_VERIFY_TOKEN)
        user.email_verified = True
        await db.commit()
        invalidate_account_cache(user.id)
        return {"message": "Email verified. You can now sign in.", "email_verified": True}


@router.post("/resend-verification")
async def resend_verification(body: ResendVerificationRequest, request: Request):
    await rate_limit.enforce(rate_limit.VERIFY_REQUEST_PER_IP, _client_ip(request))
    email = _normalize_email(body.email)
    response: dict = {"message": VERIFY_GENERIC_MESSAGE}
    async with async_session() as db:
        user = await _find_user_by_email(db, email)
        if user and not user.email_verified and not _is_admin(user):
            if (await load_account_state(db, user.id, use_cache=False)).is_active:
                dev_link = await _issue_verification_email(db, user, request)
                if dev_link:
                    response["dev_verification_link"] = dev_link
    return response


# --------------------------------------------------------------------------- Google

def _verify_google_credential(credential: str) -> dict:
    """Verify a Google ID token: signature, expiry, audience, issuer, verified email."""
    client_id = str(getattr(settings, "google_client_id", "") or "")
    try:
        from google.auth.transport import requests as google_requests
        from google.oauth2 import id_token
    except Exception as exc:
        logger.error("[AUTH] google-auth dependency is missing: %s", type(exc).__name__)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Google OAuth dependency is not installed")
    try:
        info = id_token.verify_oauth2_token(credential, google_requests.Request(), client_id, clock_skew_in_seconds=10)
    except Exception as exc:
        logger.warning("[AUTH] Invalid Google credential: %s", type(exc).__name__)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid Google credential")
    return info


def _validate_google_claims(info: dict) -> tuple[str, str]:
    client_id = str(getattr(settings, "google_client_id", "") or "")
    if info.get("aud") != client_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid Google audience")
    if info.get("azp") and info.get("azp") != client_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid Google authorized party")
    if info.get("iss") not in GOOGLE_ISSUERS:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid Google issuer")
    try:
        if int(info.get("exp") or 0) <= int(_utcnow().timestamp()):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Google credential expired")
    except (TypeError, ValueError):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid Google credential")
    email = _normalize_email(info.get("email"))
    verified = info.get("email_verified")
    if not email or not (verified is True or str(verified).lower() == "true"):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Google email is not verified")
    allowed_domain = (getattr(settings, "google_allowed_email_domain", "") or "").strip().lower().lstrip("@")
    if allowed_domain and not email.endswith("@" + allowed_domain):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Google login is not allowed for this email domain")
    google_sub = str(info.get("sub") or "")
    if not google_sub:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid Google account")
    return email, google_sub


@router.post("/google")
async def google_login(payload: GoogleLoginRequest, request: Request, response: Response):
    if not getattr(settings, "google_auth_enabled", False):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Google login is disabled")
    if not getattr(settings, "google_client_id", ""):
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Google OAuth is not configured")
    await rate_limit.enforce(rate_limit.LOGIN_PER_IP, _client_ip(request))

    info = _verify_google_credential(payload.credential)
    email, google_sub = _validate_google_claims(info)

    async with async_session() as db:
        user = (await db.execute(select(User).where(User.google_sub == google_sub))).scalar_one_or_none()
        if not user:
            user = await _find_user_by_email(db, email)
            if user and user.google_sub and user.google_sub != google_sub:
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This email is linked to a different Google account")

        if user and not (await load_account_state(db, user.id, use_cache=False)).is_active:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=DEACTIVATED_DETAIL)

        if user and _is_admin(user):
            if not getattr(settings, "google_admin_login_enabled", False):
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Google login is not enabled for admin accounts")
            if not user.google_sub:
                # Never link a Google identity to an admin on first sight.
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Google sign-in is not linked to this admin account")
            # Google is only the first factor for admins: the email OTP is still required.
            otp_row = await _create_admin_otp_session(db, user, request, OTP_PURPOSE_GOOGLE)
            return _otp_challenge_response(otp_row)

        is_new_account = user is None
        if user:
            if not user.google_sub:
                if user.password_hash and not user.email_verified:
                    # Pre-account-takeover defence: someone registered this email with a
                    # password but never proved ownership. The verified Google owner takes
                    # the account; the unproven password and its sessions are discarded.
                    user.password_hash = None
                    user.auth_provider = "google"
                    await revoke_user_sessions(db, user.id)
                    await db.flush()
                    await db.refresh(user)
                    logger.warning("[AUTH] Unverified password removed while linking Google for user_id=%s", user.id)
                user.google_sub = google_sub
            user.avatar_url = info.get("picture") or getattr(user, "avatar_url", None)
            user.email_verified = True
            if not user.auth_provider or user.auth_provider == "local":
                user.auth_provider = "google" if not user.password_hash else "local_google"
        else:
            user = User(
                email=email,
                password_hash=None,
                role="user",
                fullname=info.get("name") or email.split("@")[0],
                auth_provider="google",
                google_sub=google_sub,
                avatar_url=info.get("picture"),
                email_verified=True,
                session_version=0,
            )
            db.add(user)
            await db.flush()
            # One-time free starter credits + wallet initialisation (idempotent).
            await provision_new_user_safely(db, str(user.id), source=SOURCE_GOOGLE_SIGNUP)

        await _mark_login_success(db, user, "google")
        # A brand-new account never starts with a long-lived "remember me" session.
        remember = bool(payload.remember_me) and not is_new_account
        return _start_session(response, user, remember_me=remember, mfa_verified=False)


def _email_link_base_url() -> str:
    """Base URL for links inside emails: EMAIL_LINK_BASE_URL, else FRONTEND_URL."""
    base = getattr(settings, "email_link_base_url", "") or getattr(settings, "frontend_url", "") or "http://localhost:3000"
    return str(base).rstrip("/")


# --------------------------------------------------------------------------- session

@router.get("/verify")
async def verify_token_route(current_user: dict = Depends(get_current_user)):
    return {"valid": True, "user": _public_session_user(current_user)}


@router.get("/me")
async def me(current_user: dict = Depends(get_current_user)):
    return {"user": _public_session_user(current_user)}


def _public_session_user(current_user: dict) -> dict:
    return {
        "user_id": current_user.get("user_id"),
        "email": current_user.get("email"),
        "role": current_user.get("role"),
        "mfa": bool(current_user.get("mfa")),
        "session_expires_at": current_user.get("exp"),
    }


@router.post("/logout")
async def logout(request: Request, response: Response):
    """End this session: revoke its id server-side and clear the cookies."""
    token, source = extract_token(request)
    claims = get_user_from_token(token) if token else None
    if claims:
        if source == "cookie" and request.method.upper() not in SAFE_METHODS and not csrf_valid(request, claims):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail={"code": "CSRF_FAILED", "message": "Missing or invalid CSRF token"})
        await revoke_jti(claims.get("jti"), claims.get("exp"))
    clear_session_cookies(response)
    return {"message": "Logged out"}


@router.post("/logout-all")
async def logout_all(response: Response, current_user: dict = Depends(get_current_user)):
    """Revoke every session of the current account (all devices)."""
    async with async_session() as db:
        await revoke_user_sessions(db, current_user["user_id"])
        await db.commit()
    clear_session_cookies(response)
    return {"message": "Signed out of all devices"}


# --------------------------------------------------------------------------- password reset

@router.post("/forgot-password")
async def forgot_password(body: ForgotPasswordRequest, request: Request):
    ip = _client_ip(request)
    await rate_limit.enforce(rate_limit.RESET_REQUEST_PER_IP, ip)
    email = _normalize_email(body.email)
    response: dict = {"message": RESET_GENERIC_MESSAGE}
    async with async_session() as db:
        user = await _find_user_by_email(db, email)
        if not user or not user.password_hash:
            return response
        if not (await load_account_state(db, user.id, use_cache=False)).is_active:
            return response
        now = _utcnow()
        cap = int(getattr(settings, "password_reset_max_per_hour", 3) or 3)
        recent = (
            await db.execute(
                select(func.count(PasswordResetToken.id)).where(
                    PasswordResetToken.user_id == user.id, PasswordResetToken.created_at > now - timedelta(hours=1)
                )
            )
        ).scalar() or 0
        if int(recent) >= cap:
            logger.info("[AUTH] Password reset cap reached for user_id=%s", user.id)
            return response

        # Only the newest link is valid.
        await db.execute(
            update(PasswordResetToken)
            .where(PasswordResetToken.user_id == user.id, PasswordResetToken.used_at.is_(None))
            .values(used_at=now)
        )
        raw_token = secrets.token_urlsafe(32)
        minutes = int(getattr(settings, "password_reset_token_minutes", 30) or 30)
        db.add(
            PasswordResetToken(
                user_id=user.id,
                token_hash=_token_hash(raw_token),
                expires_at=now + timedelta(minutes=minutes),
                created_at=now,
                request_ip=ip,
                user_agent=(request.headers.get("user-agent") or "")[:512],
            )
        )
        await db.commit()
        reset_link = f"{_email_link_base_url()}/auth/reset-password?token={raw_token}"
        sent = False
        try:
            from app.services.email_service import send_password_reset_link_email

            sent = await send_password_reset_link_email(email, reset_link, minutes)
        except Exception as exc:
            logger.warning("[AUTH] Password reset email failed: %s", type(exc).__name__)
        if not sent and _dev_secret_delivery_enabled():
            response["dev_reset_link"] = reset_link
    return response


@router.post("/reset-password")
async def reset_password(body: ResetPasswordRequest, request: Request):
    await rate_limit.enforce(rate_limit.RESET_CONFIRM_PER_IP, _client_ip(request))
    raw_token = (body.token or "").strip()
    new_password = body.new_password or ""
    if not raw_token:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=INVALID_RESET_TOKEN)

    async with async_session() as db:
        now = _utcnow()
        token_hash = _token_hash(raw_token)
        pending = (
            await db.execute(
                select(PasswordResetToken.user_id).where(
                    PasswordResetToken.token_hash == token_hash,
                    PasswordResetToken.used_at.is_(None),
                    PasswordResetToken.expires_at > now,
                )
            )
        ).scalar_one_or_none()
        if pending is None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=INVALID_RESET_TOKEN)
        user = (await db.execute(select(User).where(User.id == pending))).scalar_one_or_none()
        if not user:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=INVALID_RESET_TOKEN)
        # Validate before consuming so a weak password does not burn the link.
        validate_new_password(new_password, email=user.email)

        consumed = (
            await db.execute(
                update(PasswordResetToken)
                .where(
                    PasswordResetToken.token_hash == token_hash,
                    PasswordResetToken.used_at.is_(None),
                    PasswordResetToken.expires_at > now,
                )
                .values(used_at=now)
                .returning(PasswordResetToken.user_id)
            )
        ).first()
        if consumed is None or consumed[0] != user.id:
            await db.rollback()
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=INVALID_RESET_TOKEN)

        user.password_hash = hash_password(new_password)
        user.failed_login_count = 0
        # Following the emailed link proves control of the address.
        user.email_verified = True
        if user.auth_provider == "google":
            user.auth_provider = "local_google"
        await db.execute(
            update(PasswordResetToken)
            .where(PasswordResetToken.user_id == user.id, PasswordResetToken.used_at.is_(None))
            .values(used_at=now)
        )
        await revoke_user_sessions(db, user.id)  # sign out every device
        await db.commit()
        await rate_limit.clear(rate_limit.LOGIN_PER_ACCOUNT, _normalize_email(user.email))
        return {"message": "Password reset successful. You can now log in with your new password."}


# ============= DEV-ONLY DEBUG ENDPOINTS =============

def _debug_auth_endpoints_enabled() -> bool:
    """Unauthenticated debug endpoints fail closed: they require a local development
    environment AND an explicit opt-in flag."""
    env_value = str(getattr(settings, "env", "") or "").strip().lower()
    opted_in = os.getenv("ENABLE_DEBUG_AUTH_ENDPOINTS", "").strip().lower() == "true"
    return opted_in and env_value in {"development", "dev", "local"} and not settings.is_production


@router.get("/debug/db")
async def debug_database():
    if not _debug_auth_endpoints_enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Endpoint not found")
    async with async_session() as db:
        result = await db.execute(text("SELECT current_database()"))
        current_db = result.scalar_one_or_none()
        result = await db.execute(text("SELECT COUNT(*) FROM users"))
        user_count = result.scalar_one_or_none()
        result = await db.execute(text("""
            SELECT column_name, data_type, is_nullable
            FROM information_schema.columns
            WHERE table_name='users'
            ORDER BY ordinal_position
        """))
        schema_info = result.fetchall()
        return {
            "environment": settings.env,
            "database": {"name": current_db, "host": settings.database_host, "port": settings.database_port, "url": settings.masked_database_url},
            "users_table": {"total_count": user_count, "schema": [{"column": r[0], "type": r[1], "nullable": r[2]} for r in schema_info]},
        }


@router.post("/debug/reset-password")
async def debug_reset_password(body: dict):
    if not _debug_auth_endpoints_enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Endpoint not found")
    email = _normalize_email(body.get("email"))
    new_password = body.get("new_password") or ""
    if not email:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Email is required")
    validate_new_password(new_password, email=email)
    async with async_session() as db:
        user = await _find_user_by_email(db, email)
        if not user:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
        user.password_hash = hash_password(new_password)
        await revoke_user_sessions(db, user.id)
        await db.commit()
        return {"success": True, "message": "Password reset successful", "note": "Development-only endpoint"}
