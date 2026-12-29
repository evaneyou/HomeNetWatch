"""Passkey sign-in, against a small software authenticator that signs the way a phone does."""

from __future__ import annotations

import hashlib
import json
import secrets
import uuid

import cbor2
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from sqlalchemy import select
from webauthn.helpers import bytes_to_base64url as b64

from app import audit, auth, passkeys
from app.auth import hash_password
from app.config import get_settings
from app.models import AuditEvent, Passkey, User, UserRole

PASSWORD = "first-password-123"
ORIGIN = "https://hns.example.com"
HEADERS = {"Origin": ORIGIN}


class Phone:
    def __init__(self, rp_id: str = "hns.example.com") -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.credential_id = secrets.token_bytes(20)
        self.rp_id = rp_id
        self.user_handle = ""

    def _auth_data(self, flags: int, extra: bytes = b"") -> bytes:
        return hashlib.sha256(self.rp_id.encode()).digest() + bytes([flags]) + bytes(4) + extra

    def _client_data(self, kind: str, challenge: str, origin: str) -> bytes:
        return json.dumps({"type": kind, "challenge": challenge, "origin": origin, "crossOrigin": False}).encode()

    def _credential(self, response: dict) -> dict:
        raw = b64(self.credential_id)
        return {"id": raw, "rawId": raw, "type": "public-key", "response": response}

    def create(self, options: dict) -> dict:
        numbers = self.key.public_key().public_numbers()
        cose = {1: 2, 3: -7, -1: 1, -2: numbers.x.to_bytes(32, "big"), -3: numbers.y.to_bytes(32, "big")}
        attested = bytes(16) + len(self.credential_id).to_bytes(2, "big") + self.credential_id + cbor2.dumps(cose)
        self.user_handle = options["user"]["id"]
        auth_data = self._auth_data(0x45, attested)  # present, verified, new key attached
        return self._credential(
            {
                "clientDataJSON": b64(self._client_data("webauthn.create", options["challenge"], ORIGIN)),
                "attestationObject": b64(cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth_data})),
            }
        )

    def sign(self, options: dict, *, origin: str = ORIGIN, flags: int = 0x05) -> dict:
        client_data = self._client_data("webauthn.get", options["challenge"], origin)
        auth_data = self._auth_data(flags)
        signature = self.key.sign(auth_data + hashlib.sha256(client_data).digest(), ec.ECDSA(hashes.SHA256()))
        return self._credential(
            {
                "clientDataJSON": b64(client_data),
                "authenticatorData": b64(auth_data),
                "signature": b64(signature),
                "userHandle": self.user_handle,
            }
        )


@pytest.fixture
def told(monkeypatch) -> list[str]:
    sent: list[str] = []
    monkeypatch.setattr(audit, "tell_owner", lambda text: bool(sent.append(text)) or True)
    monkeypatch.setattr(audit, "alert_new_address", lambda *args: None)
    return sent


@pytest.fixture
def owner(db, monkeypatch, told) -> User:
    user = User(
        username=f"passkey-admin-{uuid.uuid4().hex[:8]}",
        password_hash=hash_password(PASSWORD),
        role=UserRole.admin,
        is_active=True,
    )
    db.add(user)
    db.commit()
    monkeypatch.setattr(get_settings(), "public_url", ORIGIN)
    passkeys.used_challenges.clear()
    yield user
    db.rollback()
    db.delete(db.get(User, user.id))
    db.commit()


@pytest.fixture
def csrf(client: TestClient, owner) -> dict[str, str]:
    done = client.post("/api/v1/auth/login", json={"username": owner.username, "password": PASSWORD})
    assert done.status_code == 200, done.text
    return {**HEADERS, "X-CSRF-Token": done.json()["csrf_token"]}


