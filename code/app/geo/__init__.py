"""Guest DaData proxy. Included at ``/geo``.

Both methods require a guest JWT. The DaData API key stays on the server.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from app.deps import get_current_user
from app.geo.dadata import reverse_geocode, suggest_address
from app.models import User

router = APIRouter(prefix="/geo", tags=["geo"])


class GeoAddress(BaseModel):
    """One address returned by the DaData proxy."""

    value: str
    street: str
    house: str
    block: str | None
    latitude: float | None
    longitude: float | None


class GeoAddressList(BaseModel):
    """Normalized DaData suggestions. An empty list means DaData found nothing."""

    items: list[GeoAddress]


class ReverseIn(BaseModel):
    """Map pin used only to query DaData."""

    model_config = ConfigDict(extra="forbid")

    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)


class SuggestIn(BaseModel):
    """Address query typed by the guest."""

    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=300)


def _list(items: list[dict[str, object]]) -> GeoAddressList:
    return GeoAddressList(items=[GeoAddress.model_validate(item) for item in items])


@router.post("/reverse", response_model=GeoAddressList)
async def reverse(
    body: ReverseIn,
    request: Request,
    _user: Annotated[User, Depends(get_current_user)],
) -> GeoAddressList:
    """Ask DaData for the house nearest to the pin."""
    items = await reverse_geocode(
        request.app.state.dadata_client,
        request.app.state.settings,
        body.latitude,
        body.longitude,
    )
    return _list(items)


@router.post("/suggest", response_model=GeoAddressList)
async def suggest(
    body: SuggestIn,
    request: Request,
    _user: Annotated[User, Depends(get_current_user)],
) -> GeoAddressList:
    """Ask DaData for Makhachkala address suggestions."""
    query = body.query.strip()
    if not query:
        return GeoAddressList(items=[])
    items = await suggest_address(
        request.app.state.dadata_client,
        request.app.state.settings,
        query,
    )
    return _list(items)
