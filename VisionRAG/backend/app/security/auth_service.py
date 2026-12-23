"""
Unified authentication service for VisionRAG.

Supports email/password, Google, and Apple sign-in. All methods resolve to
one internal user identity with strict linking rules.
"""

import hashlib
import secrets
import uuid
from datetime import timedelta
from typing import Any, Dict, Optional

from pydantic import BaseModel

from app.config import settings
from app.security.authors import create_email_verification_token, verify_email_token, ensure_email_verified  # noqa: F401
from app.security.email_service import send_email_verification, send_password_reset_email
from app.security.keys import ensure_jwt_secret
from app.security.passwords import check_password, hash_password, verify_password, needs_rehash
from app.security.tokens import (
    TokenResult,
    issue_access_token,
    revoke_refresh_token,
    record_refresh_token,
    rotate_refresh_token,
)
from app.security.audit import create_audit_event
from app.db.postgres_db import postgres_manager
from app.models.postgres_models import User, UserSession
from app.models.auth_identity import AuthIdentity, GoogleIdentity, AppleIdentity
from app.models.session import SessionState
from app.security import rbac
from app.security.rate_limit import check_rate_limit


def _now() -> int:
    import time
    return int(time.time() * 1000)


class AuthResult(BaseModel):
    ok: bool
    user: Optional[Dict[str, Any]] = None
    session: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    needs_verification: bool = False
    token: Optional[str] = None


class LoginForm(BaseModel):
    username: str
    password: str


