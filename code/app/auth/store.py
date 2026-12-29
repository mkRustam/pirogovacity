"""Persistence for phone sign-in.

The route handler commits. ``get_session`` rolls the transaction back when
the handler leaves without a commit.
"""

from typing import Annotated

from fastapi import Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.deps import get_session
from app.models import AuthCall, User


class SessionAuthRepository:
    """``auth_calls`` and ``users`` through the request session."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add_call(self, row: AuthCall) -> None:
        self._session.add(row)

    async def latest_call(self, phone: str) -> AuthCall | None:
        return await self._session.scalar(
            select(AuthCall)
            .where(AuthCall.phone == phone)
            .order_by(AuthCall.created_at.desc(), AuthCall.id.desc())
            .limit(1)
        )

    async def find_user(self, phone: str) -> User | None:
        return await self._session.scalar(select(User).where(User.phone == phone))

    async def add_user(self, user: User) -> None:
        self._session.add(user)
        await self._session.flush()

    async def commit(self) -> None:
        await self._session.commit()


async def get_repository(
    session: Annotated[AsyncSession, Depends(get_session)],
) -> SessionAuthRepository:
    """Repository bound to the request session."""
    return SessionAuthRepository(session)
