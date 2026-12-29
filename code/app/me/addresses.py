"""Address book. Included at ``/me/addresses``.

``GET`` and ``DELETE`` do not call iiko. ``POST`` and ``PATCH`` ask
``load_delivery`` whether the address is inside the courier zone, through
the same 401 retry as the place routes (``app.main._load_iiko``).

The plan does not set a cart total or a slot for saving an address, so
``dishes_total`` and ``time`` are left unset. The zone check sends
``latitude`` and ``longitude`` only. Only ``in_zone is False`` rejects
the row.

The handler commits. ``app.main`` and ``app.place`` are imported inside the
zone check because ``app.main`` imports this router.
"""

from datetime import datetime, timezone
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.deps import get_current_user, get_session
from app.models import Address, User

router = APIRouter(prefix="/me/addresses", tags=["addresses"])

_OUTSIDE = "address is outside the delivery zone"
_MISSING = "address not found"
_LIMIT_REACHED = "address limit is 5"
ADDRESS_LIMIT = 5
# AddressCity in iiko-cloud-api.yaml: line1 maxLength 250, flat/entrance/floor/doorphone 10.
_LINE1_MAX = 250
_DETAIL_MAX = 10
_COMMENT_MAX = 200


def delivery_line1(street: str, house: str) -> str:
    """``line1`` sent to ``POST /api/1/deliveries/create``."""
    return f"{street}, {house}"


def iiko_address_error(
    street: str,
    house: str,
    apartment: str | None,
    entrance: str | None,
    floor: str | None,
    intercom: str | None,
) -> str | None:
    """Return a 422 detail when the address exceeds AddressCity maxLength."""
    if len(delivery_line1(street, house)) > _LINE1_MAX:
        return "line1 is longer than 250 characters"
    for name, value in (
        ("apartment", apartment),
        ("entrance", entrance),
        ("floor", floor),
        ("intercom", intercom),
    ):
        if value is not None and len(value) > _DETAIL_MAX:
            return f"{name} is longer than 10 characters"
    return None


