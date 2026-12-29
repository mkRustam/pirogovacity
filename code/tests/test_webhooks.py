"""POST /iiko/webhook with an in-memory order store. No live iiko."""

import asyncio
import unittest
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import httpx
from fastapi import FastAPI

from app.config import Settings
from app.deps import get_session
from app.iiko.cache import KEY_STOP_LIST, STATE_ATTR, TTL_STOP_LIST_SECONDS, menu_key
from app.iiko.catalog import _stop_items
from app.menu import to_guest_menu
from app.models import Order
from app.webhooks import router

_TOKEN = "webhook-token-value"
_ORDER = uuid.UUID("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")
_USER = uuid.UUID("11111111-2222-4333-8444-555555555555")
_ORG = "15576554-4ecb-4a45-928a-31af7dc91b74"
_FOREIGN_ORG = "aaaaaaaa-bbbb-4ccc-8ddd-ffffffffffff"
_GROUP = "f86c3665-aa92-b42c-01a2-3b6028f2006a"
_MENU_ID = "103037"
_DISH = "e42b9a1b-5fa5-4aba-b36e-1db79889def9"


def _settings(token: str = _TOKEN, organization_id: str | None = None) -> Settings:
    return Settings.model_construct(
        IIKO_BASE_URL="https://api-ru.iiko.services",
        IIKO_APP_ID="app-id-value",
        IIKO_CLIENT_SECRET="client-secret-value",
        IIKO_API_KEY="api-key-value",
        IIKO_ORGANIZATION_ID=organization_id,
        IIKO_PRICE_CATEGORY_ID=None,
        IIKO_TERMINAL_GROUP_ID=None,
        DATABASE_URL="postgresql+asyncpg://test:test@localhost:5432/test",
        JWT_SECRET="test-jwt-secret-with-32-bytes-ok",
        SMSRU_API_ID="",
        IIKO_WEBHOOK_TOKEN=token,
    )


class MemoryStore:
    def __init__(self) -> None:
        self.orders: dict[uuid.UUID, Order] = {}
        self.commits = 0


class MemorySession:
    def __init__(self, store: MemoryStore) -> None:
        self.store = store

    async def get(self, entity: type[object], ident: uuid.UUID, **_kwargs: object) -> object | None:
        if entity is Order:
            return self.store.orders.get(ident)
        raise AssertionError(entity)

    async def commit(self) -> None:
        self.store.commits += 1


class FakeIikoCache:
    """Phase 0 cache contract: invalidate keeps the snapshot, refresh is single-flight."""

    def __init__(self) -> None:
        self.payloads: dict[str, object] = {}
        self.stale: set[str] = set()
        self.invalidate_calls: list[str] = []
        self.refresh_calls = 0
        self.loader_starts = 0
        self.menu_loads = 0
        self._inflight: dict[str, asyncio.Future[None]] = {}

    def seed(self, key: str, payload: object) -> None:
        self.payloads[key] = payload
        self.stale.discard(key)

    def snapshot(self, key: str) -> object | None:
        return self.payloads.get(key)

    async def get_or_load(self, key: str, ttl: float, loader):
        del ttl
        if key in self.payloads and key not in self.stale:
            return self.payloads[key]
        if key.startswith("menu:"):
            self.menu_loads += 1
        payload = await loader()
        self.payloads[key] = payload
        self.stale.discard(key)
        return payload

    def invalidate(self, key: str) -> None:
        self.invalidate_calls.append(key)
        self.stale.add(key)

    async def refresh(self, key: str, loader) -> None:
        inflight = self._inflight.get(key)
        if inflight is not None and not inflight.done():
            await inflight
            return
        self.refresh_calls += 1
        loop = asyncio.get_running_loop()
        done: asyncio.Future[None] = loop.create_future()
        self._inflight[key] = done
        try:
            self.loader_starts += 1
            payload = await loader()
            self.payloads[key] = payload
            self.stale.discard(key)
        finally:
            if not done.done():
                done.set_result(None)


class _Auth:
    async def token(self) -> str:
        return "token-value"

    def invalidate(self) -> None:
        return None


def _raw_stop_list(product_id: str | None = _DISH) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    if product_id is not None:
        items.append({"balance": 0.0, "productId": product_id})
    return {
        "correlationId": "corr-stops",
        "terminalGroupStopLists": [
            {
                "organizationId": _ORG,
                "items": [{"terminalGroupId": _GROUP, "items": items}],
            }
        ],
    }


