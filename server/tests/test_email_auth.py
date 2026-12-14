"""The admin's emailed sign-in code and the password reset link."""

from __future__ import annotations

import re
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import audit, email_auth, mailer
from app.auth import hash_password
from app.config import get_settings
from app.models import AuditEvent, User, UserRole
from app.seed import _same_password

PASSWORD = "first-password-123"


@pytest.fixture
def outbox(monkeypatch) -> list[dict[str, str]]:
    sent: list[dict[str, str]] = []
    monkeypatch.setattr(
        mailer, "send", lambda settings, to, subject, text: sent.append({"to": to, "subject": subject, "text": text})
    )
    return sent


@pytest.fixture
def telegram_box(monkeypatch) -> list[str]:
    sent: list[str] = []
    monkeypatch.setattr(audit, "tell_owner", lambda text: bool(sent.append(text)) or True)
    return sent


@pytest.fixture
def mail_admin(db, monkeypatch) -> User:
    """An admin with a mailbox, standing in for the bootstrap admin so the real one keeps its password."""
    name = f"mail-admin-{uuid.uuid4().hex[:8]}"
    user = User(username=name, password_hash=hash_password(PASSWORD), role=UserRole.admin, is_active=True)
    db.add(user)
    db.commit()
    settings = get_settings()
    monkeypatch.setattr(settings, "bootstrap_admin_username", name)
    monkeypatch.setattr(settings, "resend_api_key", "re_test_key")
    monkeypatch.setattr(settings, "email_from", "HomeNetWatch <noreply@example.com>")
    monkeypatch.setattr(settings, "admin_email", "owner@example.com")
    monkeypatch.setattr(settings, "public_url", "https://hns.example.com")
    email_auth.code_failures.clear()
    email_auth.reset_requests.clear()
    email_auth.reset_requests_account.clear()
    email_auth.used_challenges.clear()
    yield user
    db.delete(db.get(User, user.id))
    db.commit()


def _password_step(client: TestClient, user: User, password: str = PASSWORD):
    return client.post("/api/v1/auth/login", json={"username": user.username, "password": password})


def _code(outbox: list[dict[str, str]]) -> str:
    return re.search(r"\b(\d{6})\b", outbox[-1]["text"]).group(1)


def test_the_password_alone_does_not_sign_the_admin_in(client: TestClient, mail_admin, outbox):
    first = _password_step(client, mail_admin)
    assert first.status_code == 202, first.text
    body = first.json()
    assert body["verification_required"] is True
    assert body["sent_to"] == "o***@example.com"
    assert "hns_session" not in client.cookies
    assert client.get("/api/v1/auth/me").status_code == 401
    assert outbox[-1]["to"] == "owner@example.com"
    # The code is only in the email: the challenge the browser holds does not contain it.
    assert _code(outbox) not in body["challenge"]


def test_the_emailed_code_finishes_the_sign_in_once(client: TestClient, mail_admin, outbox):
    challenge = _password_step(client, mail_admin).json()["challenge"]
    done = client.post("/api/v1/auth/login/verify", json={"challenge": challenge, "code": _code(outbox)})
    assert done.status_code == 200, done.text
    assert done.json()["role"] == "admin"
    assert client.get("/api/v1/auth/me").status_code == 200
    again = TestClient(client.app, base_url="https://testserver").post(
        "/api/v1/auth/login/verify", json={"challenge": challenge, "code": _code(outbox)}
    )
    assert again.status_code == 401


def test_wrong_codes_kill_the_challenge(client: TestClient, mail_admin, outbox):
    challenge = _password_step(client, mail_admin).json()["challenge"]
    right = _code(outbox)
    wrong = "000000" if right != "000000" else "111111"
    for _ in range(email_auth.CODE_ATTEMPTS):
        denied = client.post("/api/v1/auth/login/verify", json={"challenge": challenge, "code": wrong})
        assert denied.status_code == 401
    locked = client.post("/api/v1/auth/login/verify", json={"challenge": challenge, "code": right})
    assert locked.status_code == 401
    assert "new one" in locked.json()["detail"]


def test_a_forged_challenge_is_refused(client: TestClient, mail_admin, outbox):
    _password_step(client, mail_admin)
    forged = client.post("/api/v1/auth/login/verify", json={"challenge": "not-a-challenge", "code": _code(outbox)})
    assert forged.status_code == 401


def test_other_accounts_and_an_unconfigured_server_sign_in_as_before(client: TestClient, db, mail_admin, monkeypatch):
    viewer = User(
        username=f"mail-viewer-{uuid.uuid4().hex[:8]}",
        password_hash=hash_password(PASSWORD),
        role=UserRole.viewer,
        is_active=True,
    )
    db.add(viewer)
    db.commit()
    assert _password_step(client, viewer).status_code == 200
    monkeypatch.setattr(get_settings(), "resend_api_key", "")
    assert _password_step(client, mail_admin).status_code == 200
    db.delete(db.get(User, viewer.id))
    db.commit()


