"""POST /iiko/webhook with an in-memory order store. No live iiko."""

import unittest
import uuid
from datetime import datetime, timezone
from decimal import Decimal

import httpx
from fastapi import FastAPI

from app.config import Settings
from app.deps import get_session
from app.models import Order
from app.webhooks import router

_TOKEN = "webhook-token-value"
_ORDER = uuid.UUID("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")
_USER = uuid.UUID("11111111-2222-4333-8444-555555555555")


def _settings(token: str = _TOKEN) -> Settings:
    return Settings.model_construct(
        IIKO_BASE_URL="https://api-ru.iiko.services",
        IIKO_APP_ID="app-id-value",
        IIKO_CLIENT_SECRET="client-secret-value",
        IIKO_API_KEY="api-key-value",
        IIKO_ORGANIZATION_ID=None,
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


class _Api:
    def __init__(self, token: str = _TOKEN) -> None:
        self.store = MemoryStore()
        application = FastAPI()
        application.include_router(router)
        application.state.settings = _settings(token)
        store = self.store

        async def session_override():
            yield MemorySession(store)

        application.dependency_overrides[get_session] = session_override
        self.application = application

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
            "organizationId": "15576554-4ecb-4a45-928a-31af7dc91b74",
            "correlationId": "99999999-9999-4999-8999-999999999999",
            "eventInfo": {
                "id": str(_ORDER),
                "organizationId": "15576554-4ecb-4a45-928a-31af7dc91b74",
                "timestamp": 1,
                "creationStatus": "Success",
                "order": {"status": status},
            },
        }
    ]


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
