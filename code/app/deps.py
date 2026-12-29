"""Shared FastAPI dependencies."""

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models import User
from app.tokens import TokenError, user_id_from_access_token

_bearer = HTTPBearer(auto_error=False)
_UNAUTHORIZED_HEADERS = {"WWW-Authenticate": "Bearer"}


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    """Yield a database session.

    The route commits. Leaving the session without a commit rolls the
    transaction back, including when the route raises.
    """
    factory = request.app.state.session_factory
    async with factory() as session:
        yield session


async def get_current_user(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> User:
    """Load the guest named by ``Authorization: Bearer``."""
    if credentials is None or credentials.scheme.lower() != "bearer" or not credentials.credentials:
        raise _unauthorized("authorization bearer token is required")
    settings: Settings = request.app.state.settings
    try:
        user_id = user_id_from_access_token(credentials.credentials, settings.JWT_SECRET)
    except TokenError:
        raise _unauthorized("authorization bearer token is invalid") from None
    user = await session.get(User, user_id)
    if user is None:
        raise _unauthorized("authorization bearer token is invalid")
    return user


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(status_code=401, detail=detail, headers=_UNAUTHORIZED_HEADERS)
