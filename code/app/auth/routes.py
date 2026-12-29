"""POST /auth/call and POST /auth/code.

An empty ``SMSRU_API_ID`` stores the fixed code ``0000`` and does not call
SMS.ru. A configured key requests a Flash Call. The handler commits. A wrong
code is committed as well, so the attempt counter survives the 401.
"""

from datetime import datetime, timezone
from typing import Annotated
from uuid import uuid4

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, field_validator

from app.auth.codes import (
    CODE_TTL,
    DEV_CODE,
    MAX_WRONG_ATTEMPTS,
    code_matches,
    hash_code,
    normalize_code,
    normalize_phone,
)
from app.auth.smsru import FlashCallError, caller_ip, request_flash_call
from app.auth.store import SessionAuthRepository, get_repository
from app.config import Settings
from app.models import AuthCall, User
from app.tokens import issue_access_token

router = APIRouter(prefix="/auth", tags=["auth"])


class CallIn(BaseModel):
    phone: str

    @field_validator("phone")
    @classmethod
    def _phone(cls, value: str) -> str:
        return normalize_phone(value)


class CallOut(BaseModel):
    phone: str


class CodeIn(BaseModel):
    phone: str
    code: str

    @field_validator("phone")
    @classmethod
    def _phone(cls, value: str) -> str:
        return normalize_phone(value)

    @field_validator("code")
    @classmethod
    def _code(cls, value: str) -> str:
        return normalize_code(value)


class CodeOut(BaseModel):
    access_token: str
    token_type: str


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _call_is_open(row: AuthCall, now: datetime) -> bool:
    if row.consumed_at is not None:
        return False
    if row.attempts >= MAX_WRONG_ATTEMPTS:
        return False
    return _aware(row.expires_at) > now


async def _confirmation_code(request: Request, settings: Settings, phone: str) -> str:
    api_id = settings.SMSRU_API_ID.strip()
    if not api_id:
        return DEV_CODE
    client = getattr(request.app.state, "http_client", None)
    if not isinstance(client, httpx.AsyncClient):
        raise HTTPException(status_code=502, detail="flash call failed")
    host = request.client.host if request.client is not None else None
    try:
        return await request_flash_call(
            client,
            api_id=api_id,
            phone=phone.removeprefix("+"),
            ip=caller_ip(host),
        )
    except FlashCallError:
        raise HTTPException(status_code=502, detail="flash call failed") from None


@router.post("/call", response_model=CallOut)
async def request_call(
    body: CallIn,
    request: Request,
    repo: Annotated[SessionAuthRepository, Depends(get_repository)],
) -> CallOut:
    """Store a confirmation attempt. An empty SMS.ru key does not place a call."""
    settings: Settings = request.app.state.settings
    code = await _confirmation_code(request, settings, body.phone)
    now = datetime.now(timezone.utc)
    await repo.add_call(
        AuthCall(
            id=uuid4(),
            phone=body.phone,
            code_hash=hash_code(code, settings.JWT_SECRET),
            expires_at=now + CODE_TTL,
            attempts=0,
            created_at=now,
        )
    )
    await repo.commit()
    return CallOut(phone=body.phone)


@router.post("/code", response_model=CodeOut)
async def confirm_code(
    body: CodeIn,
    request: Request,
    repo: Annotated[SessionAuthRepository, Depends(get_repository)],
) -> CodeOut:
    """Accept the latest code, then find or create the guest and issue a JWT."""
    settings: Settings = request.app.state.settings
    now = datetime.now(timezone.utc)
    row = await repo.latest_call(body.phone)
    if row is None or not _call_is_open(row, now):
        raise HTTPException(status_code=401, detail="code is invalid")
    if not code_matches(body.code, row.code_hash, settings.JWT_SECRET):
        row.attempts += 1
        await repo.commit()
        raise HTTPException(status_code=401, detail="code is invalid")
    user = await repo.find_user(body.phone)
    if user is None:
        user = User(
            id=uuid4(),
            phone=body.phone,
            name="",
            email="",
            created_at=now,
        )
        await repo.add_user(user)
    row.consumed_at = now
    user_id = user.id
    await repo.commit()
    return CodeOut(
        access_token=issue_access_token(user_id, settings.JWT_SECRET),
        token_type="bearer",
    )
