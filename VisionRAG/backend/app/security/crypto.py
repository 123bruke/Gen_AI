"""
Cryptographic helpers for VisionRAG.

- AES-256-GCM authenticated encryption for sensitive fields.
- Key rotation support (active key + previous keys).
- Secure token generation and SHA-256 token hashing.
- Solves the SQLAlchemy encrypted column decorator used by user-facing models.
"""

import base64
import hashlib
import hmac
import os
import secrets
from typing import Optional

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy.types import Text, TypeDecorator

from app.config import settings

ENCRYPTION_PREFIX = "enc:v1:"
_NONCE_LENGTH = 12


def _decode_key(value: str) -> bytes:
    raw = value.strip().encode("ascii")
    padded = raw + b"=" * (-len(raw) % 4)
    key = base64.urlsafe_b64decode(padded)
    if len(key) < 32:
        raise ValueError("Encryption key must decode to 32 bytes")
    return key[:32]


def _derive_key_from_secret(secret: str) -> bytes:
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=b"visionrag-field-encryption-v1",
        info=b"aes-256-gcm",
    )
    return hkdf.derive(secret.encode("utf-8"))


def _get_keys() -> "list[bytes]":
    """Return active key first, then previous keys for rotation."""
    keys = []
    active = settings.FIELD_ENCRYPTION_KEY
    if active:
        keys.append(_decode_key(active))
    else:
        # Non-production fallback only (production validation requires a key).
        keys.append(_derive_key_from_secret(settings.SECRET_KEY))
    for previous in settings.FIELD_ENCRYPTION_KEYS_PREVIOUS:
        try:
            keys.append(_decode_key(previous))
        except Exception:
            continue
    return keys


def encrypt_text(plaintext: str) -> str:
    """Encrypt a string with AES-256-GCM. Returns a versioned prefixed token."""
    if plaintext is None:
        return plaintext
    key = _get_keys()[0]
    nonce = os.urandom(_NONCE_LENGTH)
    ciphertext = AESGCM(key).encrypt(nonce, str(plaintext).encode("utf-8"), None)
    payload = base64.urlsafe_b64encode(nonce + ciphertext).decode("ascii")
    return f"{ENCRYPTION_PREFIX}{payload}"


def decrypt_text(value: str) -> str:
    """Decrypt a value produced by encrypt_text.

    Plaintext legacy values without the encryption prefix are returned as-is
    so existing rows keep working after migration.
    """
    if value is None:
        return value
    if not isinstance(value, str) or not value.startswith(ENCRYPTION_PREFIX):
        return value
    payload = value[len(ENCRYPTION_PREFIX):]
    raw = base64.urlsafe_b64decode(payload.encode("ascii"))
    nonce, ciphertext = raw[:_NONCE_LENGTH], raw[_NONCE_LENGTH:]
    last_error: Optional[Exception] = None
    for key in _get_keys():
        try:
            return AESGCM(key).decrypt(nonce, ciphertext, None).decode("utf-8")
        except Exception as exc:  # wrong key or tampered data
            last_error = exc
            continue
    raise ValueError("Unable to decrypt value with configured keys") from last_error


def is_encrypted(value: Optional[str]) -> bool:
    return isinstance(value, str) and value.startswith(ENCRYPTION_PREFIX)


def generate_encryption_key() -> str:
    """Generate a new base64-encoded 32-byte AES-256 key for operators."""
    return base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")


def generate_token(nbytes: int = 32) -> str:
    """Generate a URL-safe random token."""
    return secrets.token_urlsafe(nbytes)


def hash_token(token: str) -> str:
    """Return a stable SHA-256 hex digest for a high-entropy token."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def constant_time_compare(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def key_fingerprint() -> str:
    """Non-secret key identifier for operational checks and rotation."""
    return hashlib.sha256(_get_keys()[0]).hexdigest()[:12]


class EncryptedString(TypeDecorator):
    """SQLAlchemy column that transparently stores AES-256-GCM ciphertext.

    Legacy plaintext rows are accepted on read and re-encrypted on next write.
    """

    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if is_encrypted(value):
            return value
        return encrypt_text(str(value))

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return decrypt_text(value)
