"""Place routes. Included at ``/place``."""

import httpx
from fastapi import APIRouter, Request

from app.config import Settings
from app.iiko.auth import IikoAuth
from app.place.schemas import DeliveryCheck
from app.place.schemas import DeliveryQuote
from app.place.schemas import PaymentTypesView
from app.place.schemas import PickupPointsView
from app.place.schemas import PlaceView
from app.place.service import checkout_payment_types
from app.place.service import load_delivery
from app.place.service import load_pickup_points
from app.place.service import load_place

router = APIRouter(prefix="/place", tags=["place"])


@router.get("", response_model=PlaceView)
async def get_place(request: Request) -> PlaceView:
    """Name, address, coordinates, opening hours, and 30-minute slots."""
    from app.main import _load_iiko, app_iiko_cache

    settings: Settings = request.app.state.settings
    client: httpx.AsyncClient = request.app.state.http_client
    auth: IikoAuth = request.app.state.auth
    cache = app_iiko_cache(request.app)

    async def load(
        iiko_client: httpx.AsyncClient,
        token: str,
        iiko_settings: Settings,
    ) -> PlaceView:
        return await load_place(iiko_client, token, iiko_settings, cache)

    return await _load_iiko(auth, client, settings, load, "place request failed")


@router.get("/pickup-points", response_model=PickupPointsView)
async def get_pickup_points(request: Request) -> PickupPointsView:
    """Pickup points: organization name, restaurant address, and coordinates."""
    from app.main import _load_iiko, app_iiko_cache

    settings: Settings = request.app.state.settings
    client: httpx.AsyncClient = request.app.state.http_client
    auth: IikoAuth = request.app.state.auth
    cache = app_iiko_cache(request.app)

    async def load(
        iiko_client: httpx.AsyncClient,
        token: str,
        iiko_settings: Settings,
    ) -> PickupPointsView:
        return await load_pickup_points(iiko_client, token, iiko_settings, cache)

    return await _load_iiko(
        auth,
        client,
        settings,
        load,
        "pickup points request failed",
    )


@router.post("/delivery", response_model=DeliveryQuote)
async def check_delivery(body: DeliveryCheck, request: Request) -> DeliveryQuote:
    """Whether courier delivery is possible, and the delivery fee."""
    from app.main import _load_iiko, app_iiko_cache

    settings: Settings = request.app.state.settings
    client: httpx.AsyncClient = request.app.state.http_client
    auth: IikoAuth = request.app.state.auth
    cache = app_iiko_cache(request.app)

    async def load(
        iiko_client: httpx.AsyncClient,
        token: str,
        iiko_settings: Settings,
    ) -> DeliveryQuote:
        return await load_delivery(iiko_client, token, iiko_settings, body, cache)

    return await _load_iiko(auth, client, settings, load, "delivery request failed")


@router.get("/payment-types", response_model=PaymentTypesView)
async def get_payment_types(request: Request) -> PaymentTypesView:
    """Checkout methods the guest can choose: on_receipt, and online when it is open."""
    settings: Settings = request.app.state.settings
    return checkout_payment_types(settings)
