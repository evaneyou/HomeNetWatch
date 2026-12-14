"""Email through Resend (https://resend.com), for the admin sign-in code and the password reset link.

The API key is a secret: it goes in the Authorization header, never in a URL, a log line or an error. Every
failure is reduced to a plain sentence that is safe to show and to log.
"""

from __future__ import annotations

import httpx

from app.config import Settings

API = "https://api.resend.com/emails"


class MailError(Exception):
    """A reason that is safe to show: it never contains the API key or the message."""


def configured(settings: Settings) -> bool:
    """True when the server can send mail to the admin: an API key, a sender and the admin's address."""
    return bool(settings.resend_api_key.strip() and settings.email_from.strip() and settings.admin_email.strip())


def masked(address: str) -> str:
    """`e***@example.com`: enough to recognise the mailbox, not enough to learn it."""
    name, _, domain = address.strip().partition("@")
    if not name or not domain:
        return "your email"
    return f"{name[0]}***@{domain}"


def send(settings: Settings, to: str, subject: str, text: str) -> None:
    try:
        response = httpx.post(
            API,
            headers={"Authorization": f"Bearer {settings.resend_api_key.strip()}"},
            json={"from": settings.email_from.strip(), "to": [to.strip()], "subject": subject, "text": text},
            timeout=10.0,
        )
    except httpx.HTTPError as exc:
        raise MailError("Could not reach the email service.") from exc
    if response.status_code >= 400:
        raise MailError(f"The email service refused the message (HTTP {response.status_code}).")