def _add(client: TestClient, csrf: dict[str, str], phone: Phone, name: str = "My phone"):
    start = client.post("/api/v1/settings/passkeys/options", json={"password": PASSWORD}, headers=csrf)
    assert start.status_code == 200, start.text
    body = {
        "challenge": start.json()["challenge"],
        "credential": phone.create(start.json()["options"]),
        "name": name,
    }
    return client.post("/api/v1/settings/passkeys", json=body, headers=csrf)


@pytest.fixture
def phone(client, csrf) -> Phone:
    phone = Phone()
    added = _add(client, csrf, phone)
    assert added.status_code == 201, added.text
    return phone


def _visitor(client: TestClient) -> TestClient:
    return TestClient(client.app, base_url="https://testserver")


def _options(client: TestClient) -> dict:
    start = client.post("/api/v1/auth/passkey/options", headers=HEADERS)
    assert start.status_code == 200, start.text
    return start.json()


def _login(client: TestClient, challenge: str, credential: dict, headers: dict = HEADERS):
    return client.post(
        "/api/v1/auth/passkey/login", json={"challenge": challenge, "credential": credential}, headers=headers
    )


def test_a_passkey_signs_the_admin_in_without_a_password_or_code(client, owner, phone, db, monkeypatch):
    # With email verification on, the password alone would only get a challenge. The passkey needs no code.
    settings = get_settings()
    monkeypatch.setattr(settings, "bootstrap_admin_username", owner.username)
    monkeypatch.setattr(settings, "resend_api_key", "re_test_key")
    monkeypatch.setattr(settings, "email_from", "HomeNetWatch <noreply@example.com>")
    monkeypatch.setattr(settings, "admin_email", "owner@example.com")
    visitor = _visitor(client)
    start = _options(visitor)
    assert start["options"]["userVerification"] == "required"
    assert not start["options"].get("allowCredentials")  # the answer names no account and no passkey
    done = _login(visitor, start["challenge"], phone.sign(start["options"]))
    assert done.status_code == 200, done.text
    assert done.json()["username"] == owner.username
    assert visitor.get("/api/v1/auth/me").status_code == 200
    assert visitor.get("/api/v1/settings/passkeys").json()[0]["last_used_at"]
    actions = db.scalars(select(AuditEvent.action).where(AuditEvent.username == owner.username)).all()
    assert "login_passkey" in actions


def test_an_answer_works_once(client, phone):
    start = _options(client)
    credential = phone.sign(start["options"])
    assert _login(_visitor(client), start["challenge"], credential).status_code == 200
    assert _login(_visitor(client), start["challenge"], credential).status_code == 401


def test_wrong_answers_are_refused(client, phone):
    visitor = _visitor(client)
    start = _options(visitor)
    other = _options(visitor)
    stranger = Phone()
    copycat = Phone()
    copycat.credential_id = phone.credential_id
    copycat.user_handle = phone.user_handle
    bad = {
        "a passkey nobody saved": stranger.sign(start["options"]),
        "the right id with another key": copycat.sign(start["options"]),
        "an answer to another challenge": phone.sign(other["options"]),
        "an answer made on another site": phone.sign(start["options"], origin="https://evil.example"),
        "no face, finger or PIN": phone.sign(start["options"], flags=0x01),
        "nonsense": {"id": 5},
    }
    for why, credential in bad.items():
        assert _login(visitor, start["challenge"], credential).status_code == 401, why
    assert "hns_session" not in visitor.cookies


def test_a_forged_or_borrowed_challenge_is_refused(client, csrf, phone):
    start = _options(client)
    assert _login(_visitor(client), start["challenge"][:-2] + "xx", phone.sign(start["options"])).status_code == 401
    # A challenge made for adding a passkey does not work for signing in.
    adding = client.post("/api/v1/settings/passkeys/options", json={"password": PASSWORD}, headers=csrf).json()
    assert _login(_visitor(client), adding["challenge"], phone.sign(adding["options"])).status_code == 401


