"""One password policy and one hashing routine for every place that sets a password.

Signup, password reset, change-password and admin-created accounts all call
``validate_new_password`` and ``hash_password``. Login uses ``verify_password`` only:
legacy passwords that predate the policy keep working.

bcrypt only reads the first 72 bytes of its input, so longer passwords are rejected
instead of being silently truncated (two different long passwords would otherwise match).
"""
from __future__ import annotations

import bcrypt
from fastapi import HTTPException, status

MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_BYTES = 72
BCRYPT_ROUNDS = 12

# Small deny-list of the most common choices that still satisfy the length/character rules.
_COMMON_PASSWORDS = frozenset({
    "password1", "password123", "passw0rd", "qwerty123", "abc12345", "abcd1234", "12345678a",
    "iloveyou1", "welcome1", "welcome123", "admin123", "admin1234", "letmein1", "trading123",
    "algoagentx1", "changeme1", "1q2w3e4r", "qwertyuiop1", "monkey123", "football1",
})


def password_policy_errors(password: str | None, *, email: str | None = None) -> list[str]:
    value = password or ""
    errors: list[str] = []
    if len(value) < MIN_PASSWORD_LENGTH:
        errors.append(f"Password must be at least {MIN_PASSWORD_LENGTH} characters")
    if len(value.encode("utf-8")) > MAX_PASSWORD_BYTES:
        errors.append(f"Password must be at most {MAX_PASSWORD_BYTES} bytes")
    if not any(ch.isalpha() for ch in value):
        errors.append("Password must contain at least one letter")
    if not any(ch.isdigit() for ch in value):
        errors.append("Password must contain at least one number")
    if value.strip() != value:
        errors.append("Password must not start or end with spaces")
    if value.lower() in _COMMON_PASSWORDS:
        errors.append("Password is too common")
    local_part = (email or "").split("@", 1)[0].strip().lower()
    if local_part and len(local_part) >= 4 and local_part in value.lower():
        errors.append("Password must not contain your email name")
    return errors


def validate_new_password(password: str | None, *, email: str | None = None) -> str:
    """Raise HTTP 400 with the first policy violation; return the password when valid."""
    errors = password_policy_errors(password, email=email)
    if errors:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=errors[0])
    return password or ""


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=BCRYPT_ROUNDS)).decode("utf-8")


def verify_password(password: str | None, stored_hash: str | None) -> bool:
    if not password or not stored_hash:
        return False
    try:
        return bcrypt.checkpw(password.encode("utf-8"), str(stored_hash).strip().encode("utf-8"))
    except Exception:
        return False


def needs_rehash(stored_hash: str | None) -> bool:
    """True for hashes weaker than the current cost (upgraded transparently at login)."""
    try:
        parts = str(stored_hash or "").split("$")
        return int(parts[2]) < BCRYPT_ROUNDS
    except Exception:
        return False
