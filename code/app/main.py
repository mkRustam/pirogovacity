"""Guest HTTP API.

Settings, the async database engine, and the iiko HTTP client are created
when the process starts, not when this module is imported. ``app.state``
holds ``settings``, ``http_client``, ``auth``, ``engine``, and
``session_factory``.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import AsyncIterator, TypeVar

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from app.auth import router as auth_router
from app.config import Settings, get_settings
from app.db import make_engine, make_session_factory
from app.iiko.auth import IikoAuth
from app.iiko.catalog import MARKET_MENU_ID, fetch_service_menu, fetch_services, fetch_stop_list
from app.iiko.errors import IikoError
from app.me.addresses import router as addresses_router
from app.me.profile import router as profile_router
from app.menu import GuestMenu, ServiceItem, ServiceList, to_guest_menu
from app.orders.active import router as active_order_router
from app.orders.create import router as create_order_router
from app.orders.history import router as history_router
from app.place import router as place_router
from app.webhooks import router as webhook_router
from app.yookassa_webhook import router as yookassa_webhook_router
from app.stop_list import (
    StopList,
    StopMatch,
    StopMatchBatch,
    StopQuery,
    StopQueryBatch,
    check_stop,
    check_stops,
    to_stop_list,
)

_TIMEOUT_SECONDS = 30.0
_BAD_GATEWAY = 502
_TIMEOUT_POLL_SECONDS = 30.0
_T = TypeVar("_T")
_LOG = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    client = httpx.AsyncClient(
        base_url=settings.IIKO_BASE_URL,
        timeout=_TIMEOUT_SECONDS,
    )
    yookassa_client = httpx.AsyncClient(timeout=_TIMEOUT_SECONDS)
    timeout_task: asyncio.Task[None] | None = None
    try:
        engine = make_engine(settings.DATABASE_URL)
        app.state.settings = settings
        app.state.http_client = client
        app.state.yookassa_client = yookassa_client
        app.state.auth = IikoAuth(client, settings)
        app.state.engine = engine
        app.state.session_factory = make_session_factory(engine)
        timeout_task = asyncio.create_task(_online_timeout_loop(app))
        yield
    finally:
        if timeout_task is not None:
            timeout_task.cancel()
            try:
                await timeout_task
            except asyncio.CancelledError:
                pass
        try:
            await client.aclose()
        finally:
            try:
                await yookassa_client.aclose()
            finally:
                engine = getattr(app.state, "engine", None)
                if engine is not None:
                    await engine.dispose()


app = FastAPI(lifespan=lifespan)
app.include_router(place_router)
app.include_router(auth_router)
app.include_router(profile_router)
app.include_router(addresses_router)
app.include_router(create_order_router)
app.include_router(active_order_router)
app.include_router(history_router)
app.include_router(webhook_router)
app.include_router(yookassa_webhook_router)


@app.exception_handler(IikoError)
async def iiko_error_handler(_request: Request, exc: IikoError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status,
        content={
            "message": exc.message,
            "correlation_id": exc.correlation_id,
        },
    )


@app.get("/services", response_model=ServiceList)
async def get_services(request: Request) -> ServiceList:
    settings: Settings = request.app.state.settings
    client: httpx.AsyncClient = request.app.state.http_client
    auth: IikoAuth = request.app.state.auth
    listed = await _load_iiko(auth, client, settings, fetch_services, "services request failed")
    return ServiceList(
        items=[
            ServiceItem(id=item.id, name=item.name)
            for item in listed
            if item.id != MARKET_MENU_ID
        ]
    )


@app.get("/services/{service_id}/menu", response_model=GuestMenu)
async def get_service_menu(service_id: str, request: Request) -> GuestMenu:
    settings: Settings = request.app.state.settings
    client: httpx.AsyncClient = request.app.state.http_client
    auth: IikoAuth = request.app.state.auth

    async def load(
        iiko_client: httpx.AsyncClient,
        token: str,
        iiko_settings: Settings,
    ):
        return await fetch_service_menu(iiko_client, token, iiko_settings, service_id)

    source = await _load_iiko(auth, client, settings, load, "menu request failed")
    if source is None:
        raise HTTPException(status_code=404, detail="service not found")
    return to_guest_menu(source.menu, source.stop_items)


@app.get("/market/menu", response_model=GuestMenu)
async def get_market_menu(request: Request) -> GuestMenu:
    settings: Settings = request.app.state.settings
    client: httpx.AsyncClient = request.app.state.http_client
    auth: IikoAuth = request.app.state.auth

    async def load(
        iiko_client: httpx.AsyncClient,
        token: str,
        iiko_settings: Settings,
    ):
        return await fetch_service_menu(iiko_client, token, iiko_settings, MARKET_MENU_ID)

    source = await _load_iiko(auth, client, settings, load, "menu request failed")
    if source is None:
        raise HTTPException(status_code=404, detail="market menu not found")
    return to_guest_menu(source.menu, source.stop_items)


@app.get("/stop-list", response_model=StopList)
async def get_stop_list(request: Request) -> StopList:
    """Return the stop-list without loading the menu."""
    rows = await _load_stop_rows(request)
    return to_stop_list(rows)


@app.get("/stop-list/{product_id}", response_model=StopMatch)
async def get_stop_match(
    product_id: str,
    request: Request,
    size_id: str | None = None,
) -> StopMatch:
    """Check whether one dish is in the stop-list."""
    query = _stop_query(product_id, size_id)
    rows = await _load_stop_rows(request)
    return check_stop(query, rows)


@app.post("/stop-list/check", response_model=StopMatchBatch)
async def check_stop_list(body: StopQueryBatch, request: Request) -> StopMatchBatch:
    """Check whether several dishes are in the stop-list."""
    rows = await _load_stop_rows(request)
    return check_stops(body.items, rows)


async def _online_timeout_loop(app: FastAPI) -> None:
    """Every poll, GET unpaid online payments and cancel only when unpaid."""
    from app.orders.timeout import run_timeout_pass

    while True:
        try:
            await run_timeout_pass(
                app.state.session_factory,
                settings=app.state.settings,
                iiko_client=app.state.http_client,
                yookassa_client=app.state.yookassa_client,
                auth=app.state.auth,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOG.exception("online payment timeout pass failed")
        await asyncio.sleep(_TIMEOUT_POLL_SECONDS)


def _stop_query(product_id: str, size_id: str | None) -> StopQuery:
    try:
        return StopQuery(product_id=product_id, size_id=size_id)
    except ValidationError:
        raise HTTPException(status_code=422, detail="product_id is required") from None


async def _load_stop_rows(request: Request) -> list[dict]:
    settings: Settings = request.app.state.settings
    client: httpx.AsyncClient = request.app.state.http_client
    auth: IikoAuth = request.app.state.auth
    return await _load_iiko(auth, client, settings, fetch_stop_list, "stop list request failed")


async def _load_iiko(
    auth: IikoAuth,
    client: httpx.AsyncClient,
    settings: Settings,
    load: Callable[[httpx.AsyncClient, str, Settings], Awaitable[_T]],
    failure: str,
) -> _T:
    """Call iiko, retrying once when it rejects the token."""
    try:
        token = await auth.token()
        try:
            return await load(client, token, settings)
        except IikoError as exc:
            if exc.status != 401:
                raise
            auth.invalidate()
            token = await auth.token()
            return await load(client, token, settings)
    except IikoError:
        raise
    except Exception:
        raise IikoError(failure, status=_BAD_GATEWAY) from None