def test_failures_count_towards_the_sign_in_limit(client, phone):
    visitor = _visitor(client)
    start = _options(visitor)
    for _ in range(8):
        assert _login(visitor, start["challenge"], {}).status_code == 401
    assert _login(visitor, start["challenge"], phone.sign(start["options"])).status_code == 429


@pytest.mark.parametrize("change", [{"is_active": False}, {"role": UserRole.viewer}])
def test_only_an_active_admin_can_use_one(client, owner, phone, db, change):
    for field, value in change.items():
        setattr(owner, field, value)
    db.commit()
    start = _options(client)
    assert _login(_visitor(client), start["challenge"], phone.sign(start["options"])).status_code == 401


def test_adding_needs_the_password_the_session_and_the_csrf_token(client, csrf):
    url = "/api/v1/settings/passkeys/options"
    assert client.post(url, json={"password": "wrong"}, headers=csrf).status_code == 403
    assert client.post(url, json={"password": PASSWORD}, headers=HEADERS).status_code == 403
    assert _visitor(client).post(url, json={"password": PASSWORD}, headers=csrf).status_code == 401


def test_a_fresh_password_sign_in_needs_no_second_password(client, csrf, monkeypatch):
    url = "/api/v1/settings/passkeys/options"
    assert client.post(url, json={}, headers=csrf).status_code == 200
    assert client.post(url, json={}, headers=HEADERS).status_code == 403  # the CSRF token is still needed
    monkeypatch.setattr(auth, "PASSWORD_FRESH_SECONDS", -1)
    assert client.post(url, json={}, headers=csrf).status_code == 403
    assert client.post(url, json={"password": PASSWORD}, headers=csrf).status_code == 200


def test_a_passkey_sign_in_does_not_count_as_the_password(client, phone):
    visitor = _visitor(client)
    start = _options(visitor)
    done = _login(visitor, start["challenge"], phone.sign(start["options"]))
    headers = {**HEADERS, "X-CSRF-Token": done.json()["csrf_token"]}
    assert visitor.post("/api/v1/settings/passkeys/options", json={}, headers=headers).status_code == 403


def test_the_owner_is_told_and_can_remove_a_passkey(client, csrf, phone, told, db):
    assert "My phone" in told[-1]
    assert _add(client, csrf, phone).status_code == 409
    rows = client.get("/api/v1/settings/passkeys").json()
    assert [row["name"] for row in rows] == ["My phone"]
    url = f"/api/v1/settings/passkeys/{rows[0]['id']}"
    assert client.delete(url, headers=csrf).status_code == 204
    assert client.delete(url, headers=csrf).status_code == 404
    assert db.scalar(select(Passkey).where(Passkey.credential_id == phone.credential_id)) is None
    start = _options(client)
    assert _login(_visitor(client), start["challenge"], phone.sign(start["options"])).status_code == 401


def test_one_admin_cannot_remove_anothers_passkey(client, phone, db):
    other = client.post("/api/v1/auth/login", json={"username": "admin", "password": "admin-change-me"})
    token = {"X-CSRF-Token": other.json()["csrf_token"]}
    row = db.scalar(select(Passkey).where(Passkey.credential_id == phone.credential_id))
    assert client.delete(f"/api/v1/settings/passkeys/{row.id}", headers=token).status_code == 404


@pytest.mark.parametrize(
    ("origin", "rp_id"),
    [
        (ORIGIN, "hns.example.com"),
        ("http://localhost:3847", "localhost"),
        ("http://127.0.0.1:3847", None),
        ("https://evil.example", None),
        ("", None),
    ],
)
def test_only_the_servers_own_addresses_take_passkeys(monkeypatch, origin, rp_id):
    settings = get_settings()
    monkeypatch.setattr(settings, "public_url", ORIGIN + "/")
    monkeypatch.setattr(settings, "cors_origins", "http://127.0.0.1:3847,http://localhost:3847")
    site = passkeys.site_for(origin, settings)
    assert (site.rp_id if site else None) == rp_id
