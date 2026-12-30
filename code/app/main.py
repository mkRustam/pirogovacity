"""Guest HTTP API.

Settings, the async database engine, the iiko HTTP client, the
confirmation HTTP client, and the iiko cache are created when the process
starts, not when this module is imported. ``app.state`` holds
``settings``, ``http_client``, ``confirmation_client``, ``confirmation``,
``auth``, ``engine``, ``session_factory``, and ``iiko_cache``.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, TypeVar

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError

from app.auth import router as auth_router
from app.geo import router as geo_router
from app.auth.confirmation import build_confirmation_service
from app.config import Settings, get_settings
from app.db import make_engine, make_session_factory
from app.iiko.auth import IikoAuth
from app.iiko.cache import STATE_ATTR, IikoCache, create_iiko_cache
from app.iiko.catalog import (
    MARKET_MENU_ID,
    _load_menu_payload,
    _load_menus_list,
    _load_organizations,
    _load_stop_list_payload,
    _load_terminal_groups,
    _read_external_menus,
    _select_organization,
    _select_price_category,
    _select_terminal_group,
    fetch_menus,
    fetch_service_menu,
    fetch_services,
    fetch_stop_list,
)
from app.iiko.errors import IikoError
from app.me.addresses import router as addresses_router
from app.me.profile import router as profile_router
from app.menu import GuestMenu, ServiceItem, ServiceList, to_guest_menu
from app.orders.active import router as active_order_router
from app.orders.create import router as create_order_router
from app.orders.history import router as history_router
from app.place import router as place_router
from app.place.service import _load_restrictions
from app.search import SearchHit, query_is_blank, search_dishes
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


class SearchList(BaseModel):
    """Guest search hits."""

    items: list[SearchHit]


def app_iiko_cache(app: FastAPI) -> IikoCache | None:
    """Return the process cache, or None when a test app omitted it."""
    cache = getattr(app.state, STATE_ATTR, None)
    if isinstance(cache, IikoCache):
        return cache
    return None


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    client = httpx.AsyncClient(
        base_url=settings.IIKO_BASE_URL,
        timeout=_TIMEOUT_SECONDS,
    )
    yookassa_client = httpx.AsyncClient(timeout=_TIMEOUT_SECONDS)
    confirmation_client = httpx.AsyncClient(timeout=_TIMEOUT_SECONDS)
    dadata_client = httpx.AsyncClient(
        base_url="https://suggestions.dadata.ru",
        timeout=_TIMEOUT_SECONDS,
    )
    timeout_task: asyncio.Task[None] | None = None
    try:
        engine = make_engine(settings.DATABASE_URL)
        app.state.settings = settings
        app.state.http_client = client
        app.state.yookassa_client = yookassa_client
        app.state.confirmation_client = confirmation_client
        app.state.dadata_client = dadata_client
        app.state.confirmation = build_confirmation_service(settings, confirmation_client)
        app.state.auth = IikoAuth(client, settings)
        app.state.engine = engine
        app.state.session_factory = make_session_factory(engine)
        app.state.iiko_cache = create_iiko_cache()
        await _warmup_iiko_cache(app)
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
                try:
                    await confirmation_client.aclose()
                finally:
                    try:
                        await dadata_client.aclose()
                    finally:
                        engine = getattr(app.state, "engine", None)
                        if engine is not None:
                            await engine.dispose()


app = FastAPI(lifespan=lifespan)
app.include_router(place_router)
app.include_router(geo_router)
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
    cache = app_iiko_cache(request.app)

    async def load(
        iiko_client: httpx.AsyncClient,
        token: str,
        iiko_settings: Settings,
    ):
        return await fetch_services(iiko_client, token, iiko_settings, cache)

    listed = await _load_iiko(auth, client, settings, load, "services request failed")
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
    cache = app_iiko_cache(request.app)

    async def load(
        iiko_client: httpx.AsyncClient,
        token: str,
        iiko_settings: Settings,
    ):
        return await fetch_service_menu(
            iiko_client,
            token,
            iiko_settings,
            service_id,
            cache,
        )

    source = await _load_iiko(auth, client, settings, load, "menu request failed")
    if source is None:
        raise HTTPException(status_code=404, detail="service not found")
    return to_guest_menu(source.menu, source.stop_items)


@app.get("/market/menu", response_model=GuestMenu)
async def get_market_menu(request: Request) -> GuestMenu:
    settings: Settings = request.app.state.settings
    client: httpx.AsyncClient = request.app.state.http_client
    auth: IikoAuth = request.app.state.auth
    cache = app_iiko_cache(request.app)

    async def load(
        iiko_client: httpx.AsyncClient,
        token: str,
        iiko_settings: Settings,
    ):
        return await fetch_service_menu(
            iiko_client,
            token,
            iiko_settings,
            MARKET_MENU_ID,
            cache,
        )

    source = await _load_iiko(auth, client, settings, load, "menu request failed")
    if source is None:
        raise HTTPException(status_code=404, detail="market menu not found")
    return to_guest_menu(source.menu, source.stop_items)


@app.get("/search", response_model=SearchList)
async def get_search(
    request: Request,
    q: str | None = None,
    service_id: str | None = None,
) -> SearchList:
    """Search cached menus. Public, like the other catalog routes."""
    if query_is_blank(q):
        raise HTTPException(status_code=422, detail="q is required")
    wanted = None if service_id is None else service_id.strip() or None
    settings: Settings = request.app.state.settings
    client: httpx.AsyncClient = request.app.state.http_client
    auth: IikoAuth = request.app.state.auth
    cache = app_iiko_cache(request.app)

    async def load(
        iiko_client: httpx.AsyncClient,
        token: str,
        iiko_settings: Settings,
    ):
        source = await fetch_menus(
            iiko_client,
            token,
            iiko_settings,
            None if wanted is None else [wanted],
            cache,
        )
        if wanted is not None and wanted not in source.known_ids:
            return None
        return search_dishes(source.menus, source.stop_items, q, wanted)

    hits = await _load_iiko(auth, client, settings, load, "search request failed")
    if hits is None:
        raise HTTPException(status_code=404, detail="service not found")
    return SearchList(items=hits)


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


async def _warmup_iiko_cache(app: FastAPI) -> None:
    """Fill the empty process cache. Failures are logged and do not stop startup.

    Order: organizations, menus list, terminal groups, every menu from the
    list, stop-list, delivery restrictions.
    """
    cache = app_iiko_cache(app)
    if cache is None:
        return
    settings: Settings = app.state.settings
    client: httpx.AsyncClient = app.state.http_client
    auth: IikoAuth = app.state.auth
    loaded: dict[str, Any] = {}

    async def load_organizations(
        iiko_client: httpx.AsyncClient,
        token: str,
        iiko_settings: Settings,
    ) -> None:
        body = await _load_organizations(iiko_client, token, iiko_settings, cache)
        loaded["organization_id"] = _select_organization(body, token, iiko_settings)

    async def load_menus(
        iiko_client: httpx.AsyncClient,
        token: str,
        iiko_settings: Settings,
    ) -> None:
        body = await _load_menus_list(iiko_client, token, iiko_settings, cache)
        loaded["menus"] = _read_external_menus(body, token, iiko_settings)
        loaded["price_category_id"] = _select_price_category(body, token, iiko_settings)

    async def load_terminal_groups(
        iiko_client: httpx.AsyncClient,
        token: str,
        iiko_settings: Settings,
    ) -> None:
        organization_id = loaded.get("organization_id")
        if not isinstance(organization_id, str):
            return
        body = await _load_terminal_groups(
            iiko_client,
            token,
            iiko_settings,
            cache,
            organization_id,
        )
        loaded["terminal_group_id"] = _select_terminal_group(
            body,
            organization_id,
            token,
            iiko_settings,
        )

    await _warmup_step(auth, client, settings, load_organizations, "iiko cache warmup: organizations failed")
    await _warmup_step(auth, client, settings, load_menus, "iiko cache warmup: menus list failed")
    await _warmup_step(
        auth,
        client,
        settings,
        load_terminal_groups,
        "iiko cache warmup: terminal groups failed",
    )

    organization_id = loaded.get("organization_id")
    price_category_id = loaded.get("price_category_id")
    menus = loaded.get("menus") or []
    if isinstance(organization_id, str):
        for item in menus:
            menu_id = item.id

            async def load_menu(
                iiko_client: httpx.AsyncClient,
                token: str,
                iiko_settings: Settings,
                *,
                current_id: str = menu_id,
            ) -> None:
                category = price_category_id if isinstance(price_category_id, str) else None
                await _load_menu_payload(
                    iiko_client,
                    token,
                    iiko_settings,
                    cache,
                    current_id,
                    organization_id,
                    category,
                )

            await _warmup_step(
                auth,
                client,
                settings,
                load_menu,
                f"iiko cache warmup: menu {menu_id} failed",
            )

    terminal_group_id = loaded.get("terminal_group_id")
    if isinstance(organization_id, str) and isinstance(terminal_group_id, str):

        async def load_stop_list(
            iiko_client: httpx.AsyncClient,
            token: str,
            iiko_settings: Settings,
        ) -> None:
            await _load_stop_list_payload(
                iiko_client,
                token,
                iiko_settings,
                cache,
                organization_id,
                terminal_group_id,
            )

        await _warmup_step(
            auth,
            client,
            settings,
            load_stop_list,
            "iiko cache warmup: stop-list failed",
        )

    if isinstance(organization_id, str):

        async def load_restrictions(
            iiko_client: httpx.AsyncClient,
            token: str,
            iiko_settings: Settings,
        ) -> None:
            await _load_restrictions(
                iiko_client,
                token,
                iiko_settings,
                organization_id,
                cache,
            )

        await _warmup_step(
            auth,
            client,
            settings,
            load_restrictions,
            "iiko cache warmup: delivery restrictions failed",
        )


async def _warmup_step(
    auth: IikoAuth,
    client: httpx.AsyncClient,
    settings: Settings,
    load: Callable[[httpx.AsyncClient, str, Settings], Awaitable[_T]],
    failure: str,
) -> None:
    try:
        await _load_iiko(auth, client, settings, load, failure)
    except Exception:
        _LOG.exception("%s", failure)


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
                cache=app_iiko_cache(app),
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
    cache = app_iiko_cache(request.app)

    async def load(
        iiko_client: httpx.AsyncClient,
        token: str,
        iiko_settings: Settings,
    ):
        return await fetch_stop_list(iiko_client, token, iiko_settings, cache)

    return await _load_iiko(auth, client, settings, load, "stop list request failed")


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