def test_when_email_fails_the_code_goes_to_telegram(client: TestClient, mail_admin, monkeypatch, telegram_box):
    def refuse(settings, to, subject, text):
        raise mailer.MailError("The email service refused the message (HTTP 500).")

    monkeypatch.setattr(mailer, "send", refuse)
    first = _password_step(client, mail_admin)
    assert first.status_code == 202
    assert first.json()["sent_to"] == "Telegram"
    code = re.search(r"\b(\d{6})\b", telegram_box[-1]).group(1)
    done = client.post("/api/v1/auth/login/verify", json={"challenge": first.json()["challenge"], "code": code})
    assert done.status_code == 200


def test_when_nothing_can_deliver_a_code_the_owner_is_not_locked_out(client: TestClient, db, mail_admin, monkeypatch):
    def refuse(settings, to, subject, text):
        raise mailer.MailError("Could not reach the email service.")

    monkeypatch.setattr(mailer, "send", refuse)
    monkeypatch.setattr(audit, "tell_owner", lambda text: False)
    assert _password_step(client, mail_admin).status_code == 200
    logged = db.scalar(
        select(AuditEvent.id).where(
            AuditEvent.username == mail_admin.username, AuditEvent.action == "login_code_undeliverable"
        )
    )
    assert logged is not None


def _reset_token(outbox: list[dict[str, str]]) -> str:
    return re.search(r"#reset=(\S+)", outbox[-1]["text"]).group(1)


def test_a_reset_link_sets_a_new_password_and_ends_every_session(
    client: TestClient, db, mail_admin, outbox, telegram_box
):
    challenge = _password_step(client, mail_admin).json()["challenge"]
    client.post("/api/v1/auth/login/verify", json={"challenge": challenge, "code": _code(outbox)})
    assert client.get("/api/v1/auth/me").status_code == 200

    asked = client.post("/api/v1/auth/password/forgot", json={"username": mail_admin.username})
    assert asked.status_code == 204
    assert outbox[-1]["text"].count("https://hns.example.com/#reset=") == 1
    token = _reset_token(outbox)

    short = client.post("/api/v1/auth/password/reset", json={"token": token, "password": "too-short"})
    assert short.status_code == 422
    changed = client.post("/api/v1/auth/password/reset", json={"token": token, "password": "second-password-456"})
    assert changed.status_code == 204, changed.text
    assert client.get("/api/v1/auth/me").status_code == 401
    db.expire_all()
    assert _same_password("second-password-456", db.get(User, mail_admin.id).password_hash)
    assert any("was changed" in line for line in telegram_box)

    reused = client.post("/api/v1/auth/password/reset", json={"token": token, "password": "third-password-789"})
    assert reused.status_code == 400
    assert _password_step(client, mail_admin, PASSWORD).status_code == 401
    assert _password_step(client, mail_admin, "second-password-456").status_code == 202


def test_asking_for_a_reset_says_the_same_for_any_name(client: TestClient, mail_admin, outbox):
    unknown = client.post("/api/v1/auth/password/forgot", json={"username": "nobody-xyz"})
    viewer = client.post("/api/v1/auth/password/forgot", json={"username": "viewer"})
    assert unknown.status_code == viewer.status_code == 204
    assert outbox == []


def test_reset_requests_are_limited(client: TestClient, mail_admin, outbox):
    for _ in range(5):
        assert client.post("/api/v1/auth/password/forgot", json={"username": mail_admin.username}).status_code == 204
    assert client.post("/api/v1/auth/password/forgot", json={"username": mail_admin.username}).status_code == 429


def test_no_reset_link_without_a_public_url(client: TestClient, mail_admin, outbox, monkeypatch):
    monkeypatch.setattr(get_settings(), "public_url", "")
    assert client.post("/api/v1/auth/password/forgot", json={"username": mail_admin.username}).status_code == 204
    assert outbox == []


def test_the_mailer_keeps_the_key_out_of_errors(monkeypatch):
    class Refused:
        status_code = 403

    monkeypatch.setattr(mailer.httpx, "post", lambda *args, **kwargs: Refused())
    settings = get_settings()
    monkeypatch.setattr(settings, "resend_api_key", "re_secret_value")
    monkeypatch.setattr(settings, "email_from", "noreply@example.com")
    with pytest.raises(mailer.MailError) as caught:
        mailer.send(settings, "owner@example.com", "subject", "text")
    assert "re_secret_value" not in str(caught.value)
    assert mailer.masked("owner@example.com") == "o***@example.com"