def _menu_payload() -> dict[str, Any]:
    return {
        "id": _MENU_ID,
        "name": "Гиро",
        "itemsGroups": [
            {
                "id": "group-1",
                "name": "Блюда",
                "items": [
                    {
                        "name": "Классический гиро",
                        "productId": _DISH,
                        "sizePrices": [{"sizeId": "size-a", "price": 350}],
                    }
                ],
            }
        ],
    }


class _Iiko:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.gate = asyncio.Event()
        self.gate.set()
        self.started = asyncio.Event()
        self.stop_payload = _raw_stop_list()

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request.url.path)
        self.started.set()
        await self.gate.wait()
        if request.url.path == "/api/1/organizations":
            return httpx.Response(
                200,
                json={"organizations": [{"id": _ORG, "name": "Мой ресторан"}]},
            )
        if request.url.path == "/api/1/terminal_groups":
            return httpx.Response(
                200,
                json={
                    "correlationId": "corr-groups",
                    "terminalGroups": [
                        {
                            "organizationId": _ORG,
                            "items": [{"id": _GROUP, "name": "Основная группа"}],
                        }
                    ],
                    "terminalGroupsInSleep": [],
                },
            )
        if request.url.path == "/api/1/stop_lists":
            return httpx.Response(200, json=self.stop_payload)
        return httpx.Response(500, json={"errorDescription": f"unexpected {request.url.path}"})


class _Api:
    def __init__(
        self,
        token: str = _TOKEN,
        *,
        organization_id: str | None = None,
        cache: FakeIikoCache | None = None,
        iiko: _Iiko | None = None,
    ) -> None:
        self.store = MemoryStore()
        self.cache = cache
        self.iiko = iiko
        self._iiko_client: httpx.AsyncClient | None = None
        application = FastAPI()
        application.include_router(router)
        application.state.settings = _settings(token, organization_id)
        if cache is not None:
            setattr(application.state, STATE_ATTR, cache)
        store = self.store

        async def session_override():
            yield MemorySession(store)

        application.dependency_overrides[get_session] = session_override
        self.application = application

    async def aclose(self) -> None:
        if self._iiko_client is not None:
            await self._iiko_client.aclose()
            self._iiko_client = None

    def attach_iiko(self) -> None:
        if self.iiko is None:
            self.iiko = _Iiko()
        self._iiko_client = httpx.AsyncClient(transport=httpx.MockTransport(self.iiko))
        self.application.state.http_client = self._iiko_client
        self.application.state.auth = _Auth()

    def add_order(
        self,
        *,
        payment: str = "on_receipt",
        submit_state: str = "pending",
        guest_status: str | None = None,
    ) -> Order:
        order = Order(
            id=_ORDER,
            user_id=_USER,
            fulfillment="pickup",
            submit_state=submit_state,
            guest_status=guest_status,
            iiko_status=None,
            correlation_id="corr",
            comment=None,
            complete_before=None,
            payment=payment,
            dishes_total=Decimal("350.00"),
            delivery_fee=None,
            created_at=datetime.now(timezone.utc),
        )
        self.store.orders[order.id] = order
        return order

    async def post(self, body: object, token: str | None = _TOKEN) -> httpx.Response:
        headers = {}
        if token is not None:
            headers["Authorization"] = token
        transport = httpx.ASGITransport(app=self.application)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.post("/iiko/webhook", json=body, headers=headers)


def _event(status: str = "CookingStarted") -> list[dict[str, object]]:
    return [
        {
            "eventType": "DeliveryOrderUpdate",
            "eventTime": "2026-12-17 15:00:00.000",
            "organizationId": _ORG,
            "correlationId": "99999999-9999-4999-8999-999999999999",
            "eventInfo": {
                "id": str(_ORDER),
                "organizationId": _ORG,
                "timestamp": 1,
                "creationStatus": "Success",
                "order": {"status": status},
            },
        }
    ]


def _stop_event(organization_id: str = _ORG) -> dict[str, object]:
    return {
        "eventType": "StopListUpdate",
        "eventTime": "2026-12-17 15:00:00.000",
        "organizationId": organization_id,
        "correlationId": "88888888-8888-4888-8888-888888888888",
        "eventInfo": {"terminalGroupsStopListsUpdates": [{"id": _GROUP, "isFull": True}]},
    }