class AddressIn(BaseModel):
    """Street address plus the same pin the zone check uses."""

    model_config = ConfigDict(extra="forbid")

    title: str | None = None
    street: str
    house: str
    apartment: str | None = None
    entrance: str | None = None
    floor: str | None = None
    intercom: str | None = None
    comment: str | None = None
    latitude: float
    longitude: float

    @field_validator("title", "apartment", "entrance", "floor", "intercom", "comment")
    @classmethod
    def _optional_text(cls, value: str | None) -> str:
        if value is None:
            return ""
        return value.strip()

    @field_validator("comment")
    @classmethod
    def _comment(cls, value: str) -> str:
        if len(value) > _COMMENT_MAX:
            raise ValueError("comment is longer than 200 characters")
        return value

    @field_validator("street", "house")
    @classmethod
    def _required_text(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("must not be blank")
        return stripped

    @field_validator("latitude")
    @classmethod
    def _latitude(cls, value: float) -> float:
        if isinstance(value, bool) or not -90 <= value <= 90:
            raise ValueError("latitude is out of range")
        return float(value)

    @field_validator("longitude")
    @classmethod
    def _longitude(cls, value: float) -> float:
        if isinstance(value, bool) or not -180 <= value <= 180:
            raise ValueError("longitude is out of range")
        return float(value)

    @model_validator(mode="after")
    def _iiko_lengths(self) -> "AddressIn":
        error = iiko_address_error(
            self.street,
            self.house,
            self.apartment,
            self.entrance,
            self.floor,
            self.intercom,
        )
        if error is not None:
            raise ValueError(error)
        return self


class AddressOut(BaseModel):
    """One saved address."""

    id: UUID
    title: str
    street: str
    house: str
    apartment: str
    entrance: str
    floor: str
    intercom: str
    comment: str
    latitude: float
    longitude: float
    created_at: datetime
    updated_at: datetime


class AddressList(BaseModel):
    """Saved addresses of this guest and the maximum count."""

    items: list[AddressOut]
    limit: int


def _view(row: Address) -> AddressOut:
    return AddressOut(
        id=row.id,
        title=row.title,
        street=row.street,
        house=row.house,
        apartment=row.apartment,
        entrance=row.entrance,
        floor=row.floor,
        intercom=row.intercom,
        comment=row.comment,
        latitude=row.latitude,
        longitude=row.longitude,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _apply(row: Address, body: AddressIn, now: datetime) -> None:
    row.title = body.title or ""
    row.street = body.street
    row.house = body.house
    row.apartment = body.apartment or ""
    row.entrance = body.entrance or ""
    row.floor = body.floor or ""
    row.intercom = body.intercom or ""
    row.comment = body.comment or ""
    row.latitude = body.latitude
    row.longitude = body.longitude
    row.updated_at = now


async def _require_in_zone(request: Request, body: AddressIn) -> None:
    """Reject an address the place check puts outside the delivery zone.

    ``dishes_total`` and ``time`` stay unset: this request is not an order.
    """
    import httpx

    from app.config import Settings
    from app.iiko.auth import IikoAuth
    from app.main import _load_iiko, app_iiko_cache
    from app.place.schemas import DeliveryCheck
    from app.place.service import load_delivery

    settings: Settings = request.app.state.settings
    client: httpx.AsyncClient = request.app.state.http_client
    auth: IikoAuth = request.app.state.auth
    cache = app_iiko_cache(request.app)
    check = DeliveryCheck(latitude=body.latitude, longitude=body.longitude)

    async def load(
        iiko_client: httpx.AsyncClient,
        token: str,
        iiko_settings: Settings,
    ) -> object:
        return await load_delivery(iiko_client, token, iiko_settings, check, cache)

    loaded = await _load_iiko(auth, client, settings, load, "delivery request failed")
    if not loaded.in_zone:
        raise HTTPException(status_code=422, detail=_OUTSIDE)


async def _owned(session: AsyncSession, user: User, address_id: UUID) -> Address:
    row = await session.get(Address, address_id)
    if row is None or row.user_id != user.id:
        raise HTTPException(status_code=404, detail=_MISSING)
    return row


async def _owned_rows(session: AsyncSession, user: User) -> list[Address]:
    found = await session.scalars(
        select(Address).where(Address.user_id == user.id).order_by(Address.created_at, Address.id)
    )
    return list(found.all())


@router.get("", response_model=AddressList)
async def list_addresses(
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> AddressList:
    """Saved addresses of this guest, oldest first. Does not call iiko."""
    return AddressList(
        items=[_view(row) for row in await _owned_rows(session, user)],
        limit=ADDRESS_LIMIT,
    )


@router.post("", response_model=AddressOut)
async def create_address(
    body: AddressIn,
    request: Request,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> AddressOut:
    """Save an address when the place check says it is inside the zone."""
    if len(await _owned_rows(session, user)) >= ADDRESS_LIMIT:
        raise HTTPException(status_code=422, detail=_LIMIT_REACHED)
    await _require_in_zone(request, body)
    now = datetime.now(timezone.utc)
    row = Address(
        id=uuid4(),
        user_id=user.id,
        street=body.street,
        house=body.house,
        created_at=now,
    )
    _apply(row, body, now)
    session.add(row)
    await session.commit()
    return _view(row)


@router.patch("/{address_id}", response_model=AddressOut)
async def update_address(
    address_id: UUID,
    body: AddressIn,
    request: Request,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> AddressOut:
    """Replace one of this guest's addresses. Another guest's id is 404."""
    row = await _owned(session, user, address_id)
    await _require_in_zone(request, body)
    _apply(row, body, datetime.now(timezone.utc))
    await session.commit()
    return _view(row)


@router.delete("/{address_id}", status_code=204, response_model=None)
async def delete_address(
    address_id: UUID,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    """Delete one of this guest's addresses. Does not call iiko."""
    row = await _owned(session, user, address_id)
    await session.delete(row)
    await session.commit()
    return Response(status_code=204)
