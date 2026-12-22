"""
Security and Authentication Utilities for VisionRAG.

Handles:
- Argon2id password hashing (with legacy bcrypt verification for existing users).
- Password-strength validation.
- Restricted, signed JSON Web Tokens (HS256) with issuer/audience/expiry checks.
- Secure opaque session and OAuth state token helpers.
"""

import datetime
import secrets
from functools import lru_cache
from typing import Any, Dict, List, Optional, Tuple

import bcrypt
import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from app.config import settings

ALGORITHM = "HS256"
DEFAULT_EXPIRE_HOURS = settings.SESSION_EXPIRE_HOURS or 72

# Argon2id with OWASP-reasonable parameters.
_ph = PasswordHasher(
    time_cost=3,
    memory_cost=65536,
    parallelism=4,
    hash_len=32,
    salt_len=16,
)

COMMON_PASSWORDS = {
    "password", "password1", "password123", "12345678", "123456789", "qwerty123",
    "letmein123", "welcome123", "admin123", "visionrag", "visionrag2026",
    "changeme", "iloveyou", "abc12345", "passw0rd", "p@ssword",
}


def hash_password(password: str) -> str:
    """Hash a password using Argon2id. Never use reversible encryption."""
    if not isinstance(password, str) or not password:
        raise ValueError("Password is required.")
    return _ph.hash(password)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify a password against an Argon2id or legacy bcrypt hash."""
    if not plain_password or not hashed_password:
        return False
    if hashed_password.startswith("!"):
        # OAuth-only account with no usable password.
        return False
    try:
        if hashed_password.startswith(("$2a$", "$2b$", "$2y$")):
            return bcrypt.checkpw(plain_password.encode("utf-8"), hashed_password.encode("utf-8"))
        return _ph.verify(hashed_password, plain_password)
    except (VerifyMismatchError, VerificationError, InvalidHashError, ValueError):
        return False
    except Exception:
        return False


def password_needs_rehash(hashed_password: str) -> bool:
    if not hashed_password or hashed_password.startswith(("!", "$2a$", "$2b$", "$2y$")):
        return True
    try:
        return _ph.check_needs_rehash(hashed_password)
    except Exception:
        return False


@lru_cache(maxsize=1)
def _dummy_hash() -> str:
    return _ph.hash("VisionRAG-dummy-password-for-timing-only!")


def perform_dummy_password_check(plain_password: str) -> None:
    """Equalize timing for unknown accounts to reduce email enumeration."""
    try:
        _ph.verify(_dummy_hash(), plain_password or "x")
    except Exception:
        pass


def validate_password_strength(password: str) -> Tuple[bool, List[str]]:
    """Return (is_valid, list_of_messages) for a proposed password."""
    problems: List[str] = []
    if not isinstance(password, str):
        return False, ["Password must be a string."]
    if len(password) < 10:
        problems.append("Password must be at least 10 characters long.")
    if len(password) > 256:
        problems.append("Password must be at most 256 characters long.")
    if not any(ch.islower() for ch in password):
        problems.append("Password must contain at least one lowercase letter.")
    if not any(ch.isupper() for ch in password):
        problems.append("Password must contain at least one uppercase letter.")
    if not any(ch.isdigit() for ch in password):
        problems.append("Password must contain at least one digit.")
    if not any(not ch.isalnum() for ch in password):
        problems.append("Password must contain at least one symbol.")
    if password.lower() in COMMON_PASSWORDS:
        problems.append("Password is too common. Choose a less predictable password.")
    if len(set(password)) < 5:
        problems.append("Password must use more distinct characters.")
    return len(problems) == 0, problems


def generate_session_token() -> str:
    """Generate a secure random opaque token (URL-safe)."""
    return secrets.token_urlsafe(32)


def _now_utc() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def create_access_token(
    payload: Dict[str, Any],
    expires_delta: Optional[datetime.timedelta] = None,
) -> str:
    """Create a signed short-lived JWT access token."""
    now = _now_utc()
    expire = now + (expires_delta or datetime.timedelta(minutes=settings.ACCESS_TOKEN_MINUTES))
    to_encode = dict(payload)
    to_encode.update(
        {
            "iss": settings.JWT_ISSUER,
            "aud": settings.JWT_AUDIENCE,
            "iat": now,
            "nbf": now,
            "exp": expire,
            "type": "access",
            "jti": secrets.token_urlsafe(16),
        }
    )
    return jwt.encode(to_encode, settings.SECRET_KEY, algorithm=ALGORITHM)


def decode_access_token(token: str) -> Optional[Dict[str, Any]]:
    """Decode and strictly validate an access token. Returns None when invalid."""
    if not token or not isinstance(token, str):
        return None
    try:
        decoded = jwt.decode(
            token,
            settings.SECRET_KEY,
            algorithms=[ALGORITHM],
            audience=settings.JWT_AUDIENCE,
            issuer=settings.JWT_ISSUER,
            options={
                "require": ["exp", "iat", "iss", "aud", "sub"],
                "verify_signature": True,
                "verify_exp": True,
                "verify_iat": True,
                "verify_iss": True,
                "verify_aud": True,
            },
        )
        if decoded.get("type") != "access":
            return None
        return decoded
    except jwt.PyJWTError:
        return None
    except Exception:
        return None


def create_oauth_state_token(payload: Dict[str, Any], minutes: int = 10) -> str:
    """Create a short-lived signed token for OAuth state/nonce/PKCE data."""
    now = _now_utc()
    to_encode = dict(payload)
    to_encode.update(
        {
            "iss": settings.JWT_ISSUER,
            "aud": f"{settings.JWT_AUDIENCE}:oauth",
            "iat": now,
            "exp": now + datetime.timedelta(minutes=minutes),
            "type": "oauth_state",
            "jti": secrets.token_urlsafe(16),
        }
    )
    return jwt.encode(to_encode, settings.SECRET_KEY, algorithm=ALGORITHM)


def decode_oauth_state_token(token: str) -> Optional[Dict[str, Any]]:
    if not token:
        return None
    try:
        decoded = jwt.decode(
            token,
            settings.SECRET_KEY,
            algorithms=[ALGORITHM],
            audience=f"{settings.JWT_AUDIENCE}:oauth",
            issuer=settings.JWT_ISSUER,
            options={"require": ["exp", "iat", "iss", "aud"], "verify_signature": True},
        )
        if decoded.get("type") != "oauth_state":
            return None
        return decoded
    except Exception:
        return None
