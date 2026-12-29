"""Guest profile. Included at ``/me``.

``GET /me`` returns the current guest's phone, name, and email.
``PATCH /me`` writes ``name`` and ``email`` on that row. The phone number
is not a field of the update. The handler commits. Leaving without a
commit rolls the transaction back.
"""

from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from app.deps import get_current_user, get_session
from app.models import User

router = APIRouter(prefix="/me", tags=["profile"])


class ProfileView(BaseModel):
    """Phone, name, and email of the current guest."""

    phone: str
    name: str
    email: str


class ProfileUpdate(BaseModel):
    """Name and email to store. Any other field, including phone, is rejected."""

    model_config = ConfigDict(extra="forbid")

    name: str
    email: str


def _view(user: User) -> ProfileView:
    return ProfileView(phone=user.phone, name=user.name, email=user.email)


@router.get("", response_model=ProfileView)
async def get_profile(
    user: Annotated[User, Depends(get_current_user)],
) -> ProfileView:
    """Phone, name, and email of the current guest."""
    return _view(user)


@router.patch("", response_model=ProfileView)
async def update_profile(
    body: ProfileUpdate,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> ProfileView:
    """Store name and email. The phone number stays as it is."""
    user.name = body.name
    user.email = body.email
    await session.commit()
    return _view(user)
