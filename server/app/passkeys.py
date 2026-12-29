"""Passkeys (WebAuthn): sign in with a face, a fingerprint or the device PIN.

A passkey sign-in needs no password and no emailed code. It is already two factors: the device that holds the
private key, and the face, finger or PIN that unlocks it, which the server insists on (user verification).

The challenge is a signed token, like the emailed code's (see app/email_auth.py), so an anonymous visitor who asks
for one leaves nothing behind in the database. It lasts 5 minutes and signs in once.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import secrets
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urlsplit

import webauthn
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import select
from sqlalchemy.orm import Session
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from app import keys
from app.config import Settings
from app.email_auth import _Used
from app.models import Passkey, User, UserRole

log = logging.getLogger(__name__)

CHALLENGE_TTL_SECONDS = 5 * 60
MAX_PER_USER = 10

used_challenges = _Used()


@dataclass(frozen=True)
class Site:
    """The address the browser is on, and the name passkeys made there belong to."""

    origin: str
    rp_id: str


def site_for(origin: str, settings: Settings) -> Optional[Site]:
    """The site a request came from, or None when passkeys can't be used there.

    Only the server's own addresses count (PUBLIC_URL and CORS_ORIGINS), never whatever Origin the request claims.
    Browsers allow passkeys on HTTPS names and on localhost, and never on a bare IP address.
    """
    allowed = {item.rstrip("/") for item in [settings.public_url.strip(), *settings.cors_origin_list] if item}
    if origin not in allowed:
        return None
    parts = urlsplit(origin)
    host = parts.hostname or ""
    try:
        ipaddress.ip_address(host)
        return None
    except ValueError:
        pass
    if not host or (parts.scheme != "https" and host != "localhost"):
        return None
    return Site(origin=origin, rp_id=host)


def _serializer(settings: Settings) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(list(reversed(keys.keys(keys.PASSKEY, settings))), salt="hns-passkey")


def _new_challenge(purpose: str, settings: Settings) -> tuple[bytes, str]:
    raw = secrets.token_bytes(32)
    return raw, _serializer(settings).dumps({"p": purpose, "c": bytes_to_base64url(raw)})


def _read_challenge(token: str, purpose: str, settings: Settings) -> Optional[bytes]:
    try:
        data = _serializer(settings).loads(token, max_age=CHALLENGE_TTL_SECONDS)
        if data["p"] != purpose:
            return None
        return base64url_to_bytes(data["c"])
    except (BadSignature, KeyError, ValueError, TypeError):
        return None


def _create_purpose(user: User) -> str:
    # Tied to the account and its session version, so signing out everywhere also cancels a half-made passkey.
    return f"create:{user.id}:{user.session_version}"


def listed(db: Session, user: User) -> list[Passkey]:
    return list(db.scalars(select(Passkey).where(Passkey.user_id == user.id).order_by(Passkey.created_at)))


def sign_in_options(site: Site, settings: Settings) -> tuple[str, dict[str, Any]]:
    """Names no account and no passkey, so it tells a visitor nothing. The device offers the ones it holds."""
    raw, token = _new_challenge("sign-in", settings)
    options = webauthn.generate_authentication_options(
        rp_id=site.rp_id, challenge=raw, user_verification=UserVerificationRequirement.REQUIRED
    )
    return token, json.loads(webauthn.options_to_json(options))


def check_sign_in(
    token: str, credential: dict[str, Any], site: Site, db: Session, settings: Settings
) -> Optional[tuple[User, Passkey]]:
    """The admin and passkey that answered the challenge, or None when anything about the answer is wrong."""
    raw = _read_challenge(token, "sign-in", settings)
    if raw is None:
        return None
    try:
        parsed = webauthn.helpers.parse_authentication_credential_json(credential)
        passkey = db.scalar(select(Passkey).where(Passkey.credential_id == parsed.raw_id))
        if passkey is None:
            return None
        user = db.get(User, passkey.user_id)
        if user is None or not user.is_active or user.role != UserRole.admin:
            return None
        if parsed.response.user_handle and parsed.response.user_handle != user.id.bytes:
            return None
        verified = webauthn.verify_authentication_response(
            credential=parsed,
            expected_challenge=raw,
            expected_rp_id=site.rp_id,
            expected_origin=site.origin,
            credential_public_key=passkey.public_key,
            credential_current_sign_count=passkey.sign_count,
            require_user_verification=True,
        )
    except Exception as exc:  # the answer is an anonymous visitor's: whatever is wrong with it, refuse it
        log.info("passkey sign-in refused: %s", type(exc).__name__)
        return None
    if not used_challenges.take(token):
        return None
    passkey.sign_count = verified.new_sign_count
    return user, passkey


def create_options(user: User, db: Session, site: Site, settings: Settings) -> tuple[str, dict[str, Any]]:
    raw, token = _new_challenge(_create_purpose(user), settings)
    options = webauthn.generate_registration_options(
        rp_id=site.rp_id,
        rp_name="HomeNetWatch",
        user_id=user.id.bytes,
        user_name=user.username,
        challenge=raw,
        authenticator_selection=AuthenticatorSelectionCriteria(
            # Stored on the device, so the sign-in page can offer it without asking for a username first.
            resident_key=ResidentKeyRequirement.REQUIRED,
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
        exclude_credentials=[PublicKeyCredentialDescriptor(id=row.credential_id) for row in listed(db, user)],
    )
    return token, json.loads(webauthn.options_to_json(options))


def check_new(
    token: str, credential: dict[str, Any], name: str, user: User, site: Site, settings: Settings
) -> Optional[Passkey]:
    """The passkey a device just made, ready to save, or None when the answer does not check out."""
    raw = _read_challenge(token, _create_purpose(user), settings)
    if raw is None:
        return None
    try:
        verified = webauthn.verify_registration_response(
            credential=credential,
            expected_challenge=raw,
            expected_rp_id=site.rp_id,
            expected_origin=site.origin,
            require_user_verification=True,
        )
    except Exception as exc:
        log.info("new passkey refused: %s", type(exc).__name__)
        return None
    if not used_challenges.take(token):
        return None
    return Passkey(
        user_id=user.id,
        credential_id=verified.credential_id,
        public_key=verified.credential_public_key,
        sign_count=verified.sign_count,
        name=" ".join(name.split()) or "Passkey",
    )
