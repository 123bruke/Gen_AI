"""
Email delivery for verification and password reset.

In production, SMTP configuration is required and messages are sent over TLS.
In non-production environments without SMTP, messages are captured in an
in-memory outbox for tests. Raw tokens are never written to application logs.
"""

import smtplib
from email.message import EmailMessage
from typing import Dict, List

from app.config import settings

# In-memory outbox used only when SMTP is not configured (development/testing).
outbox: List[Dict[str, str]] = []


def clear_outbox() -> None:
    outbox.clear()


def _send_email(to_email: str, subject: str, body: str) -> bool:
    if not settings.SMTP_HOST:
        if settings.is_production:
            raise RuntimeError("Email provider is not configured.")
        outbox.append({"to": to_email, "subject": subject, "body": body})
        return True

    message = EmailMessage()
    message["From"] = settings.EMAIL_FROM
    message["To"] = to_email
    message["Subject"] = subject
    message.set_content(body)

    if settings.SMTP_USE_TLS:
        with smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT, timeout=10) as smtp:
            smtp.starttls()
            if settings.SMTP_USERNAME:
                smtp.login(settings.SMTP_USERNAME, settings.SMTP_PASSWORD)
            smtp.send_message(message)
    else:
        with smtplib.SMTP_SSL(settings.SMTP_HOST, settings.SMTP_PORT, timeout=10) as smtp:
            if settings.SMTP_USERNAME:
                smtp.login(settings.SMTP_USERNAME, settings.SMTP_PASSWORD)
            smtp.send_message(message)
    return True


def send_verification_email(to_email: str, token: str) -> bool:
    link = f"{settings.frontend_redirect_url}/verify-email?token={token}"
    body = (
        "Welcome to VisionRAG.\n\n"
        "Verify your email address with this single-use link:\n"
        f"{link}\n\n"
        "If you did not create an account, ignore this message."
    )
    return _send_email(to_email, "Verify your VisionRAG email address", body)


def send_password_reset_email(to_email: str, token: str) -> bool:
    link = f"{settings.frontend_redirect_url}/reset-password?token={token}"
    body = (
        "A password reset was requested for your VisionRAG account.\n\n"
        "Use this single-use link to choose a new password:\n"
        f"{link}\n\n"
        "If you did not request this, ignore this message and consider changing your password."
    )
    return _send_email(to_email, "Reset your VisionRAG password", body)
