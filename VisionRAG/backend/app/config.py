"""
VisionRAG Configuration Settings
Supports PostgreSQL configuration with intelligent local SQLite fallback.

Security:
- No hardcoded production secrets.
- Environment-aware validation (development / testing / production).
- Production refuses to start when required security credentials are missing or weak.
"""

import base64
import logging
import os
import secrets
from typing import List, Optional
from pydantic_settings import BaseSettings
from dotenv import load_dotenv

# Load .env from backend directory as well as cwd
env_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".env"))
if os.path.exists(env_path):
    load_dotenv(env_path)
load_dotenv()

logger = logging.getLogger("visionrag.config")


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_list(name: str, default: str = "") -> List[str]:
    raw = os.getenv(name, default)
    return [item.strip() for item in raw.split(",") if item.strip()]


# Known weak / leaked values that must never be accepted in production.
WEAK_SECRET_VALUES = {
    "",
    "visionrag_secure_multimodal_key_2026",
    "secret",
    "changeme",
    "change-me",
    "password",
    "jwt-secret",
    "your-secret-key",
    "development",
    "test",
    "123456",
}


class Settings(BaseSettings):
    APP_NAME: str = "VisionRAG Multimodal Agentic AI"
    APP_VERSION: str = "1.0.0"

    # Runtime environment: development | testing | production
    ENVIRONMENT: str = os.getenv("ENVIRONMENT", "development").strip().lower()
    DEBUG: bool = _env_bool("DEBUG", default=os.getenv("ENVIRONMENT", "development").lower() != "production")
    PRODUCTION_APP_URL: str = os.getenv("PRODUCTION_APP_URL", "http://localhost:5173")
    ALLOWED_ORIGINS: List[str] = _env_list(
        "ALLOWED_ORIGINS",
        "http://localhost:5173,http://localhost:3000,http://127.0.0.1:5173",
    )

    # Primary Relational Database (PostgreSQL)
    POSTGRES_USER: str = os.getenv("POSTGRES_USER", "postgres")
    POSTGRES_PASSWORD: str = os.getenv("POSTGRES_PASSWORD", "")
    POSTGRES_HOST: str = os.getenv("POSTGRES_HOST", "localhost")
    POSTGRES_PORT: int = int(os.getenv("POSTGRES_PORT", "5432"))
    POSTGRES_DB: str = os.getenv("POSTGRES_DB", "visionrag")
    DATABASE_URL: Optional[str] = os.getenv("DATABASE_URL", None)
    DATABASE_REQUIRE_TLS: bool = _env_bool("DATABASE_REQUIRE_TLS", default=False)

    # Separate Simple DB for Logging & Audit Progress
    LOG_DB_FILENAME: str = "visionrag_logs.db"

    # File Storage
    UPLOAD_DIR_NAME: str = "uploads"
    MAX_UPLOAD_BYTES: int = int(os.getenv("MAX_UPLOAD_BYTES", str(25 * 1024 * 1024)))
    MAX_REQUEST_BYTES: int = int(os.getenv("MAX_REQUEST_BYTES", str(30 * 1024 * 1024)))

    # ------------------------------------------------------------------
    # Security / JWT
    # ------------------------------------------------------------------
    # Never ship a predictable default. Development/testing get an ephemeral
    # random secret when the variable is missing; production refuses to start.
    SECRET_KEY: str = os.getenv("SECRET_KEY", "").strip()
    JWT_ISSUER: str = os.getenv("JWT_ISSUER", "visionrag")
    JWT_AUDIENCE: str = os.getenv("JWT_AUDIENCE", "visionrag-api")
    ACCESS_TOKEN_MINUTES: int = int(os.getenv("ACCESS_TOKEN_MINUTES", "15"))
    REFRESH_TOKEN_DAYS: int = int(os.getenv("REFRESH_TOKEN_DAYS", "30"))
    SESSION_EXPIRE_HOURS: int = int(os.getenv("SESSION_EXPIRE_HOURS", "72"))
    EMAIL_TOKEN_MINUTES: int = int(os.getenv("EMAIL_TOKEN_MINUTES", "60"))
    RESET_TOKEN_MINUTES: int = int(os.getenv("RESET_TOKEN_MINUTES", "30"))

    # Field-level encryption keys (AES-256-GCM). Base64-encoded 32-byte keys.
    # FIELD_ENCRYPTION_KEY is the active key. FIELD_ENCRYPTION_KEYS_PREVIOUS
    # is a comma-separated list of retired keys kept for rotation/decryption.
    FIELD_ENCRYPTION_KEY: str = os.getenv("FIELD_ENCRYPTION_KEY", "").strip()
    FIELD_ENCRYPTION_KEYS_PREVIOUS: List[str] = _env_list("FIELD_ENCRYPTION_KEYS_PREVIOUS", "")

    # Cookies
    COOKIE_SECURE: bool = _env_bool("COOKIE_SECURE", default=os.getenv("ENVIRONMENT", "development").lower() == "production")
    COOKIE_SAMESITE: str = os.getenv("COOKIE_SAMESITE", "strict")
    COOKIE_DOMAIN: Optional[str] = os.getenv("COOKIE_DOMAIN") or None

    REQUIRE_EMAIL_VERIFICATION_TO_LOGIN: bool = _env_bool("REQUIRE_EMAIL_VERIFICATION_TO_LOGIN", default=False)

    # ------------------------------------------------------------------
    # Brute-force / rate limiting
    # ------------------------------------------------------------------
    MAX_LOGIN_ATTEMPTS: int = int(os.getenv("MAX_LOGIN_ATTEMPTS", "5"))
    LOGIN_LOCKOUT_MINUTES: int = int(os.getenv("LOGIN_LOCKOUT_MINUTES", "15"))
    AUTH_RATE_LIMIT_PER_MINUTE: int = int(os.getenv("AUTH_RATE_LIMIT_PER_MINUTE", "20"))
    GENERAL_RATE_LIMIT_PER_MINUTE: int = int(os.getenv("GENERAL_RATE_LIMIT_PER_MINUTE", "300"))

    # ------------------------------------------------------------------
    # Google OAuth / OpenID Connect
    # ------------------------------------------------------------------
    GOOGLE_CLIENT_ID: str = os.getenv("GOOGLE_CLIENT_ID", "").strip()
    GOOGLE_CLIENT_SECRET: str = os.getenv("GOOGLE_CLIENT_SECRET", "").strip()
    GOOGLE_REDIRECT_URI: str = os.getenv("GOOGLE_REDIRECT_URI", "").strip()
    GOOGLE_ISSUER: str = "https://accounts.google.com"
    GOOGLE_JWKS_URL: str = os.getenv("GOOGLE_JWKS_URL", "https://www.googleapis.com/oauth2/v3/certs")
    GOOGLE_AUTH_URL: str = "https://accounts.google.com/o/oauth2/v2/auth"
    GOOGLE_TOKEN_URL: str = "https://oauth2.googleapis.com/token"

    # ------------------------------------------------------------------
    # Apple Sign In / OpenID Connect
    # ------------------------------------------------------------------
    APPLE_CLIENT_ID: str = os.getenv("APPLE_CLIENT_ID", "").strip()
    APPLE_TEAM_ID: str = os.getenv("APPLE_TEAM_ID", "").strip()
    APPLE_KEY_ID: str = os.getenv("APPLE_KEY_ID", "").strip()
    APPLE_PRIVATE_KEY: str = os.getenv("APPLE_PRIVATE_KEY", "").strip()
    APPLE_PRIVATE_KEY_PATH: str = os.getenv("APPLE_PRIVATE_KEY_PATH", "").strip()
    APPLE_REDIRECT_URI: str = os.getenv("APPLE_REDIRECT_URI", "").strip()
    APPLE_ISSUER: str = "https://appleid.apple.com"
    APPLE_JWKS_URL: str = os.getenv("APPLE_JWKS_URL", "https://appleid.apple.com/auth/keys")
    APPLE_AUTH_URL: str = "https://appleid.apple.com/auth/authorize"
    APPLE_TOKEN_URL: str = "https://appleid.apple.com/auth/token"

    # ------------------------------------------------------------------
    # Cloudflare Turnstile
    # ------------------------------------------------------------------
    TURNSTILE_SITE_KEY: str = os.getenv("TURNSTILE_SITE_KEY", "").strip()
    TURNSTILE_SECRET_KEY: str = os.getenv("TURNSTILE_SECRET_KEY", "").strip()
    TURNSTILE_ENABLED: bool = _env_bool(
        "TURNSTILE_ENABLED", default=os.getenv("ENVIRONMENT", "development").lower() == "production"
    )
    # Never honored in production. Used only for isolated non-production tests.
    TURNSTILE_TEST_BYPASS: bool = _env_bool("TURNSTILE_TEST_BYPASS", default=False)
    TURNSTILE_VERIFY_URL: str = os.getenv(
        "TURNSTILE_VERIFY_URL", "https://challenges.cloudflare.com/turnstile/v0/siteverify"
    )
    TURNSTILE_EXPECTED_HOSTNAME: str = os.getenv("TURNSTILE_EXPECTED_HOSTNAME", "").strip()

    # ------------------------------------------------------------------
    # Email provider (verification / password reset)
    # ------------------------------------------------------------------
    SMTP_HOST: str = os.getenv("SMTP_HOST", "").strip()
    SMTP_PORT: int = int(os.getenv("SMTP_PORT", "587"))
    SMTP_USERNAME: str = os.getenv("SMTP_USERNAME", "").strip()
    SMTP_PASSWORD: str = os.getenv("SMTP_PASSWORD", "").strip()
    SMTP_USE_TLS: bool = _env_bool("SMTP_USE_TLS", default=True)
    EMAIL_FROM: str = os.getenv("EMAIL_FROM", "no-reply@visionrag.local").strip()

    # Gemini API Key (optional; never required at startup)
    GEMINI_API_KEY: Optional[str] = os.getenv("GEMINI_API_KEY", "")
    TRANSCRIPTION_PROVIDERS: str = os.getenv("TRANSCRIPTION_PROVIDERS", "gemini,whisper").strip().lower()
    WHISPER_MODEL: str = os.getenv("WHISPER_MODEL", "openai/whisper-tiny").strip()
    ENABLE_HEAVY_TRANSFORMERS: bool = _env_bool("ENABLE_HEAVY_TRANSFORMERS", default=False)
    AUDIO_MAX_BYTES: int = int(os.getenv("AUDIO_MAX_BYTES", str(25 * 1024 * 1024)))
    AUDIO_MAX_DURATION_SECONDS: float = float(os.getenv("AUDIO_MAX_DURATION_SECONDS", "300"))
    TRANSCRIPTION_TIMEOUT_SECONDS: float = float(os.getenv("TRANSCRIPTION_TIMEOUT_SECONDS", "30"))

    # Redis cache (optional shared cache; an in-memory fallback is used when down)
    REDIS_HOST: str = os.getenv("REDIS_HOST", "localhost")
    REDIS_PORT: int = int(os.getenv("REDIS_PORT", "6379"))
    REDIS_DB: int = int(os.getenv("REDIS_DB", "0"))
    REDIS_PASSWORD: Optional[str] = os.getenv("REDIS_PASSWORD", None)
    REDIS_SSL: bool = os.getenv("REDIS_SSL", "false").lower() in ("1", "true", "yes")
    REDIS_TTL_SECONDS: int = int(os.getenv("REDIS_TTL_SECONDS", "3600"))
    REDIS_ALLOW_FLUSH: bool = os.getenv("REDIS_ALLOW_FLUSH", "false").lower() in ("1", "true", "yes")

    # ChromaDB vector store
    CHROMADB_HOST: str = os.getenv("CHROMADB_HOST", "127.0.0.1")
    CHROMADB_PORT: int = int(os.getenv("CHROMADB_PORT", "8001"))
    CHROMADB_PERSIST_DIR: Optional[str] = os.getenv("CHROMADB_PERSIST_DIR", None)
    CHROMADB_COLLECTION: str = os.getenv("CHROMADB_COLLECTION", "ethiopia_multimodal_knowledge")

    # Semantic cache similarity threshold (cosine similarity, 0..1)
    SEMANTIC_CACHE_THRESHOLD: float = float(os.getenv("SEMANTIC_CACHE_THRESHOLD", "0.78"))

    # Hybrid retrieval (BM25 sparse + dense vectors + reciprocal-rank fusion)
    # BM25 k1 controls term-frequency saturation; b controls length normalization.
    BM25_K1: float = float(os.getenv("BM25_K1", "1.2"))
    BM25_B: float = float(os.getenv("BM25_B", "0.75"))
    RRF_K: int = int(os.getenv("RRF_K", "60"))
    RETRIEVAL_CANDIDATE_MULTIPLIER: int = int(os.getenv("RETRIEVAL_CANDIDATE_MULTIPLIER", "4"))
    RETRIEVAL_MAX_CANDIDATES: int = int(os.getenv("RETRIEVAL_MAX_CANDIDATES", "100"))
    RETRIEVAL_CACHE_TTL_SECONDS: int = int(os.getenv("RETRIEVAL_CACHE_TTL_SECONDS", "1800"))

    @property
    def is_production(self) -> bool:
        return self.ENVIRONMENT == "production"

    @property
    def is_testing(self) -> bool:
        return self.ENVIRONMENT in ("test", "testing")

    @property
    def postgres_connection_string(self) -> str:
        if self.DATABASE_URL:
            return self.DATABASE_URL
        return f"postgresql+psycopg://{self.POSTGRES_USER}:{self.POSTGRES_PASSWORD}@{self.POSTGRES_HOST}:{self.POSTGRES_PORT}/{self.POSTGRES_DB}"

    @property
    def frontend_redirect_url(self) -> str:
        # First allowed origin is the canonical frontend URL.
        if self.ALLOWED_ORIGINS:
            return self.ALLOWED_ORIGINS[0].rstrip("/")
        return self.PRODUCTION_APP_URL.rstrip("/")

    def ensure_runtime_secrets(self) -> None:
        """Generate ephemeral random secrets in non-production when missing.

        Production must supply its own secrets and is validated separately.
        """
        if not self.SECRET_KEY:
            if self.is_production:
                return  # validation will fail
            self.SECRET_KEY = secrets.token_urlsafe(48)
            logger.warning(
                "SECRET_KEY is not set. Generated an ephemeral random development key. "
                "Tokens will become invalid after restart."
            )
        if not self.FIELD_ENCRYPTION_KEY:
            if self.is_production:
                return  # validation will fail
            self.FIELD_ENCRYPTION_KEY = base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")

    def validate_security_settings(self) -> None:
        """Validate security configuration. Raises RuntimeError in production."""
        errors: List[str] = []
        warnings: List[str] = []

        secret = (self.SECRET_KEY or "").strip()
        if not secret:
            errors.append("SECRET_KEY is required and must not be empty.")
        else:
            if secret.lower() in WEAK_SECRET_VALUES or len(secret) < 32:
                errors.append("SECRET_KEY must be at least 32 characters and must not use a known weak/default value.")

        if self.is_production:
            key_raw = (self.FIELD_ENCRYPTION_KEY or "").strip()
            if not key_raw:
                errors.append("FIELD_ENCRYPTION_KEY is required in production (base64 32-byte AES-256 key).")
            else:
                try:
                    if len(base64.urlsafe_b64decode(key_raw.encode("ascii") + b"===")) < 32:
                        errors.append("FIELD_ENCRYPTION_KEY must decode to at least 32 bytes.")
                except Exception:
                    errors.append("FIELD_ENCRYPTION_KEY is not valid base64.")

            if any(origin.strip() == "*" for origin in self.ALLOWED_ORIGINS):
                errors.append("ALLOWED_ORIGINS must not contain '*' in production.")
            for origin in self.ALLOWED_ORIGINS:
                if not origin.lower().startswith("https://"):
                    errors.append("ALLOWED_ORIGINS must use https:// in production.")
            if not self.COOKIE_SECURE:
                errors.append("COOKIE_SECURE must be true in production.")
            if self.DEBUG:
                errors.append("DEBUG must be false in production.")
            if not self.TURNSTILE_ENABLED or not self.TURNSTILE_SITE_KEY or not self.TURNSTILE_SECRET_KEY:
                errors.append("Cloudflare Turnstile keys and TURNSTILE_ENABLED=true are required in production.")
            if self.TURNSTILE_TEST_BYPASS:
                errors.append("TURNSTILE_TEST_BYPASS must not be enabled in production.")
            if not self.SMTP_HOST:
                errors.append("SMTP_HOST (email provider) is required in production.")
            if not self.POSTGRES_PASSWORD and not self.DATABASE_URL:
                errors.append("Secure database credentials are required in production.")
            if not self.POSTGRES_PASSWORD and self.POSTGRES_USER:
                warnings.append("POSTGRES_PASSWORD is empty; ensure DATABASE_URL contains secure credentials.")
            if not self.PRODUCTION_APP_URL.lower().startswith("https://"):
                errors.append("PRODUCTION_APP_URL must use https:// in production.")
        else:
            # Non-production: still reject explicit weak values for clarity.
            if secret and secret.lower() in WEAK_SECRET_VALUES:
                errors.append("SECRET_KEY uses a known weak/default value. Use a strong random value.")

        for message in warnings:
            logger.warning(message)

        if errors:
            raise RuntimeError("Insecure security configuration: " + " ".join(errors))

        if self.is_production:
            # Keep production logs free of secret values.
            logger.info("Security configuration validated for production.")


settings = Settings()
# Non-production convenience only. Production must set SECRET_KEY explicitly.
settings.ensure_runtime_secrets()
