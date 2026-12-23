"""
Cloudflare Turnstile server-side verification.

The secret key stays on the backend only. Tokens are verified through
Cloudflare's siteverify API and rejected when invalid, expired, reused, or
mismatched for hostname/action.
"""

import threading
import time
from typing import Optional, Tuple

import httpx

from app.config import settings

_seen_tokens = {}
_seen_lock = threading.Lock()


def _is_bypass_allowed() -> bool:
    # Production never honors a bypass, even if an environment variable is set.
    return (not settings.is_production) and settings.is_testing and settings.TURNSTILE_TEST_BYPASS


def verify_turnstile_token(
    token: Optional[str],
    remote_ip: Optional[str] = None,
    expected_action: Optional[str] = None,
    expected_hostname: Optional[str] = None,
) -> Tuple[bool, Optional[str]]:
    """Verify a Turnstile token. Returns (ok, error_code)."""
    if not settings.TURNSTILE_ENABLED:
        return True, None
    if _is_bypass_allowed():
        return True, None
    if not settings.TURNSTILE_SECRET_KEY or not settings.TURNSTILE_SITE_KEY:
        return False, "turnstile_not_configured"
    if not token or not isinstance(token, str) or len(token) > 4096:
        return False, "missing_token"

    # Reject token reuse within its validity window (in-memory per process).
    now = time.monotonic()
    with _seen_lock:
        expired = [t for t, exp in _seen_tokens.items() if exp <= now]
        for t in expired:
            _seen_tokens.pop(t, None)
        if token in _seen_tokens:
            return False, "token_reused"
        _seen_tokens[token] = now + 300

    form = {"secret": settings.TURNSTILE_SECRET_KEY, "response": token}
    if remote_ip:
        form["remoteip"] = remote_ip
    try:
        response = httpx.post(settings.TURNSTILE_VERIFY_URL, data=form, timeout=8.0)
        payload = response.json()
    except Exception:
        return False, "verification_unavailable"

    if not payload.get("success"):
        return False, "verification_failed"

    hostname = expected_hostname or settings.TURNSTILE_EXPECTED_HOSTNAME
    if hostname and payload.get("hostname") and payload.get("hostname") != hostname:
        return False, "hostname_mismatch"

    if expected_action and payload.get("action") and payload.get("action") != expected_action:
        return False, "action_mismatch"

    return True, None


def clear_seen_tokens() -> None:
    with _seen_lock:
        _seen_tokens.clear()