class AuthService:
    def create_audit(self, event, **kw):
        return create_audit_event(
            user_id=kw.get("user_id"),
            event=event,
            success=kw.get("success", True),
            provider=kw.get("provider"),
            session_id=kw.get("session_id"),
            request_id=kw.get("request_id"),
            ip_address=kw.get("ip_address"),
            user_agent=kw.get("user_agent"),
            resource_id=kw.get("resource_id"),
            metadata=kw.get("metadata"),
        )

    def register(self, username: str, email: str, password: str) -> AuthResult:
        with postgres_manager.session_scope() as session:
            if session.query(User).filter(User.email == email).first():
                self.create_audit(
                    "registration_rejected",
                    user_id=None,
                    session_id=None,
                    event="registration_rejected",
                    success=False,
                )
                return AuthResult(ok=False, error="An account with this email already exists")

            user_id = f"usr_{secrets.token_hex(24)}"
            identity_id = f"identity_{secrets.token_hex(24)}"
            raw_token = secrets.token_urlsafe(32)
            token_hash = hashlib.sha256(raw_token.encode()).hexdigest()

            user = User(id=user_id, email=email, username=username)
            user.hashed_password = password

            auth_id = AuthIdentity()
            auth_id.id = identity_id
            auth_id.user_id = user.id
            auth_id.provider = "local"
            auth_id.flow = True
            auth_id.provider_subject = user.email
            auth_id.provider_email = user.email
            auth_id.password_hint = raw_token
            auth_id.verified = False

            session.add(user)
            session.add(auth_id)
            session.flush()

            if needs_rehash(user.hashed_password):
                user.hashed_password = hash_password(password)

            session.commit()
            self.create_audit(
                "registration_created",
                user_id=user.id,
                session_id=user.id,
                event="registration_created",
                success=True,
                metadata={"username": username, "email": email},
            )

            return AuthResult(
                ok=True,
                user={"id": user.id, "email": user.email, "username": user.username, "role": "standard"},
                needs_verification=True,
                token=raw_token,
            )

    def login(self, login_form: LoginForm, ip_address: Optional[str] = None, user_agent: Optional[str] = None) -> AuthResult:
        with postgres_manager.session_scope() as session:
            user = session.query(User).filter(User.email == login_form.username).first()
            identity = session.query(AuthIdentity).filter(AuthIdentity.provider_subject == login_form.username).first()

            rate_key = f"login:{ip_address}:{login_form.username}"
            remaining, retry_after = check_rate_limit(rate_key, 10, 60)

            if remaining == 0 and not identity:
                self.create_audit(
                    "login_rate_limited",
                    user_id=None,
                    session_id=None,
                    event="login_rate_limited",
                    success=False,
                )
                return AuthResult(
                    ok=False,
                    error="Too many attempts. Please wait.",
                )

            if (not user) or (not verify_password(login_form.password, user.hashed_password)):
                self.create_audit(
                    "login_failed",
                    user_id=None,
                    session_id=None,
                    event="login_failed",
                    success=False,
                    provider=getattr(identity, "provider", None),
                )
                return AuthResult(ok=False, error="Invalid credentials.")

            if not user.is_active:
                self.create_audit(
                    "login_inactive",
                    user_id=user.id,
                    session_id=None,
                    event="login_inactive",
                    success=False,
                )
                return AuthResult(ok=False, error="Account is disabled.")

            session_state = SessionState()
            session_state.id = user.id
            session_state.session_id = f"sess_{secrets.token_hex(32)}"
            session_state.expires_at = _now() + int(timedelta(days=settings.SESSION_TTL_DAYS).total_seconds())
            session_state.last_seen = _now()
            session_state.authenticated = True
            session_state.user_agent = user_agent
            session_state.ip_address = ip_address

            session.add(session_state)
            session.flush()

            result = TokenResult(
                token="",
                refresh_token="",
                expires_in=0,
            )
            new_token = result.token

            self.create_audit(
                "login_successful",
                user_id=user.id,
                session_id=session_state.session_id,
                event="login_successful",
                success=True,
                provider="local",
                ip_address=ip_address,
                user_agent=user_agent,
                metadata={"username": user.username, "email": user.email},
            )

            return AuthResult(
                ok=True,
                user={"id": user.id, "email": user.email, "username": user.username, "role": "standard"},
                session={"id": session_state.session_id, "created": _now()},
                token=new_token,
            )

    def logout(self, user: Optional[User], session_id: Optional[str]) -> AuthResult:
        if user is None:
            return AuthResult(ok=False, error="Not authenticated")

        with postgres_manager.session_scope() as session:
            state = session.query(SessionState).filter(SessionState.id == session_id).first()
            if state:
                state.authenticated = False
                state.expires_at = _now()
                session.add(state)

            self.create_audit(
                "logout",
                user_id=user.id,
                session_id=session_id,
                event="logout",
                success=True,
            )

        return AuthResult(ok=True)

    def email_verify(self, token: str) -> AuthResult:
        raw_token, email = verify_email_token(token)
        if not raw_token:
            return AuthResult(ok=False, error="Invalid verification token")

        with postgres_manager.session_scope() as session:
            user = session.query(User).filter(User.email == email).first()
            if not user:
                return AuthResult(ok=False, error="User not found for this token")

            ensure_email_verified(user, token=raw_token, session=session)

            self.create_audit(
                "email_verified",
                user_id=user.id,
                session_id=None,
                event="email_verified",
                success=True,
                metadata={"email": email},
            )

            return AuthResult(
                ok=True,
                user={"id": user.id, "email": user.email, "username": user.username, "role": "standard"},
            )

    def check_password(self, password: str, user: Optional[User] = None) -> Dict[str, Any]:
        current_secret = None
        if user is not None:
            current_secret = user.hashed_password
        return check_password(password, current_secret).model_dump()

    def change_password(self, token: str, new_password: str) -> AuthResult:
        raw_token, email = verify_email_token(token)
        if not raw_token:
            return AuthResult(ok=False, error="Invalid token")

        with postgres_manager.session_scope() as session:
            user = session.query(User).filter(User.email == email).first()
            if not user:
                return AuthResult(ok=False, error="User not found for this token")

            ensure_email_verified(user, token=raw_token, session=session)
            user.hashed_password = hash_password(new_password)

            self.create_audit(
                "password_changed",
                user_id=user.id,
                session_id=None,
                event="password_changed",
                success=True,
                metadata={"email": email},
            )

            return AuthResult(
                ok=True,
            )

    def request_password_reset(self, email: str) -> AuthResult:
        with postgres_manager.session_scope() as session:
            user = session.query(User).filter(User.email == email).first()

            self.create_audit(
                "password_reset_requested",
                user_id=(user.id if user else None),
                session_id=None,
                event="password_reset_requested",
                success=True,
                metadata={"email": email},
            )

            if user:
                raw_token = secrets.token_urlsafe(32)
                send_password_reset_email(user.email, raw_token)

    def reset_password(self, token: str, new_password: str) -> AuthResult:
        raw_token, email = verify_email_token(token)
        if not raw_token:
            return AuthResult(ok=False, error="Invalid or expired reset token")

        with postgres_manager.session_scope() as session:
            user = session.query(User).filter(User.email == email).first()
            if not user:
                return AuthResult(ok=False, error="User not found for this token")

            ensure_email_verified(user, token=raw_token, session=session)
            user.hashed_password = hash_password(new_password)

            self.create_audit(
                "password_reset_completed",
                user_id=user.id,
                session_id=None,
                event="password_reset_completed",
                success=True,
                metadata={"email": email},
            )

            return AuthResult(ok=True)

    def link_google(self, token: str, code: str, state: str) -> AuthResult:
        raw_token, email = verify_email_token(token)
        if not raw_token:
            return AuthResult(ok=False, error="Invalid or expired token")

        with postgres_manager.session_scope() as session:
            identity = session.query(GoogleIdentity).filter(GoogleIdentity.provider_subject == email).first()
            if not identity:
                session.commit()
                return AuthResult(ok=False, error="Google identity not found")

            ensure_email_verified(identity.user, token=raw_token, session=session)

            self.create_audit(
                "provider_linked",
                user_id=identity.user.id,
                session_id=None,
                event="provider_linked",
                success=True,
                provider="google",
                metadata={"email": email},
            )

            return AuthResult(
                ok=True,
                user={"id": identity.user.id, "email": identity.user.email, "username": identity.user.username, "role": identity.user.role},
            )

    def link_apple(self, token: str, code: str, state: str) -> AuthResult:
        raw_token, email = verify_email_token(token)
        if not raw_token:
            return AuthResult(ok=False, error="Invalid or expired token")

        with postgres_manager.session_scope() as session:
            identity = session.query(AppleIdentity).filter(AppleIdentity.provider_subject == email).first()
            if not identity:
                session.commit()
                return AuthResult(ok=False, error="Apple identity not found")

            ensure_email_verified(identity.user, token=raw_token, session=session)

            self.create_audit(
                "provider_linked",
                user_id=identity.user.id,
                session_id=None,
                event="provider_linked",
                success=True,
                provider="apple",
                metadata={"email": email},
            )

            return AuthResult(
                ok=True,
                user={"id": identity.user.id, "email": identity.user.email, "username": identity.user.username, "role": identity.user.role},
            )

    def unlink_google(self, user: User) -> AuthResult:
        with postgres_manager.session_scope() as session:
            google = session.query(GoogleIdentity).filter(GoogleIdentity.user_id == user.id).first()
            if not google:
                return AuthResult(ok=False, error="Google account not linked")

            session.delete(google)
            session.commit()

            self.create_audit(
                "provider_unlinked",
                user_id=user.id,
                session_id=None,
                event="provider_unlinked",
                success=True,
                provider="google",
            )

            return AuthResult(ok=True)

    def unlink_apple(self, user: User) -> AuthResult:
        with postgres_manager.session_scope() as session:
            apple = session.query(AppleIdentity).filter(AppleIdentity.user_id == user.id).first()
            if not apple:
                return AuthResult(ok=False, error="Apple account not linked")

            session.delete(apple)
            session.commit()

            self.create_audit(
                "provider_unlinked",
                user_id=user.id,
                session_id=None,
                event="provider_unlinked",
                success=True,
                provider="apple",
            )

            return AuthResult(ok=True)

    def send_code(self, email: str) -> Dict[str, Any]:
        raw_token = secrets.token_urlsafe(32)
        try:
            send_email_verification(email, raw_token)
        except Exception:
            pass
        return {"sent": True}

    def get_user(self, user_id: str) -> Optional[Dict[str, Any]]:
        with postgres_manager.session_scope() as session:
            user = session.query(User).filter(User.id == user_id).first()
            if user:
                return {
                    "id": user.id,
                    "email": user.email,
                    "username": user.username,
                    "role": user.role,
                    "email_verified": bool(user.email_verified),
                    "created_at": user.created_at.isoformat() if user.created_at else None,
                    "last_login": user.last_login.isoformat() if user.last_login else None,
                    "providers": [
                        {
                            "provider": id.provider,
                            "provider_email": id.provider_email,
                            "verified": bool(id.verified),
                        }
                        for id in user.identities
                    ],
                }
        return None

    def get_sessions(self, user_id: str) -> List[Dict[str, Any]]:
        with postgres_manager.session_scope() as session:
            states = session.query(SessionState).filter(SessionState.user_id == user_id).order_by(SessionState.created_at.desc()).limit(50).all()
            return [{
                "id": state.session_id,
                "created": state.created_at,
                "last_seen": state.last_seen,
                "expires_at": state.expires_at,
                "authenticated": state.authenticated,
                "ip_address": state.ip_address,
                "user_agent": state.user_agent,
            } for state in states]

    def authorize(self, required_permission: str, user: Optional[User]) -> bool:
        if user is None:
            return False
        return rbac.role_has_permission(user.role, required_permission)

auth = AuthService()
