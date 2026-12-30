"""POST /auth/call and POST /auth/code.

The confirmation service selects the method and provider. The handler
commits. A wrong code is committed as well, so the attempt counter
survives the 401. The guest response does not name the provider.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, field_validator

from app.auth.codes import normalize_code, normalize_phone
from app.auth.confirmation.errors import (
    ConfirmationClosed,
    ConfirmationError,
    InvalidConfirmationCode,
)
from app.auth.confirmation.factory import get_confirmation_service
from app.auth.confirmation.service import ConfirmationService
from app.auth.confirmation.types import ConfirmationMethod
from app.auth.store import SessionAuthRepository, get_repository
from app.config import Settings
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
    method: ConfirmationMethod
    code_length: int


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


@router.post("/call", response_model=CallOut)
async def request_call(
    body: CallIn,
    request: Request,
    repo: Annotated[SessionAuthRepository, Depends(get_repository)],
    confirmation: Annotated[ConfirmationService, Depends(get_confirmation_service)],
) -> CallOut:
    """Start a confirmation attempt for the guest phone."""
    host = request.client.host if request.client is not None else None
    try:
        started = await confirmation.start(repo, body.phone, client_host=host)
    except ConfirmationError:
        raise HTTPException(status_code=502, detail="confirmation failed") from None
    await repo.commit()
    return CallOut(
        phone=started.phone,
        method=started.method,
        code_length=started.code_length,
    )


@router.post("/code", response_model=CodeOut)
async def confirm_code(
    body: CodeIn,
    request: Request,
    repo: Annotated[SessionAuthRepository, Depends(get_repository)],
    confirmation: Annotated[ConfirmationService, Depends(get_confirmation_service)],
) -> CodeOut:
    """Accept the latest code, then issue a JWT for the guest."""
    settings: Settings = request.app.state.settings
    try:
        user_id = await confirmation.confirm_code(repo, body.phone, body.code)
    except InvalidConfirmationCode:
        await repo.commit()
        raise HTTPException(status_code=401, detail="code is invalid") from None
    except ConfirmationClosed:
        raise HTTPException(status_code=401, detail="code is invalid") from None
    await repo.commit()
    return CodeOut(
        access_token=issue_access_token(user_id, settings.JWT_SECRET),
        token_type="bearer",
    )
