"""The emailed sign-in code and the password reset link for the admin account.

Neither needs a table. A challenge and a reset link are signed tokens:

- The sign-in challenge carries the user, their session version and an HMAC of the code. The code itself is only
  in the email. It lasts 10 minutes, allows a few wrong tries and works once.
- The reset token carries the user and a fingerprint of the current password hash, so it stops working the
  moment the password changes: it is single-use without being stored. It lasts 30 minutes.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from typing import Optional
from uuid import UUID

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy.orm import Session

from app import keys, mailer
from app.auth import _FailureWindow
from app.config import Settings
from app.models import User, UserRole

CODE_TTL_SECONDS = 10 * 60
CODE_ATTEMPTS = 5
RESET_TTL_SECONDS = 30 * 60

# Wrong codes for one challenge. After CODE_ATTEMPTS the challenge is dead and the password is needed again.
code_failures = _FailureWindow(CODE_ATTEMPTS, CODE_TTL_SECONDS)
# Reset emails asked for from one address, and for one account from any address.
reset_requests = _FailureWindow(5, 15 * 60)
reset_requests_account = _FailureWindow(5, 60 * 60)


class _Used:
    """Challenges that have already signed someone in, remembered until they would have expired anyway."""

    def __init__(self) -> None:
        self._seen: dict[str, float] = {}
        self._lock = threading.Lock()

    def take(self, key: str) -> bool:
        """True the first time a key is seen."""
        now = time.monotonic()
        with self._lock:
            for stale in [item for item, until in self._seen.items() if until <= now]:
                del self._seen[stale]
            if key in self._seen:
                return False
            self._seen[key] = now + CODE_TTL_SECONDS
            return True

    def clear(self) -> None:
        with self._lock:
            self._seen.clear()


used_challenges = _Used()


def applies_to(user: User, settings: Settings) -> bool:
    """Only the bootstrap admin has a mailbox on file (ADMIN_EMAIL), and only when mail is configured."""
    return (
        user.role == UserRole.admin
        and user.username == settings.bootstrap_admin_username
        and mailer.configured(settings)
    )


def _serializer(purpose: str, settings: Settings) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(list(reversed(keys.keys(purpose, settings))), salt=f"hns-{purpose}")


def _code_mac(code: str, nonce: str, secret: bytes) -> str:
    return hmac.new(secret, f"{nonce}:{code}".encode(), hashlib.sha256).hexdigest()


def challenge_id(challenge: str) -> str:
    return hashlib.sha256(challenge.encode()).hexdigest()


def new_challenge(user: User, settings: Settings) -> tuple[str, str]:
    """A fresh 6-digit code and the signed challenge that goes to the browser in its place."""
    code = f"{secrets.randbelow(1_000_000):06d}"
    nonce = secrets.token_urlsafe(12)
    payload = {
        "uid": str(user.id),
        "sv": user.session_version,
        "n": nonce,
        "m": _code_mac(code, nonce, keys.key(keys.LOGIN_CODE, settings)),
    }
    return code, _serializer(keys.LOGIN_CODE, settings).dumps(payload)


def check_code(challenge: str, code: str, db: Session, settings: Settings) -> Optional[User]:
    """The user a challenge and code sign in, or None when either is wrong, expired or stale."""
    try:
        data = _serializer(keys.LOGIN_CODE, settings).loads(challenge, max_age=CODE_TTL_SECONDS)
        user_id = UUID(data["uid"])
        version = int(data["sv"])
        nonce = str(data["n"])
        expected = str(data["m"])
    except (BadSignature, SignatureExpired, KeyError, ValueError, TypeError):
        return None
    digits = "".join(ch for ch in code if ch.isdigit())
    candidates = [_code_mac(digits, nonce, secret) for secret in keys.keys(keys.LOGIN_CODE, settings)]
    if not any(hmac.compare_digest(expected, candidate) for candidate in candidates):
        return None
    user = db.get(User, user_id)
    if user is None or not user.is_active or user.session_version != version:
        return None
    return user


def send_code(settings: Settings, code: str) -> None:
    mailer.send(
        settings,
        settings.admin_email,
        f"{code} is your HomeNetWatch sign-in code",
        f"Your HomeNetWatch sign-in code is {code}.\n\n"
        f"It works for {CODE_TTL_SECONDS // 60} minutes. If you did not just enter your password, someone else "
        "knows it: change it with \"Forgot password?\" on the sign-in page.\n",
    )


def _password_fingerprint(user: User, secret: bytes) -> str:
    return hmac.new(secret, user.password_hash.encode(), hashlib.sha256).hexdigest()[:32]


def new_reset_token(user: User, settings: Settings) -> str:
    payload = {"uid": str(user.id), "p": _password_fingerprint(user, keys.key(keys.PASSWORD_RESET, settings))}
    return _serializer(keys.PASSWORD_RESET, settings).dumps(payload)


def reset_user(token: str, db: Session, settings: Settings) -> Optional[User]:
    """The user a reset token belongs to, or None when it is forged, expired or already used."""
    try:
        data = _serializer(keys.PASSWORD_RESET, settings).loads(token, max_age=RESET_TTL_SECONDS)
        user_id = UUID(data["uid"])
        fingerprint = str(data["p"])
    except (BadSignature, SignatureExpired, KeyError, ValueError, TypeError):
        return None
    user = db.get(User, user_id)
    if user is None or not user.is_active or not applies_to(user, settings):
        return None
    current = [_password_fingerprint(user, secret) for secret in keys.keys(keys.PASSWORD_RESET, settings)]
    if not any(hmac.compare_digest(fingerprint, candidate) for candidate in current):
        return None
    return user


def reset_link(token: str, settings: Settings) -> str:
    # In the fragment, so the token is never sent to the server in a URL or written to an access log.
    return f"{settings.public_url.strip().rstrip('/')}/#reset={token}"


def send_reset(settings: Settings, token: str) -> None:
    mailer.send(
        settings,
        settings.admin_email,
        "Reset your HomeNetWatch password",
        "Open this link to choose a new HomeNetWatch password:\n\n"
        f"{reset_link(token, settings)}\n\n"
        f"It works once, for {RESET_TTL_SECONDS // 60} minutes. If you did not ask for it, ignore this email: "
        "your password has not changed.\n",
    )
