"""
OAuth 2.0 / OpenID Connect helpers for Google and Apple.

Network calls are isolated behind small functions so tests can mock them.
Redirect URIs are always taken from configuration and never from request data.
"""

import base64
import datetime
import hashlib
import time
from typing import Any, Dict, Optional, Tuple

import httpx
import jwt

from app.config import settings
from app.security.crypto import generate_token, hash_token

JWKS_CACHE: Dict[str, tuple] = {}  # url -> (expires_at_monotonic, payload)


class OAuthError(Exception):
    pass


def _pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def generate_pkce() -> Tuple[str, str]:
    verifier = generate_token(48)
    return verifier, _pkce_challenge(verifier)


def _fetch_jwks(url: str) -> Dict[str, Any]:
    now = time.monotonic()
    cached = JWKS_CACHE.get(url)
    if cached and cached[0] > now:
        return cached[1]
    try:
        response = httpx.get(url, timeout=10.0)
        response.raise_for_status()
        payload = response.json()
    except Exception as exc:
        raise OAuthError(f"Unable to fetch signing keys: {exc}") from exc
    JWKS_CACHE[url] = (now + 300, payload)
    return payload


def clear_jwks_cache() -> None:
    JWKS_CACHE.clear()


def _verify_id_token(
    id_token: str,
    jwks_url: str,
    issuer: str,
    audience: str,
    nonce: Optional[str] = None,
    require_email_verified: bool = False,
) -> Dict[str, Any]:
    if not id_token or not audience:
        raise OAuthError("Missing identity token or audience configuration.")
    try:
        jwks = _fetch_jwks(jwks_url)
        signing_key = jwt.PyJWKClient.__new__(jwt.PyJWKClient)
        # Use PyJWT's JWK set directly.
        jwk_set = jwt.PyJWKSet.from_dict(jwks)
        header = jwt.get_unverified_header(id_token)
        kid = header.get("kid")
        key = None
        for item in jwk_set.keys:
            if kid is None or item.key_id == kid:
                key = item
                break
        if key is None:
            raise OAuthError("No matching signing key found.")
        claims = jwt.decode(
            id_token,
            key.key,
            algorithms=["RS256"],
            audience=audience,
            issuer=issuer,
            options={"require": ["exp", "iat", "iss", "aud", "sub"], "verify_signature": True},
        )
    except jwt.PyJWTError as exc:
        raise OAuthError(f"Identity token verification failed: {exc}") from exc
    except Exception as exc:
        raise OAuthError(f"Identity token verification failed: {exc}") from exc

    if nonce and claims.get("nonce") != nonce:
        raise OAuthError("Nonce mismatch.")
    if require_email_verified and not claims.get("email_verified", False):
        raise OAuthError("Provider did not verify the email address.")
    return claims


# ---------------- Google ----------------


def google_authorization_url(state: str, nonce: str, code_challenge: str) -> str:
    if not settings.GOOGLE_CLIENT_ID or not settings.GOOGLE_REDIRECT_URI:
        raise OAuthError("Google OAuth is not configured.")
    from urllib.parse import urlencode

    params = {
        "client_id": settings.GOOGLE_CLIENT_ID,
        "redirect_uri": settings.GOOGLE_REDIRECT_URI,
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "nonce": nonce,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "access_type": "offline",
        "prompt": "consent",
    }
    return f"{settings.GOOGLE_AUTH_URL}?{urlencode(params)}"


def google_exchange_code(code: str, code_verifier: str) -> Dict[str, Any]:
    if not settings.GOOGLE_CLIENT_ID or not settings.GOOGLE_CLIENT_SECRET or not settings.GOOGLE_REDIRECT_URI:
        raise OAuthError("Google OAuth is not configured.")
    data = {
        "code": code,
        "client_id": settings.GOOGLE_CLIENT_ID,
        "client_secret": settings.GOOGLE_CLIENT_SECRET,
        "redirect_uri": settings.GOOGLE_REDIRECT_URI,
        "grant_type": "authorization_code",
        "code_verifier": code_verifier,
    }
    try:
        response = httpx.post(settings.GOOGLE_TOKEN_URL, data=data, timeout=10.0)
        response.raise_for_status()
        return response.json()
    except Exception as exc:
        raise OAuthError(f"Google token exchange failed: {exc}") from exc


def google_verify_id_token(id_token: str, expected_nonce: Optional[str] = None) -> Dict[str, Any]:
    return _verify_id_token(
        id_token,
        settings.GOOGLE_JWKS_URL,
        settings.GOOGLE_ISSUER,
        settings.GOOGLE_CLIENT_ID,
        expected_nonce,
        require_email_verified=True,
    )


# ---------------- Apple ----------------


def apple_private_key() -> str:
    if settings.APPLE_PRIVATE_KEY:
        return settings.APPLE_PRIVATE_KEY.replace("\\n", "\n")
    if settings.APPLE_PRIVATE_KEY_PATH:
        with open(settings.APPLE_PRIVATE_KEY_PATH, "r", encoding="utf-8") as handle:
            return handle.read()
    raise OAuthError("Apple private key is not configured.")


def apple_client_secret() -> str:
    if not settings.APPLE_CLIENT_ID or not settings.APPLE_TEAM_ID or not settings.APPLE_KEY_ID:
        raise OAuthError("Apple Sign In is not configured.")
    now = datetime.datetime.now(datetime.timezone.utc)
    headers = {"kid": settings.APPLE_KEY_ID, "alg": "ES256"}
    payload = {
        "iss": settings.APPLE_TEAM_ID,
        "iat": now,
        "exp": now + datetime.timedelta(minutes=10),
        "aud": "https://appleid.apple.com",
        "sub": settings.APPLE_CLIENT_ID,
    }
    try:
        return jwt.encode(payload, apple_private_key(), algorithm="ES256", headers=headers)
    except Exception as exc:
        raise OAuthError(f"Unable to create Apple client secret: {exc}") from exc


def apple_authorization_url(state: str, nonce: str) -> str:
    if not settings.APPLE_CLIENT_ID or not settings.APPLE_REDIRECT_URI:
        raise OAuthError("Apple Sign In is not configured.")
    from urllib.parse import urlencode

    params = {
        "client_id": settings.APPLE_CLIENT_ID,
        "redirect_uri": settings.APPLE_REDIRECT_URI,
        "response_type": "code",
        "scope": "name email",
        "response_mode": "form_post",
        "state": state,
        "nonce": nonce,
    }
    return f"{settings.APPLE_AUTH_URL}?{urlencode(params)}"


def apple_exchange_code(code: str) -> Dict[str, Any]:
    if not settings.APPLE_CLIENT_ID or not settings.APPLE_REDIRECT_URI:
        raise OAuthError("Apple Sign In is not configured.")
    data = {
        "code": code,
        "client_id": settings.APPLE_CLIENT_ID,
        "client_secret": apple_client_secret(),
        "redirect_uri": settings.APPLE_REDIRECT_URI,
        "grant_type": "authorization_code",
    }
    try:
        response = httpx.post(settings.APPLE_TOKEN_URL, data=data, timeout=10.0)
        response.raise_for_status()
        return response.json()
    except Exception as exc:
        raise OAuthError(f"Apple token exchange failed: {exc}") from exc


def apple_verify_id_token(id_token: str, expected_nonce: Optional[str] = None) -> Dict[str, Any]:
    return _verify_id_token(
        id_token,
        settings.APPLE_JWKS_URL,
        settings.APPLE_ISSUER,
        settings.APPLE_CLIENT_ID,
        expected_nonce,
        require_email_verified=False,
    )
