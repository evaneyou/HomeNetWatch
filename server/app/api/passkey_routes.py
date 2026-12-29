"""Sign in with a passkey, and add, list or remove the admin's passkeys (see app/passkeys.py)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated, Optional
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Cookie, Depends, HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import audit, passkeys
from app.api.auth_routes import _finish_sign_in, _visitor_address
from app.auth import (
    account_failures,
    login_failures,
    password_is_fresh,
    require_admin,
    require_admin_csrf,
    verify_password,
)
from app.config import Settings, get_settings
from app.db import get_db
from app.models import Passkey, User
from app.schemas import (
    PasskeyCreateOptionsRequest,
    PasskeyCreateRequest,
    PasskeyLoginRequest,
    PasskeyOptionsOut,
    PasskeyOut,
    UserOut,
)

router = APIRouter(prefix="/api/v1")


def _site(request: Request, settings: Annotated[Settings, Depends(get_settings)]) -> passkeys.Site:
    site = passkeys.site_for(request.headers.get("origin", ""), settings)
    if site is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Passkeys do not work on this address. Use the password."
        )
    return site


Site = Annotated[passkeys.Site, Depends(_site)]


def _refuse_if_blocked(blocked: bool) -> None:
    if blocked:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many sign-in attempts. Wait a few minutes and try again.",
        )


@router.post("/auth/passkey/options", response_model=PasskeyOptionsOut)
def passkey_options(site: Site, settings: Annotated[Settings, Depends(get_settings)]) -> PasskeyOptionsOut:
    challenge, options = passkeys.sign_in_options(site, settings)
    return PasskeyOptionsOut(challenge=challenge, options=options)


@router.post("/auth/passkey/login", response_model=UserOut)
def passkey_login(
    body: PasskeyLoginRequest,
    site: Site,
    request: Request,
    response: Response,
    background: BackgroundTasks,
    db: Annotated[Session, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> UserOut:
    """Sign an admin in with a passkey alone. No password and no emailed code: see app/passkeys.py for why."""
    address = _visitor_address(request, settings)
    _refuse_if_blocked(login_failures.blocked(address))
    found = passkeys.check_sign_in(body.challenge, body.credential, site, db, settings)
    if found is None:
        login_failures.record(address)
        audit.record(db, "", "login_passkey_failed", address)
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="That passkey was not accepted. Sign in with your password.",
        )
    user, passkey = found
    passkey.last_used_at = datetime.now(timezone.utc)
    audit.record(db, user.username, "login_passkey", passkey.name)
    login_failures.forget(address)
    return _finish_sign_in(user, address, response, background, db, settings, with_password=False)


@router.get("/settings/passkeys", response_model=list[PasskeyOut])
def list_passkeys(
    db: Annotated[Session, Depends(get_db)], admin: Annotated[User, Depends(require_admin)]
) -> list[PasskeyOut]:
    return [PasskeyOut.model_validate(row, from_attributes=True) for row in passkeys.listed(db, admin)]


@router.post("/settings/passkeys/options", response_model=PasskeyOptionsOut)
def new_passkey_options(
    body: PasskeyCreateOptionsRequest,
    site: Site,
    request: Request,
    db: Annotated[Session, Depends(get_db)],
    admin: Annotated[User, Depends(require_admin_csrf)],
    settings: Annotated[Settings, Depends(get_settings)],
    hns_session: Annotated[Optional[str], Cookie(alias="hns_session")] = None,
) -> PasskeyOptionsOut:
    """Start adding a passkey. The password is asked for again, so an old, copied session cookie can't add one.

    Right after a password sign-in it is not: the sign-in page offers a passkey there, in one tap.
    """
    address = _visitor_address(request, settings)
    account = admin.username.lower()
    _refuse_if_blocked(login_failures.blocked(address) or account_failures.blocked(account))
    if body.password is None:
        if not password_is_fresh(hns_session, settings):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You signed in a while ago. Add the passkey under Settings, Passkeys, with your password.",
            )
    elif not verify_password(body.password, admin.password_hash):
        login_failures.record(address)
        account_failures.record(account)
        audit.record(db, admin.username, "passkey_password_wrong", address)
        db.commit()
        # Not a 401: the session is fine, only the password was wrong.
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="That password is wrong.")
    if len(passkeys.listed(db, admin)) >= passkeys.MAX_PER_USER:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"You already have {passkeys.MAX_PER_USER} passkeys. Remove one first.",
        )
    challenge, options = passkeys.create_options(admin, db, site, settings)
    return PasskeyOptionsOut(challenge=challenge, options=options)


@router.post("/settings/passkeys", response_model=PasskeyOut, status_code=status.HTTP_201_CREATED)
def add_passkey(
    body: PasskeyCreateRequest,
    site: Site,
    request: Request,
    background: BackgroundTasks,
    db: Annotated[Session, Depends(get_db)],
    admin: Annotated[User, Depends(require_admin_csrf)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> PasskeyOut:
    passkey = passkeys.check_new(body.challenge, body.credential, body.name, admin, site, settings)
    if passkey is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="The passkey could not be saved. Try adding it again."
        )
    username = admin.username
    db.add(passkey)
    audit.record(db, username, "passkey_added", passkey.name)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="That passkey is already saved.") from exc
    db.refresh(passkey)
    background.add_task(
        audit.tell_owner,
        f"🔐 HomeNetWatch: a passkey named {passkey.name} was added for {username} from "
        f"{_visitor_address(request, settings)}. If that wasn't you, remove it under Settings, Passkeys.",
    )
    return PasskeyOut.model_validate(passkey, from_attributes=True)


@router.delete("/settings/passkeys/{passkey_id}", status_code=status.HTTP_204_NO_CONTENT)
def remove_passkey(
    passkey_id: UUID,
    db: Annotated[Session, Depends(get_db)],
    admin: Annotated[User, Depends(require_admin_csrf)],
) -> None:
    passkey = db.scalar(select(Passkey).where(Passkey.id == passkey_id, Passkey.user_id == admin.id))
    if passkey is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="That passkey is already gone.")
    audit.record(db, admin.username, "passkey_removed", passkey.name)
    db.delete(passkey)
    db.commit()