async def _wait_until(predicate, timeout: float = 1.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() >= deadline:
            raise AssertionError("condition was not reached")
        await asyncio.sleep(0.01)


class WebhookTests(unittest.IsolatedAsyncioTestCase):
    async def test_update_stores_guest_status_and_returns_200(self) -> None:
        api = _Api()
        order = api.add_order()
        response = await api.post(_event())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(order.submit_state, "accepted")
        self.assertEqual(order.iiko_status, "CookingStarted")
        self.assertEqual(order.guest_status, "Готовится")
        self.assertEqual(api.store.commits, 1)

    async def test_wrong_token_is_401_and_leaves_the_order(self) -> None:
        api = _Api()
        order = api.add_order()
        response = await api.post(_event(), token="other-token-value")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(order.submit_state, "pending")
        self.assertIsNone(order.guest_status)
        self.assertEqual(api.store.commits, 0)

    async def test_empty_token_is_503(self) -> None:
        api = _Api(token="")
        api.add_order()
        response = await api.post(_event(), token="")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(api.store.commits, 0)

    async def test_unknown_order_still_returns_200(self) -> None:
        api = _Api()
        response = await api.post(_event())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(api.store.commits, 0)

    async def test_online_unconfirmed_keeps_paid_not_accepted(self) -> None:
        api = _Api()
        order = api.add_order(
            payment="online",
            submit_state="accepted",
            guest_status="Оплачен",
        )
        response = await api.post(_event("Unconfirmed"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(order.submit_state, "accepted")
        self.assertEqual(order.iiko_status, "Unconfirmed")
        self.assertEqual(order.guest_status, "Оплачен")
        self.assertEqual(api.store.commits, 1)

    async def test_online_success_unconfirmed_sets_paid(self) -> None:
        api = _Api()
        order = api.add_order(payment="online")
        response = await api.post(_event("Unconfirmed"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(order.submit_state, "accepted")
        self.assertEqual(order.guest_status, "Оплачен")


class StopListWebhookTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self) -> None:
        api = getattr(self, "api", None)
        if api is not None:
            await api.aclose()

    def _ready_api(self, cache: FakeIikoCache | None = None) -> _Api:
        fake = FakeIikoCache() if cache is None else cache
        api = _Api(organization_id=_ORG, cache=fake, iiko=_Iiko())
        api.attach_iiko()
        self.api = api
        return api

    async def test_stop_list_update_returns_200_before_background_load_finishes(self) -> None:
        api = self._ready_api()
        assert api.iiko is not None
        api.iiko.gate.clear()
        response = await asyncio.wait_for(api.post([_stop_event()]), timeout=1)
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(api.cache.snapshot(KEY_STOP_LIST) if api.cache else None)
        api.iiko.gate.set()
        await _wait_until(lambda: api.cache is not None and api.cache.snapshot(KEY_STOP_LIST) is not None)

    async def test_handler_does_not_call_iiko(self) -> None:
        api = self._ready_api()
        assert api.iiko is not None
        api.iiko.gate.clear()
        response = await asyncio.wait_for(api.post([_stop_event()]), timeout=1)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(api.iiko.gate.is_set())
        api.iiko.gate.set()
        await _wait_until(lambda: "/api/1/stop_lists" in api.iiko.calls)

    async def test_background_refresh_changes_stopped_flags_without_menu_download(self) -> None:
        cache = FakeIikoCache()
        menu = _menu_payload()
        cached_menu_key = menu_key(_MENU_ID, _ORG, None)
        cache.seed(cached_menu_key, menu)
        cache.seed(KEY_STOP_LIST, _raw_stop_list(product_id=None))
        api = self._ready_api(cache)
        before = to_guest_menu(
            menu,
            _stop_items(_raw_stop_list(product_id=None), _ORG, _GROUP, "token-value", api.application.state.settings),
        )
        self.assertFalse(before.categories[0].items[0].stopped)

        response = await api.post([_stop_event()])
        self.assertEqual(response.status_code, 200)
        await _wait_until(lambda: cache.snapshot(KEY_STOP_LIST) == _raw_stop_list())

        stored_menu = cache.snapshot(cached_menu_key)
        stored_stop = cache.snapshot(KEY_STOP_LIST)
        self.assertIs(stored_menu, menu)
        self.assertIsInstance(stored_stop, dict)
        after = to_guest_menu(
            stored_menu,
            _stop_items(stored_stop, _ORG, _GROUP, "token-value", api.application.state.settings),
        )
        self.assertTrue(after.categories[0].items[0].stopped)
        self.assertEqual(cache.menu_loads, 0)
        assert api.iiko is not None
        self.assertNotIn("/api/menu/v3/by_id", api.iiko.calls)
        self.assertNotIn("/api/2/menu", api.iiko.calls)
        reread = await cache.get_or_load(cached_menu_key, TTL_STOP_LIST_SECONDS, _unexpected_menu_load)
        self.assertIs(reread, menu)

    async def test_repeated_event_does_not_start_parallel_loads(self) -> None:
        api = self._ready_api()
        assert api.iiko is not None
        assert api.cache is not None
        api.iiko.gate.clear()
        first = await asyncio.wait_for(api.post([_stop_event()]), timeout=1)
        self.assertEqual(first.status_code, 200)
        await _wait_until(lambda: api.cache.loader_starts == 1)
        second = await asyncio.wait_for(api.post([_stop_event()]), timeout=1)
        self.assertEqual(second.status_code, 200)
        await asyncio.sleep(0.05)
        self.assertEqual(api.cache.loader_starts, 1)
        self.assertEqual(api.cache.refresh_calls, 1)
        api.iiko.gate.set()
        await _wait_until(lambda: api.cache.snapshot(KEY_STOP_LIST) is not None)
        self.assertEqual(api.cache.loader_starts, 1)

    async def test_wrong_token_on_stop_list_update_is_401(self) -> None:
        api = self._ready_api()
        response = await api.post([_stop_event()], token="other-token-value")
        self.assertEqual(response.status_code, 401)
        assert api.cache is not None
        self.assertEqual(api.cache.invalidate_calls, [])
        assert api.iiko is not None
        self.assertEqual(api.iiko.calls, [])

    async def test_foreign_organization_is_ignored_and_returns_200(self) -> None:
        api = self._ready_api()
        response = await api.post([_stop_event(_FOREIGN_ORG)])
        self.assertEqual(response.status_code, 200)
        assert api.cache is not None
        self.assertEqual(api.cache.invalidate_calls, [])
        await asyncio.sleep(0.05)
        assert api.iiko is not None
        self.assertEqual(api.iiko.calls, [])

    async def test_several_stop_list_updates_invalidate_and_load_once(self) -> None:
        api = self._ready_api()
        response = await api.post([_stop_event(), _stop_event()])
        self.assertEqual(response.status_code, 200)
        assert api.cache is not None
        await _wait_until(lambda: api.cache.snapshot(KEY_STOP_LIST) is not None)
        self.assertEqual(api.cache.invalidate_calls, [KEY_STOP_LIST])
        self.assertEqual(api.cache.loader_starts, 1)

    async def test_missing_cache_still_returns_200(self) -> None:
        api = _Api(organization_id=_ORG)
        self.api = api
        response = await api.post([_stop_event()])
        self.assertEqual(response.status_code, 200)

    async def test_delivery_order_update_still_runs_before_200(self) -> None:
        api = self._ready_api()
        order = api.add_order()
        response = await api.post(_event() + [_stop_event()])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(order.submit_state, "accepted")
        self.assertEqual(order.guest_status, "Готовится")
        self.assertEqual(api.store.commits, 1)
        assert api.cache is not None
        await _wait_until(lambda: api.cache.snapshot(KEY_STOP_LIST) is not None)

    async def test_invalidate_keeps_previous_stop_list_snapshot(self) -> None:
        cache = FakeIikoCache()
        previous = _raw_stop_list(product_id=None)
        cache.seed(KEY_STOP_LIST, previous)
        api = self._ready_api(cache)
        assert api.iiko is not None
        api.iiko.gate.clear()
        response = await api.post([_stop_event()])
        self.assertEqual(response.status_code, 200)
        self.assertIs(cache.snapshot(KEY_STOP_LIST), previous)
        self.assertIn(KEY_STOP_LIST, cache.stale)
        api.iiko.gate.set()
        await _wait_until(lambda: cache.snapshot(KEY_STOP_LIST) == _raw_stop_list())


async def _unexpected_menu_load() -> dict[str, Any]:
    raise AssertionError("menu must not be downloaded again")
