"""Online checkout, timeout, YooKassa GET, and the paid path. HTTP is substituted."""

from __future__ import annotations

import json
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI

from app.config import Settings
from app.deps import get_session
from app.iiko.cache import create_iiko_cache
from app.iiko.errors import IikoError
from app.main import iiko_error_handler
from app.models import Address, Order, OrderItem, User
from app.orders.create import router as create_order_router
from app.orders.paid import fulfill_paid_order
from app.orders.timeout import expire_due_online_orders
from app.tokens import issue_access_token
from app.yookassa_webhook import router as yookassa_webhook_router

ORG = "15576554-4ecb-4a45-928a-31af7dc91b74"
GROUP = "f86c3665-aa92-b42c-01a2-3b6028f2006a"
DISH = "11111111-1111-4111-8111-111111111111"
SIZE = "22222222-2222-4222-8222-222222222222"
FEE = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
PAY_TYPE = "33333333-3333-4333-8333-333333333333"
CORR = "99999999-9999-4999-8999-999999999999"
PAYMENT = "pay-11111111-1111-4111-8111-111111111111"
_SECRET = "test-jwt-secret-with-32-bytes-ok"
_SERVER = Path(__file__).resolve().parents[1]
_CREATE = "/api/1/deliveries/create"
_NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
_EXPIRED = _NOW - timedelta(minutes=16)
_MOSCOW = ZoneInfo("Europe/Moscow")
_OPEN = datetime(2026, 12, 17, 15, 0, tzinfo=_MOSCOW)
_RETURN_URL = "https://pirogova.example/return"
_CONFIRMATION_URL = "https://yoomoney.example/pay"


def _settings() -> Settings:
    return Settings.model_construct(
        IIKO_BASE_URL="https://api-ru.iiko.services",
        IIKO_APP_ID="app-id-value",
        IIKO_CLIENT_SECRET="client-secret-value",
        IIKO_API_KEY="api-key-value",
        IIKO_ORGANIZATION_ID=None,
        IIKO_PRICE_CATEGORY_ID=None,
        IIKO_TERMINAL_GROUP_ID=None,
        DATABASE_URL="postgresql+asyncpg://test:test@localhost:5432/test",
        JWT_SECRET=_SECRET,
        SMSRU_API_ID="",
        YOOKASSA_SHOP_ID="shop-id",
        YOOKASSA_SECRET_KEY="secret-key-value",
        YOOKASSA_RETURN_URL="https://pirogova.example/return",
        IIKO_ONLINE_PAYMENT_TYPE_ID=PAY_TYPE,
    )


class _Auth:
    async def token(self) -> str:
        return "token-value"

    def invalidate(self) -> None:
        return None


class _Rows:
    def __init__(self, rows: list[object]) -> None:
        self._rows = rows

    def all(self) -> list[object]:
        return list(self._rows)


class MemoryStore:
    def __init__(self) -> None:
        self.users: dict[uuid.UUID, User] = {}
        self.orders: dict[uuid.UUID, Order] = {}
        self.items: dict[uuid.UUID, list[OrderItem]] = {}
        self.commits = 0


class MemorySession:
    def __init__(self, store: MemoryStore) -> None:
        self.store = store

    async def get(self, entity: type[object], ident: uuid.UUID, **_kwargs: object) -> object | None:
        if entity is User:
            return self.store.users.get(ident)
        if entity is Order:
            return self.store.orders.get(ident)
        raise AssertionError(entity)

    async def scalar(self, statement: object) -> object | None:
        rows = await self._select(statement)
        return rows[0] if rows else None

    async def scalars(self, statement: object) -> _Rows:
        return _Rows(await self._select(statement))

    async def refresh(self, _obj: object) -> None:
        return None

    async def commit(self) -> None:
        self.store.commits += 1

    async def _select(self, statement: object) -> list[object]:
        entity = statement.column_descriptions[0]["entity"]  # type: ignore[attr-defined]
        if entity is Order:
            return list(self.store.orders.values())
        if entity is OrderItem:
            rows: list[OrderItem] = []
            for items in self.store.items.values():
                rows.extend(items)
            rows.sort(key=lambda row: row.id)
            return rows
        raise AssertionError(entity)


class _Iiko:
    def __init__(
        self,
        *,
        stopped: bool = False,
        fail_create: bool = False,
        payment_kind: str = "Card",
        missing_payment_type: bool = False,
        dish_price: int | float = 350,
        delivery_fee: int | float = 150,
    ) -> None:
        self.stopped = stopped
        self.fail_create = fail_create
        self.payment_kind = payment_kind
        self.missing_payment_type = missing_payment_type
        self.dish_price = dish_price
        self.delivery_fee = delivery_fee
        self.calls: list[tuple[str, dict | None]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.url.path, body))
        if self.fail_create and request.url.path == _CREATE:
            return httpx.Response(500, json={"errorDescription": "create failed"})
        payload = _iiko_payload(
            request.url.path,
            stopped=self.stopped,
            payment_kind=self.payment_kind,
            missing_payment_type=self.missing_payment_type,
            dish_price=self.dish_price,
            delivery_fee=self.delivery_fee,
        )
        if payload is None:
            return httpx.Response(500, json={"errorDescription": f"unexpected {request.url.path}"})
        return httpx.Response(200, json=payload)

    def paths(self) -> list[str]:
        return [path for path, _body in self.calls]

    def bodies(self, path: str) -> list[dict | None]:
        return [body for called, body in self.calls if called == path]


class _YooKassa:
    def __init__(
        self,
        *,
        status: str | None = "pending",
        fail_get: bool = False,
        order_id: uuid.UUID | None = None,
        refund_fail_times: int = 0,
        amount: str = "350.00",
    ) -> None:
        self.status = status
        self.fail_get = fail_get
        self.order_id = order_id
        self.refund_fail_times = refund_fail_times
        self.amount = amount
        self.calls: list[tuple[str, str, dict | None, str | None]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        key = request.headers.get("Idempotence-Key")
        self.calls.append((request.method, request.url.path, body, key))
        if request.method == "GET" and request.url.path.startswith("/v3/payments/"):
            if self.fail_get:
                return httpx.Response(500, json={"type": "error"})
            payment_id = request.url.path.rsplit("/", 1)[-1]
            payload = {
                "id": payment_id,
                "status": self.status,
                "amount": {"value": self.amount, "currency": "RUB"},
                "metadata": {"order_id": str(self.order_id) if self.order_id else ""},
            }
            return httpx.Response(200, json=payload)
        if request.method == "POST" and request.url.path == "/v3/refunds":
            if self.refund_fail_times > 0:
                self.refund_fail_times -= 1
                return httpx.Response(500, json={"type": "error"})
            return httpx.Response(200, json={"id": "refund-1", "status": "succeeded"})
        if request.method == "POST" and request.url.path == "/v3/payments":
            return httpx.Response(
                200,
                json={
                    "id": PAYMENT,
                    "status": "pending",
                    "confirmation": {
                        "type": "redirect",
                        "confirmation_url": "https://yoomoney.example/pay",
                    },
                },
            )
        return httpx.Response(500, json={"type": "error"})

    def gets(self) -> int:
        return sum(
            1
            for method, path, _body, _key in self.calls
            if method == "GET" and path.startswith("/v3/payments/")
        )

    def refunds(self) -> list[dict | None]:
        return [
            body
            for method, path, body, _key in self.calls
            if method == "POST" and path == "/v3/refunds"
        ]

    def refund_calls(self) -> list[tuple[dict | None, str | None]]:
        return [
            (body, key)
            for method, path, body, key in self.calls
            if method == "POST" and path == "/v3/refunds"
        ]


def _iiko_payload(
    path: str,
    *,
    stopped: bool,
    payment_kind: str = "Card",
    missing_payment_type: bool = False,
    dish_price: int | float = 350,
    delivery_fee: int | float = 150,
) -> dict | None:
    if path == "/api/1/organizations":
        return {
            "correlationId": "corr-org",
            "organizations": [
                {
                    "id": ORG,
                    "name": "Пирогова City",
                    "restaurantAddress": "Махачкала, ул. Пример, 1",
                    "addressFormatType": "City",
                }
            ],
        }
    if path == "/api/1/delivery_restrictions":
        return {
            "correlationId": "corr-restrictions",
            "deliveryRestrictions": [
                {
                    "organizationId": ORG,
                    "useSameWorkTimeInterval": True,
                    "defaultFrom": 600,
                    "defaultTo": 1380,
                    "useSameRestrictionsOnAllWeek": True,
                    "defaultDeliveryServiceProductId": FEE,
                    "restrictions": [],
                }
            ],
        }
    if path == "/api/1/delivery_restrictions/allowed":
        return {
            "correlationId": "corr-allowed",
            "isAllowed": True,
            "rejectCause": None,
            "addressExternalId": None,
            "location": None,
            "allowedItems": [
                {
                    "terminalGroupId": GROUP,
                    "organizationId": ORG,
                    "deliveryDurationInMinutes": 45,
                    "zone": "Центр",
                    "deliveryServiceProductId": FEE,
                }
            ],
            "rejectedItems": [],
        }
    if path == "/api/2/menu":
        return {
            "correlationId": "corr-menus",
            "externalMenus": [{"id": "menu-ext", "name": "Внешнее"}],
            "priceCategories": [],
        }
    if path == "/api/1/terminal_groups":
        return {
            "correlationId": "corr-groups",
            "terminalGroups": [
                {"organizationId": ORG, "items": [{"id": GROUP, "name": "Основная группа"}]}
            ],
            "terminalGroupsInSleep": [],
        }
    if path == "/api/menu/v3/by_id":
        return {
            "id": "menu-1",
            "name": "Меню",
            "itemsGroups": [
                {
                    "id": "group-1",
                    "name": "Пирогова City",
                    "items": [
                        {
                            "name": "Классический гиро",
                            "productId": DISH,
                            "sizePrices": [
                                {"sizeId": SIZE, "price": dish_price, "isDefault": True}
                            ],
                        }
                    ],
                },
                {
                    "id": "group-fee",
                    "name": "Сервис",
                    "isHidden": True,
                    "items": [
                        {
                            "name": "Доставка",
                            "productId": FEE,
                            "isHidden": True,
                            "sizePrices": [{"price": delivery_fee, "isDefault": True}],
                        }
                    ],
                },
            ],
        }
    if path == "/api/1/stop_lists":
        rows: list[dict] = []
        if stopped:
            rows.append({"balance": 0.0, "productId": DISH, "sku": "00003"})
        return {
            "correlationId": "corr-stops",
            "terminalGroupStopLists": [
                {
                    "organizationId": ORG,
                    "items": [{"terminalGroupId": GROUP, "items": rows}],
                }
            ],
        }
    if path == "/api/1/payment_types":
        rows: list[dict] = []
        if not missing_payment_type:
            rows.append(
                {
                    "id": PAY_TYPE,
                    "name": "Онлайн",
                    "paymentTypeKind": payment_kind,
                    "isDeleted": False,
                    "applicableMarketingCampaigns": [],
                    "terminalGroups": [],
                }
            )
        return {
            "correlationId": "corr-pay",
            "paymentTypes": rows,
        }
    if path == _CREATE:
        return {"correlationId": CORR, "orderInfo": {"id": "ignored"}}
    return None


class _Stand:
    def __init__(
        self,
        *,
        stopped: bool = False,
        yoo_status: str | None = "pending",
        fail_get: bool = False,
        fail_create: bool = False,
        refund_fail_times: int = 0,
        payment_kind: str = "Card",
        missing_payment_type: bool = False,
        payment_type_id: str = PAY_TYPE,
    ) -> None:
        self.store = MemoryStore()
        self.iiko = _Iiko(
            stopped=stopped,
            fail_create=fail_create,
            payment_kind=payment_kind,
            missing_payment_type=missing_payment_type,
        )
        self.yoo = _YooKassa(
            status=yoo_status,
            fail_get=fail_get,
            refund_fail_times=refund_fail_times,
        )
        self.settings = _settings()
        self.settings.IIKO_ONLINE_PAYMENT_TYPE_ID = payment_type_id
        self.auth = _Auth()
        self.user = User(
            id=uuid.uuid4(),
            phone="+79990001122",
            name="Аня",
            email="",
            created_at=_EXPIRED,
        )
        self.store.users[self.user.id] = self.user

    def add_online_order(
        self,
        *,
        payment_id: str | None = PAYMENT,
        fulfillment: str = "pickup",
        delivery_fee: Decimal | None = None,
    ) -> Order:
        order = Order(
            id=uuid.uuid4(),
            user_id=self.user.id,
            fulfillment=fulfillment,
            submit_state="pending",
            guest_status=None,
            iiko_status=None,
            correlation_id=None,
            comment=None,
            complete_before=None,
            payment="online",
            dishes_total=Decimal("350.00"),
            delivery_fee=delivery_fee,
            yookassa_payment_id=payment_id,
            yookassa_confirmation_url="https://yoomoney.example/pay",
            payment_expires_at=_EXPIRED + timedelta(minutes=15),
            refunded=False,
            created_at=_EXPIRED,
            title="Дом" if fulfillment == "delivery" else None,
            street="ул. Гамидова" if fulfillment == "delivery" else None,
            house="7" if fulfillment == "delivery" else None,
            apartment="12" if fulfillment == "delivery" else None,
            entrance="2" if fulfillment == "delivery" else None,
            floor="3" if fulfillment == "delivery" else None,
            intercom="12K" if fulfillment == "delivery" else None,
            latitude=42.98 if fulfillment == "delivery" else None,
            longitude=47.50 if fulfillment == "delivery" else None,
        )
        self.store.orders[order.id] = order
        self.store.items[order.id] = [
            OrderItem(
                id=uuid.uuid4(),
                order_id=order.id,
                service_id="menu-ext",
                product_id=DISH,
                size_id=SIZE,
                name="Классический гиро",
                quantity=1,
                unit_price=Decimal("350.00"),
            )
        ]
        self.yoo.order_id = order.id
        extra = delivery_fee if delivery_fee is not None else Decimal("0.00")
        self.yoo.amount = format((Decimal("350.00") + extra).quantize(Decimal("0.01")), "f")
        return order

    async def expire(self) -> None:
        session = MemorySession(self.store)
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.iiko)) as iiko_client:
            async with httpx.AsyncClient(transport=httpx.MockTransport(self.yoo)) as yoo_client:
                await expire_due_online_orders(
                    session,  # type: ignore[arg-type]
                    settings=self.settings,
                    iiko_client=iiko_client,
                    yookassa_client=yoo_client,
                    auth=self.auth,  # type: ignore[arg-type]
                    now=_NOW,
                )

    async def webhook(self, payment_id: str = PAYMENT) -> httpx.Response:
        application = FastAPI()
        application.include_router(yookassa_webhook_router)
        application.add_exception_handler(IikoError, iiko_error_handler)
        application.state.settings = self.settings
        application.state.auth = self.auth
        application.state.iiko_cache = create_iiko_cache()
        store = self.store

        async def session_override():
            yield MemorySession(store)

        application.dependency_overrides[get_session] = session_override
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.iiko)) as iiko_client:
            async with httpx.AsyncClient(transport=httpx.MockTransport(self.yoo)) as yoo_client:
                application.state.http_client = iiko_client
                application.state.yookassa_client = yoo_client
                asgi = httpx.ASGITransport(app=application)
                async with httpx.AsyncClient(transport=asgi, base_url="http://test") as api:
                    return await api.post(
                        "/yookassa/webhook",
                        json={"event": "payment.succeeded", "object": {"id": payment_id}},
                    )


class TimeoutGetPaymentTests(unittest.IsolatedAsyncioTestCase):
    async def test_через_15_минут_get_pending_отменяет_без_create_и_refund(self) -> None:
        stand = _Stand(yoo_status="pending")
        order = stand.add_online_order()
        await stand.expire()
        self.assertEqual(order.submit_state, "cancelled")
        self.assertEqual(order.guest_status, "Отменён")
        self.assertEqual(stand.yoo.gets(), 1)
        self.assertNotIn(_CREATE, stand.iiko.paths())
        self.assertEqual(stand.yoo.refunds(), [])

    async def test_через_15_минут_get_succeeded_живой_состав_создаёт_в_iiko_с_платежом(self) -> None:
        stand = _Stand(yoo_status="succeeded")
        order = stand.add_online_order()
        await stand.expire()
        self.assertEqual(stand.yoo.gets(), 1)
        self.assertEqual(stand.yoo.refunds(), [])
        created = stand.iiko.bodies(_CREATE)
        self.assertEqual(len(created), 1)
        assert created[0] is not None
        payments = created[0]["order"]["payments"]
        self.assertEqual(len(payments), 1)
        self.assertEqual(payments[0]["paymentTypeId"], PAY_TYPE)
        self.assertEqual(payments[0]["paymentTypeKind"], "Card")
        self.assertEqual(payments[0]["isProcessedExternally"], True)
        self.assertEqual(payments[0]["sum"], 350.0)
        self.assertEqual(order.correlation_id, CORR)
        self.assertIsNone(order.guest_status)
        self.assertEqual(order.submit_state, "pending")
        self.assertNotEqual(order.submit_state, "cancelled")
        self.assertIn("/api/1/stop_lists", stand.iiko.paths())

    async def test_через_15_минут_get_succeeded_стоп_лист_возврат_без_create(self) -> None:
        stand = _Stand(stopped=True, yoo_status="succeeded")
        order = stand.add_online_order()
        await stand.expire()
        self.assertEqual(order.submit_state, "cancelled")
        self.assertEqual(order.guest_status, "Отменён")
        self.assertTrue(order.refunded)
        self.assertNotIn(_CREATE, stand.iiko.paths())
        self.assertEqual(len(stand.yoo.refunds()), 1)
        refund = stand.yoo.refunds()[0]
        assert refund is not None
        self.assertEqual(refund["payment_id"], PAYMENT)
        self.assertEqual(refund["amount"]["value"], "350.00")
        self.assertEqual(refund["amount"]["currency"], "RUB")
        refund_key = stand.yoo.refund_calls()[0][1]
        self.assertEqual(refund_key, f"refund-{order.id}")
        self.assertNotEqual(refund_key, str(order.id))

    async def test_через_15_минут_get_недоступен_заказ_не_отменяется(self) -> None:
        stand = _Stand(fail_get=True)
        order = stand.add_online_order()
        await stand.expire()
        self.assertEqual(order.submit_state, "pending")
        self.assertIsNone(order.guest_status)
        self.assertNotIn(_CREATE, stand.iiko.paths())
        self.assertEqual(stand.yoo.refunds(), [])

    async def test_вебхук_canceled_отменяет_заказ_без_create_и_refund(self) -> None:
        stand = _Stand(yoo_status="canceled")
        order = stand.add_online_order()
        response = await stand.webhook()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(order.submit_state, "cancelled")
        self.assertEqual(order.guest_status, "Отменён")
        self.assertEqual(stand.yoo.gets(), 1)
        self.assertNotIn(_CREATE, stand.iiko.paths())
        self.assertEqual(stand.yoo.refunds(), [])
        again = await stand.webhook()
        self.assertEqual(again.status_code, 200)
        self.assertEqual(order.submit_state, "cancelled")
        self.assertEqual(order.guest_status, "Отменён")
        self.assertNotIn(_CREATE, stand.iiko.paths())
        self.assertEqual(stand.yoo.refunds(), [])

    async def test_вебхук_succeeded_после_успешного_таймера_не_создаёт_второй_заказ(self) -> None:
        stand = _Stand(yoo_status="succeeded")
        order = stand.add_online_order()
        await stand.expire()
        self.assertEqual(len(stand.iiko.bodies(_CREATE)), 1)
        response = await stand.webhook()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(stand.iiko.bodies(_CREATE)), 1)
        self.assertEqual(stand.yoo.refunds(), [])
        self.assertEqual(order.correlation_id, CORR)

    async def test_оплата_после_таймера_когда_get_показал_отсутствие_оплаты_возврат_без_iiko(self) -> None:
        stand = _Stand(yoo_status="pending")
        order = stand.add_online_order()
        await stand.expire()
        self.assertEqual(order.submit_state, "cancelled")
        self.assertNotIn(_CREATE, stand.iiko.paths())
        stand.yoo.status = "succeeded"
        response = await stand.webhook()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(order.submit_state, "cancelled")
        self.assertTrue(order.refunded)
        self.assertNotIn(_CREATE, stand.iiko.paths())
        self.assertEqual(len(stand.yoo.refunds()), 1)

    async def test_пустой_payment_id_отменяет_без_get_и_без_iiko(self) -> None:
        stand = _Stand()
        order = stand.add_online_order(payment_id=None)
        await stand.expire()
        self.assertEqual(order.submit_state, "cancelled")
        self.assertEqual(stand.yoo.gets(), 0)
        self.assertNotIn(_CREATE, stand.iiko.paths())

    def test_lifespan_запускает_цикл_таймаута(self) -> None:
        source = (_SERVER / "app" / "main.py").read_text()
        self.assertIn("_online_timeout_loop", source)
        self.assertIn("asyncio.create_task", source)
        self.assertIn("expire_due_online_orders", (_SERVER / "app" / "orders" / "timeout.py").read_text())
        timeout_source = (_SERVER / "app" / "orders" / "timeout.py").read_text()
        self.assertIn("get_payment", timeout_source)
        self.assertLess(timeout_source.index("get_payment"), timeout_source.index("_cancel_unpaid"))


class RefundIdempotenceTests(unittest.IsolatedAsyncioTestCase):
    def _assert_full_refund(self, body: dict | None, key: str | None, order_id: uuid.UUID) -> None:
        assert body is not None
        self.assertEqual(body["payment_id"], PAYMENT)
        self.assertEqual(body["amount"], {"value": "350.00", "currency": "RUB"})
        self.assertEqual(key, f"refund-{order_id}")
        self.assertNotEqual(key, str(order_id))
        self.assertIsNotNone(key)
        assert key is not None
        self.assertLessEqual(len(key), 64)

    async def test_первый_возврат_отправляет_idempotence_key(self) -> None:
        stand = _Stand(stopped=True, yoo_status="succeeded")
        order = stand.add_online_order()
        response = await stand.webhook()
        self.assertEqual(response.status_code, 200)
        calls = stand.yoo.refund_calls()
        self.assertEqual(len(calls), 1)
        self._assert_full_refund(calls[0][0], calls[0][1], order.id)
        self.assertTrue(order.refunded)
        self.assertEqual(order.guest_status, "Отменён")
        self.assertNotIn(_CREATE, stand.iiko.paths())

    async def test_повтор_вебхука_шлёт_тот_же_ключ_и_не_создаёт_второй_возврат(self) -> None:
        stand = _Stand(stopped=True, yoo_status="succeeded")
        order = stand.add_online_order()
        first = await stand.webhook()
        self.assertEqual(first.status_code, 200)
        second = await stand.webhook()
        self.assertEqual(second.status_code, 200)
        calls = stand.yoo.refund_calls()
        self.assertEqual(len(calls), 1)
        self._assert_full_refund(calls[0][0], calls[0][1], order.id)
        self.assertTrue(order.refunded)
        self.assertEqual(order.submit_state, "cancelled")
        self.assertNotIn(_CREATE, stand.iiko.paths())

    async def test_повтор_после_http_500_использует_тот_же_ключ(self) -> None:
        stand = _Stand(stopped=True, yoo_status="succeeded", refund_fail_times=1)
        order = stand.add_online_order()
        response = await stand.webhook()
        self.assertEqual(response.status_code, 200)
        calls = stand.yoo.refund_calls()
        self.assertEqual(len(calls), 2)
        self._assert_full_refund(calls[0][0], calls[0][1], order.id)
        self._assert_full_refund(calls[1][0], calls[1][1], order.id)
        self.assertEqual(calls[0][1], calls[1][1])
        self.assertTrue(order.refunded)
        self.assertEqual(order.guest_status, "Отменён")

    async def test_после_двух_http_500_следующий_повтор_берёт_тот_же_ключ(self) -> None:
        stand = _Stand(stopped=True, yoo_status="succeeded", refund_fail_times=2)
        order = stand.add_online_order()
        first = await stand.webhook()
        self.assertEqual(first.status_code, 200)
        self.assertFalse(order.refunded)
        self.assertEqual(order.submit_state, "pending")
        failed = stand.yoo.refund_calls()
        self.assertEqual(len(failed), 2)
        self.assertEqual(failed[0][1], f"refund-{order.id}")
        self.assertEqual(failed[1][1], failed[0][1])
        second = await stand.webhook()
        self.assertEqual(second.status_code, 200)
        calls = stand.yoo.refund_calls()
        self.assertEqual(len(calls), 3)
        self.assertEqual({key for _body, key in calls}, {f"refund-{order.id}"})
        self.assertTrue(order.refunded)
        self.assertEqual(order.guest_status, "Отменён")

    async def test_локальный_признак_возврата_запрещает_второй_post(self) -> None:
        stand = _Stand(stopped=True, yoo_status="succeeded")
        order = stand.add_online_order()
        order.refunded = True
        order.submit_state = "cancelled"
        order.guest_status = "Отменён"
        response = await stand.webhook()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(stand.yoo.refund_calls(), [])
        self.assertTrue(order.refunded)
        self.assertNotIn(_CREATE, stand.iiko.paths())

    async def test_стоп_лист_после_оплаты_один_refund_отменён_без_create(self) -> None:
        stand = _Stand(stopped=True, yoo_status="succeeded")
        order = stand.add_online_order()
        response = await stand.webhook()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(order.submit_state, "cancelled")
        self.assertEqual(order.guest_status, "Отменён")
        self.assertTrue(order.refunded)
        self.assertNotIn(_CREATE, stand.iiko.paths())
        calls = stand.yoo.refund_calls()
        self.assertEqual(len(calls), 1)
        self._assert_full_refund(calls[0][0], calls[0][1], order.id)

    async def test_ошибка_create_после_оплаты_один_refund(self) -> None:
        stand = _Stand(yoo_status="succeeded", fail_create=True)
        order = stand.add_online_order()
        response = await stand.webhook()
        self.assertEqual(response.status_code, 200)
        self.assertIn(_CREATE, stand.iiko.paths())
        self.assertEqual(order.submit_state, "cancelled")
        self.assertEqual(order.guest_status, "Отменён")
        self.assertTrue(order.refunded)
        calls = stand.yoo.refund_calls()
        self.assertEqual(len(calls), 1)
        self._assert_full_refund(calls[0][0], calls[0][1], order.id)
        again = await stand.webhook()
        self.assertEqual(again.status_code, 200)
        self.assertEqual(len(stand.yoo.refund_calls()), 1)


def _create_settings(
    *,
    return_url: str = _RETURN_URL,
    payment_type_id: str = PAY_TYPE,
) -> Settings:
    return Settings.model_construct(
        IIKO_BASE_URL="https://api-ru.iiko.services",
        IIKO_APP_ID="app-id-value",
        IIKO_CLIENT_SECRET="client-secret-value",
        IIKO_API_KEY="api-key-value",
        IIKO_ORGANIZATION_ID=None,
        IIKO_PRICE_CATEGORY_ID=None,
        IIKO_TERMINAL_GROUP_ID=None,
        DATABASE_URL="postgresql+asyncpg://test:test@localhost:5432/test",
        JWT_SECRET=_SECRET,
        SMSRU_API_ID="",
        YOOKASSA_SHOP_ID="shop-id",
        YOOKASSA_SECRET_KEY="secret-key-value",
        YOOKASSA_RETURN_URL=return_url,
        IIKO_ONLINE_PAYMENT_TYPE_ID=payment_type_id,
    )


def _create_iiko_payload(path: str) -> dict | None:
    if path == "/api/1/organizations":
        return {
            "correlationId": "corr-org",
            "organizations": [
                {
                    "id": ORG,
                    "name": "Пирогова City",
                    "restaurantAddress": "Махачкала, ул. Пример, 1",
                    "addressFormatType": "City",
                }
            ],
        }
    if path == "/api/1/delivery_restrictions":
        return {
            "correlationId": "corr-restrictions",
            "deliveryRestrictions": [
                {
                    "organizationId": ORG,
                    "useSameWorkTimeInterval": True,
                    "defaultFrom": 600,
                    "defaultTo": 1380,
                    "useSameRestrictionsOnAllWeek": True,
                    "defaultDeliveryServiceProductId": FEE,
                    "restrictions": [],
                }
            ],
        }
    if path == "/api/1/delivery_restrictions/allowed":
        return {
            "correlationId": "corr-allowed",
            "isAllowed": True,
            "rejectCause": None,
            "addressExternalId": None,
            "location": None,
            "allowedItems": [
                {
                    "terminalGroupId": GROUP,
                    "organizationId": ORG,
                    "deliveryDurationInMinutes": 45,
                    "zone": "Центр",
                    "deliveryServiceProductId": FEE,
                }
            ],
            "rejectedItems": [],
        }
    if path == "/api/2/menu":
        return {
            "correlationId": "corr-menus",
            "externalMenus": [{"id": "menu-ext", "name": "Внешнее"}],
            "priceCategories": [],
        }
    if path == "/api/1/terminal_groups":
        return {
            "correlationId": "corr-groups",
            "terminalGroups": [
                {"organizationId": ORG, "items": [{"id": GROUP, "name": "Основная группа"}]}
            ],
            "terminalGroupsInSleep": [],
        }
    if path == "/api/menu/v3/by_id":
        return {
            "id": "menu-1",
            "name": "Меню",
            "itemsGroups": [
                {
                    "id": "group-1",
                    "name": "Пирогова City",
                    "items": [
                        {
                            "name": "Классический гиро",
                            "productId": DISH,
                            "sizePrices": [{"sizeId": SIZE, "price": 350, "isDefault": True}],
                        }
                    ],
                },
                {
                    "id": "group-fee",
                    "name": "Сервис",
                    "isHidden": True,
                    "items": [
                        {
                            "name": "Доставка",
                            "productId": FEE,
                            "isHidden": True,
                            "sizePrices": [{"price": 150, "isDefault": True}],
                        }
                    ],
                },
            ],
        }
    if path == "/api/1/stop_lists":
        return {
            "correlationId": "corr-stops",
            "terminalGroupStopLists": [
                {
                    "organizationId": ORG,
                    "items": [{"terminalGroupId": GROUP, "items": []}],
                }
            ],
        }
    if path == _CREATE:
        return {"correlationId": CORR, "orderInfo": {"id": "ignored"}}
    return None


class _CreateIiko:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict | None]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.url.path, body))
        payload = _create_iiko_payload(request.url.path)
        if payload is None:
            return httpx.Response(500, json={"errorDescription": f"unexpected {request.url.path}"})
        return httpx.Response(200, json=payload)

    def paths(self) -> list[str]:
        return [path for path, _body in self.calls]


class _CreateYooKassa:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict | None, str | None]] = []
        self.fail_create: str | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        key = request.headers.get("Idempotence-Key")
        self.calls.append((request.method, request.url.path, body, key))
        if request.method == "POST" and request.url.path == "/v3/payments":
            if self.fail_create == "http":
                return httpx.Response(500, json={"type": "error"})
            confirmation_url = "" if self.fail_create == "invalid" else _CONFIRMATION_URL
            return httpx.Response(
                200,
                json={
                    "id": PAYMENT,
                    "status": "pending",
                    "confirmation": {
                        "type": "redirect",
                        "confirmation_url": confirmation_url,
                    },
                },
            )
        return httpx.Response(500, json={"type": "error"})

    def creates(self) -> list[tuple[dict | None, str | None]]:
        return [
            (body, key)
            for method, path, body, key in self.calls
            if method == "POST" and path == "/v3/payments"
        ]


class _CreateStore:
    def __init__(self) -> None:
        self.users: dict[uuid.UUID, User] = {}
        self.addresses: dict[uuid.UUID, Address] = {}
        self.orders: dict[uuid.UUID, Order] = {}
        self.items: dict[uuid.UUID, list[OrderItem]] = {}
        self.commits = 0


class _CreateSession:
    def __init__(self, store: _CreateStore) -> None:
        self.store = store
        self._added: list[Order | OrderItem] = []
        self.committed = False

    async def get(self, entity: type[object], ident: uuid.UUID, **_kwargs: object) -> object | None:
        if entity is User:
            return self.store.users.get(ident)
        if entity is Address:
            return self.store.addresses.get(ident)
        if entity is Order:
            return self.store.orders.get(ident)
        raise AssertionError(entity)

    def add(self, obj: Order | OrderItem) -> None:
        self._added.append(obj)

    async def commit(self) -> None:
        for row in self._added:
            if isinstance(row, Order):
                self.store.orders[row.id] = row
            elif isinstance(row, OrderItem):
                self.store.items.setdefault(row.order_id, []).append(row)
            else:
                raise AssertionError(type(row))
        self._added.clear()
        self.committed = True
        self.store.commits += 1

    def drop_pending(self) -> None:
        if self.committed:
            return
        self._added.clear()


class _CreateApi:
    def __init__(
        self,
        *,
        return_url: str = _RETURN_URL,
        payment_type_id: str = PAY_TYPE,
    ) -> None:
        self.iiko = _CreateIiko()
        self.yoo = _CreateYooKassa()
        self.store = _CreateStore()
        self.settings = _create_settings(
            return_url=return_url,
            payment_type_id=payment_type_id,
        )
        self.auth = _Auth()
        application = FastAPI()
        application.include_router(create_order_router)
        application.add_exception_handler(IikoError, iiko_error_handler)
        application.state.settings = self.settings
        application.state.auth = self.auth
        application.state.iiko_cache = create_iiko_cache()
        store = self.store

        async def session_override():
            session = _CreateSession(store)
            try:
                yield session
            finally:
                session.drop_pending()

        application.dependency_overrides[get_session] = session_override
        self.application = application

    def add_user(self) -> User:
        user = User(
            id=uuid.uuid4(),
            phone="+79990001122",
            name="Аня",
            email="",
            created_at=datetime.now(timezone.utc),
        )
        self.store.users[user.id] = user
        return user

    def add_address(self, user: User) -> Address:
        now = datetime.now(timezone.utc)
        address = Address(
            id=uuid.uuid4(),
            user_id=user.id,
            title="Дом",
            street="ул. Гамидова",
            house="7",
            apartment="12",
            entrance="2",
            floor="3",
            intercom="12K",
            latitude=42.98,
            longitude=47.50,
            created_at=now,
            updated_at=now,
        )
        self.store.addresses[address.id] = address
        return address

    def headers(self, user: User, key: uuid.UUID) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {issue_access_token(user.id, _SECRET)}",
            "Idempotency-Key": str(key),
        }

    async def request(self, body: dict, headers: dict[str, str]) -> httpx.Response:
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.iiko)) as iiko_client:
            async with httpx.AsyncClient(transport=httpx.MockTransport(self.yoo)) as yoo_client:
                self.application.state.http_client = iiko_client
                self.application.state.yookassa_client = yoo_client
                asgi = httpx.ASGITransport(app=self.application)
                async with httpx.AsyncClient(transport=asgi, base_url="http://test") as api:
                    with patch("app.place.service.moscow_now", return_value=_OPEN):
                        return await api.post("/me/orders", json=body, headers=headers)


def _pickup_body(payment: str) -> dict[str, object]:
    return {
        "payment": payment,
        "fulfillment": "pickup",
        "items": [{"service_id": "menu-ext", "product_id": DISH, "size_id": SIZE, "quantity": 1}],
        "time": "asap",
    }


def _delivery_body(payment: str) -> dict[str, object]:
    return {
        "payment": payment,
        "fulfillment": "delivery",
        "address": {
            "title": "Дом",
            "street": "ул. Гамидова",
            "house": "7",
            "apartment": "12",
            "entrance": "2",
            "floor": "3",
            "intercom": "12K",
            "latitude": 42.98,
            "longitude": 47.50,
        },
        "items": [{"service_id": "menu-ext", "product_id": DISH, "size_id": SIZE, "quantity": 1}],
        "time": "asap",
    }


class OnlineReturnUrlTests(unittest.IsolatedAsyncioTestCase):
    async def test_создание_online_платежа_передаёт_redirect_и_return_url(self) -> None:
        api = _CreateApi()
        user = api.add_user()
        key = uuid.uuid4()
        response = await api.request(_pickup_body("online"), api.headers(user, key))
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["id"], str(key))
        self.assertEqual(payload["confirmation_url"], _CONFIRMATION_URL)
        self.assertIn("payment_expires_at", payload)
        self.assertNotIn(_CREATE, api.iiko.paths())
        creates = api.yoo.creates()
        self.assertEqual(len(creates), 1)
        body, idempotence_key = creates[0]
        assert body is not None
        self.assertEqual(idempotence_key, str(key))
        self.assertEqual(body["amount"], {"value": "350.00", "currency": "RUB"})
        self.assertEqual(body["capture"], True)
        self.assertEqual(
            body["confirmation"],
            {"type": "redirect", "return_url": _RETURN_URL},
        )
        self.assertEqual(body["metadata"], {"order_id": str(key)})
        saved = api.store.orders[key]
        self.assertEqual(saved.payment, "online")
        self.assertEqual(saved.submit_state, "pending")
        self.assertIsNone(saved.guest_status)
        self.assertIsNone(saved.correlation_id)
        self.assertNotIn(_CREATE, api.iiko.paths())

    async def test_пустой_return_url_закрывает_online_и_оставляет_on_receipt(self) -> None:
        api = _CreateApi(return_url="")
        user = api.add_user()
        online = await api.request(_pickup_body("online"), api.headers(user, uuid.uuid4()))
        self.assertEqual(online.status_code, 422, online.text)
        self.assertEqual(online.json()["detail"], "online payment is not available")
        self.assertNotIn(_CREATE, api.iiko.paths())
        self.assertEqual(api.yoo.creates(), [])
        self.assertEqual(api.store.orders, {})
        receipt_key = uuid.uuid4()
        receipt = await api.request(_pickup_body("on_receipt"), api.headers(user, receipt_key))
        self.assertEqual(receipt.status_code, 200, receipt.text)
        self.assertEqual(receipt.json(), {"id": str(receipt_key)})
        self.assertEqual(len([path for path in api.iiko.paths() if path == _CREATE]), 1)
        self.assertEqual(api.yoo.creates(), [])

    async def test_повтор_idempotency_key_возвращает_ту_же_ссылку_без_второго_платежа(self) -> None:
        api = _CreateApi()
        user = api.add_user()
        key = uuid.uuid4()
        headers = api.headers(user, key)
        first = await api.request(_pickup_body("online"), headers)
        self.assertEqual(first.status_code, 200, first.text)
        second = await api.request(_pickup_body("online"), headers)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json()["confirmation_url"], first.json()["confirmation_url"])
        self.assertEqual(second.json()["id"], str(key))
        self.assertEqual(len(api.yoo.creates()), 1)
        self.assertNotIn(_CREATE, api.iiko.paths())

    async def test_чужой_idempotency_key_online_не_отдаёт_ссылку(self) -> None:
        api = _CreateApi()
        owner = api.add_user()
        other = api.add_user()
        key = uuid.uuid4()
        first = await api.request(_pickup_body("online"), api.headers(owner, key))
        self.assertEqual(first.status_code, 200, first.text)
        second = await api.request(_pickup_body("online"), api.headers(other, key))
        self.assertEqual(second.status_code, 404, second.text)
        self.assertEqual(second.json()["detail"], "order not found")
        self.assertEqual(len(api.yoo.creates()), 1)
        self.assertEqual(api.store.orders[key].user_id, owner.id)
        self.assertEqual(
            api.store.orders[key].yookassa_confirmation_url,
            first.json()["confirmation_url"],
        )
        self.assertNotIn(_CREATE, api.iiko.paths())

    async def test_ошибка_создания_платежа_502_заказ_остаётся_pending(self) -> None:
        api = _CreateApi()
        api.yoo.fail_create = "http"
        user = api.add_user()
        key = uuid.uuid4()
        response = await api.request(_pickup_body("online"), api.headers(user, key))
        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(response.json()["detail"], "yookassa payment request failed")
        saved = api.store.orders[key]
        self.assertEqual(saved.payment, "online")
        self.assertEqual(saved.submit_state, "pending")
        self.assertIsNone(saved.guest_status)
        self.assertIsNone(saved.yookassa_payment_id)
        self.assertIsNone(saved.yookassa_confirmation_url)
        self.assertNotIn(_CREATE, api.iiko.paths())
        self.assertEqual(len(api.yoo.creates()), 1)

    async def test_невалидный_ответ_платежа_502(self) -> None:
        api = _CreateApi()
        api.yoo.fail_create = "invalid"
        user = api.add_user()
        key = uuid.uuid4()
        response = await api.request(_pickup_body("online"), api.headers(user, key))
        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(response.json()["detail"], "yookassa payment response is invalid")
        saved = api.store.orders[key]
        self.assertEqual(saved.submit_state, "pending")
        self.assertIsNone(saved.guest_status)
        self.assertIsNone(saved.yookassa_payment_id)
        self.assertNotIn(_CREATE, api.iiko.paths())

    async def test_повтор_после_502_создаёт_платёж(self) -> None:
        api = _CreateApi()
        api.yoo.fail_create = "http"
        user = api.add_user()
        key = uuid.uuid4()
        headers = api.headers(user, key)
        failed = await api.request(_pickup_body("online"), headers)
        self.assertEqual(failed.status_code, 502, failed.text)
        api.yoo.fail_create = None
        retry = await api.request(_pickup_body("online"), headers)
        self.assertEqual(retry.status_code, 200, retry.text)
        payload = retry.json()
        self.assertEqual(payload["id"], str(key))
        self.assertEqual(payload["confirmation_url"], _CONFIRMATION_URL)
        self.assertIn("payment_expires_at", payload)
        saved = api.store.orders[key]
        self.assertEqual(saved.yookassa_payment_id, PAYMENT)
        self.assertEqual(saved.yookassa_confirmation_url, _CONFIRMATION_URL)
        self.assertEqual(len(api.yoo.creates()), 2)
        self.assertNotIn(_CREATE, api.iiko.paths())


class EmptyPaymentTypeTests(unittest.IsolatedAsyncioTestCase):
    async def test_пустой_тип_оплаты_закрывает_online_до_заказа_и_платежа(self) -> None:
        api = _CreateApi(payment_type_id="")
        user = api.add_user()
        online = await api.request(_pickup_body("online"), api.headers(user, uuid.uuid4()))
        self.assertEqual(online.status_code, 422, online.text)
        self.assertEqual(online.json()["detail"], "online payment is not available")
        self.assertEqual(api.store.orders, {})
        self.assertEqual(api.yoo.creates(), [])
        self.assertNotIn(_CREATE, api.iiko.paths())
        self.assertEqual(api.iiko.paths(), [])

    async def test_пустой_тип_оплаты_не_ломает_on_receipt(self) -> None:
        api = _CreateApi(payment_type_id="")
        user = api.add_user()
        receipt_key = uuid.uuid4()
        receipt = await api.request(_pickup_body("on_receipt"), api.headers(user, receipt_key))
        self.assertEqual(receipt.status_code, 200, receipt.text)
        self.assertEqual(receipt.json(), {"id": str(receipt_key)})
        self.assertEqual(len([path for path in api.iiko.paths() if path == _CREATE]), 1)
        created = [
            body for path, body in api.iiko.calls if path == _CREATE
        ]
        self.assertEqual(len(created), 1)
        assert created[0] is not None
        self.assertNotIn("payments", created[0]["order"])
        self.assertNotIn("/api/1/payment_types", api.iiko.paths())
        self.assertEqual(api.yoo.creates(), [])

    async def test_заполненный_тип_оплаты_сохраняет_заказ_и_создаёт_платёж(self) -> None:
        api = _CreateApi(payment_type_id=PAY_TYPE)
        user = api.add_user()
        key = uuid.uuid4()
        response = await api.request(_pickup_body("online"), api.headers(user, key))
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["id"], str(key))
        self.assertEqual(payload["confirmation_url"], _CONFIRMATION_URL)
        self.assertIn(key, api.store.orders)
        self.assertEqual(len(api.yoo.creates()), 1)
        self.assertNotIn(_CREATE, api.iiko.paths())
        self.assertNotIn("/api/1/payment_types", api.iiko.paths())

    async def test_после_оплаты_тип_берётся_из_payment_types(self) -> None:
        stand = _Stand(yoo_status="succeeded", payment_kind="External")
        order = stand.add_online_order()
        response = await stand.webhook()
        self.assertEqual(response.status_code, 200)
        self.assertIn("/api/1/payment_types", stand.iiko.paths())
        self.assertEqual(
            stand.iiko.bodies("/api/1/payment_types"),
            [{"organizationIds": [ORG]}],
        )
        created = stand.iiko.bodies(_CREATE)
        self.assertEqual(len(created), 1)
        assert created[0] is not None
        payments = created[0]["order"]["payments"]
        self.assertEqual(len(payments), 1)
        self.assertEqual(payments[0]["paymentTypeId"], PAY_TYPE)
        self.assertEqual(payments[0]["paymentTypeKind"], "External")
        self.assertEqual(payments[0]["isProcessedExternally"], True)
        self.assertNotIn("isFiscalizedExternally", payments[0])
        self.assertEqual(order.correlation_id, CORR)
        self.assertIsNone(order.guest_status)
        self.assertEqual(order.submit_state, "pending")
        self.assertEqual(stand.yoo.refunds(), [])

    async def test_после_оплаты_тип_не_найден_возврат_без_create(self) -> None:
        stand = _Stand(yoo_status="succeeded", missing_payment_type=True)
        order = stand.add_online_order()
        response = await stand.webhook()
        self.assertEqual(response.status_code, 200)
        self.assertIn("/api/1/payment_types", stand.iiko.paths())
        self.assertNotIn(_CREATE, stand.iiko.paths())
        self.assertEqual(order.submit_state, "cancelled")
        self.assertEqual(order.guest_status, "Отменён")
        self.assertTrue(order.refunded)
        self.assertEqual(len(stand.yoo.refunds()), 1)
        refund = stand.yoo.refunds()[0]
        assert refund is not None
        self.assertEqual(refund["payment_id"], PAYMENT)
        self.assertEqual(refund["amount"]["value"], "350.00")

    async def test_после_оплаты_пустой_тип_возврат_без_create(self) -> None:
        stand = _Stand(yoo_status="succeeded", payment_type_id="")
        order = stand.add_online_order()
        response = await stand.webhook()
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("/api/1/payment_types", stand.iiko.paths())
        self.assertNotIn(_CREATE, stand.iiko.paths())
        self.assertEqual(order.submit_state, "cancelled")
        self.assertEqual(order.guest_status, "Отменён")
        self.assertTrue(order.refunded)
        self.assertEqual(len(stand.yoo.refunds()), 1)


class PaymentSumTests(unittest.IsolatedAsyncioTestCase):
    def _assert_online_payment(self, created: dict, *, expected_sum: float) -> None:
        order = created["order"]
        items = order["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["productId"], DISH)
        self.assertNotEqual(items[0]["productId"], FEE)
        payments = order["payments"]
        self.assertEqual(len(payments), 1)
        self.assertEqual(payments[0]["paymentTypeId"], PAY_TYPE)
        self.assertEqual(payments[0]["isProcessedExternally"], True)
        self.assertEqual(payments[0]["sum"], expected_sum)

    async def test_online_pickup_sum_равен_сумме_блюд(self) -> None:
        stand = _Stand(yoo_status="succeeded")
        order = stand.add_online_order()
        response = await stand.webhook()
        self.assertEqual(response.status_code, 200)
        created = stand.iiko.bodies(_CREATE)
        self.assertEqual(len(created), 1)
        assert created[0] is not None
        self._assert_online_payment(created[0], expected_sum=350.0)
        self.assertEqual(order.correlation_id, CORR)
        self.assertEqual(stand.yoo.refunds(), [])

    async def test_online_delivery_sum_равен_блюда_плюс_доставка(self) -> None:
        stand = _Stand(yoo_status="succeeded")
        order = stand.add_online_order(
            fulfillment="delivery",
            delivery_fee=Decimal("150.00"),
        )
        response = await stand.webhook()
        self.assertEqual(response.status_code, 200)
        created = stand.iiko.bodies(_CREATE)
        self.assertEqual(len(created), 1)
        assert created[0] is not None
        self._assert_online_payment(created[0], expected_sum=500.0)
        self.assertEqual(created[0]["order"]["orderServiceType"], "DeliveryByCourier")
        self.assertEqual(order.correlation_id, CORR)
        self.assertEqual(stand.yoo.refunds(), [])

    async def test_сумма_юkassa_pickup_совпадает_с_сохранёнными_блюдами(self) -> None:
        api = _CreateApi()
        user = api.add_user()
        key = uuid.uuid4()
        response = await api.request(_pickup_body("online"), api.headers(user, key))
        self.assertEqual(response.status_code, 200, response.text)
        creates = api.yoo.creates()
        self.assertEqual(len(creates), 1)
        body, _key = creates[0]
        assert body is not None
        self.assertEqual(body["amount"], {"value": "350.00", "currency": "RUB"})
        saved = api.store.orders[key]
        self.assertEqual(saved.dishes_total, Decimal("350.00"))
        self.assertIsNone(saved.delivery_fee)
        self.assertNotIn(_CREATE, api.iiko.paths())

    async def test_сумма_юkassa_delivery_совпадает_с_блюдами_и_доставкой(self) -> None:
        api = _CreateApi()
        user = api.add_user()
        key = uuid.uuid4()
        response = await api.request(
            _delivery_body("online"),
            api.headers(user, key),
        )
        self.assertEqual(response.status_code, 200, response.text)
        creates = api.yoo.creates()
        self.assertEqual(len(creates), 1)
        body, _key = creates[0]
        assert body is not None
        self.assertEqual(body["amount"], {"value": "500.00", "currency": "RUB"})
        saved = api.store.orders[key]
        self.assertEqual(saved.dishes_total, Decimal("350.00"))
        self.assertEqual(saved.delivery_fee, Decimal("150.00"))
        self.assertNotIn(_CREATE, api.iiko.paths())

    async def test_on_receipt_create_без_payments(self) -> None:
        api = _CreateApi()
        user = api.add_user()
        key = uuid.uuid4()
        response = await api.request(_pickup_body("on_receipt"), api.headers(user, key))
        self.assertEqual(response.status_code, 200, response.text)
        created = [body for path, body in api.iiko.calls if path == _CREATE]
        self.assertEqual(len(created), 1)
        assert created[0] is not None
        self.assertNotIn("payments", created[0]["order"])
        self.assertEqual(api.yoo.creates(), [])

    async def test_после_оплаты_цена_блюда_изменилась_возврат_без_create(self) -> None:
        stand = _Stand(yoo_status="succeeded")
        order = stand.add_online_order()
        stand.iiko.dish_price = 400
        response = await stand.webhook()
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(_CREATE, stand.iiko.paths())
        self.assertEqual(order.submit_state, "cancelled")
        self.assertEqual(order.guest_status, "Отменён")
        self.assertTrue(order.refunded)
        refunds = stand.yoo.refunds()
        self.assertEqual(len(refunds), 1)
        refund = refunds[0]
        assert refund is not None
        self.assertEqual(refund["payment_id"], PAYMENT)
        self.assertEqual(refund["amount"], {"value": "350.00", "currency": "RUB"})

    async def test_после_оплаты_цена_доставки_изменилась_возврат_без_create(self) -> None:
        stand = _Stand(yoo_status="succeeded")
        order = stand.add_online_order(
            fulfillment="delivery",
            delivery_fee=Decimal("150.00"),
        )
        stand.iiko.delivery_fee = 200
        response = await stand.webhook()
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(_CREATE, stand.iiko.paths())
        self.assertEqual(order.submit_state, "cancelled")
        self.assertEqual(order.guest_status, "Отменён")
        self.assertTrue(order.refunded)
        refunds = stand.yoo.refunds()
        self.assertEqual(len(refunds), 1)
        refund = refunds[0]
        assert refund is not None
        self.assertEqual(refund["payment_id"], PAYMENT)
        self.assertEqual(refund["amount"], {"value": "500.00", "currency": "RUB"})


class PaidCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_repeated_paid_fulfill_reuses_cached_organization(self) -> None:
        first_stand = _Stand(yoo_status="succeeded")
        second_stand = _Stand(yoo_status="succeeded")
        second_stand.iiko = first_stand.iiko
        first = first_stand.add_online_order()
        second = second_stand.add_online_order()
        cache = create_iiko_cache()
        async with httpx.AsyncClient(transport=httpx.MockTransport(first_stand.iiko)) as iiko_client:
            async with httpx.AsyncClient(transport=httpx.MockTransport(first_stand.yoo)) as yoo_client:
                await fulfill_paid_order(
                    MemorySession(first_stand.store),  # type: ignore[arg-type]
                    first,
                    settings=first_stand.settings,
                    iiko_client=iiko_client,
                    yookassa_client=yoo_client,
                    auth=first_stand.auth,  # type: ignore[arg-type]
                    cache=cache,
                )
                organizations = first_stand.iiko.paths().count("/api/1/organizations")
                stops = first_stand.iiko.paths().count("/api/1/stop_lists")
            async with httpx.AsyncClient(transport=httpx.MockTransport(second_stand.yoo)) as yoo_client:
                await fulfill_paid_order(
                    MemorySession(second_stand.store),  # type: ignore[arg-type]
                    second,
                    settings=second_stand.settings,
                    iiko_client=iiko_client,
                    yookassa_client=yoo_client,
                    auth=second_stand.auth,  # type: ignore[arg-type]
                    cache=cache,
                )

        self.assertEqual(first.correlation_id, CORR)
        self.assertEqual(second.correlation_id, CORR)
        self.assertEqual(organizations, 1)
        self.assertEqual(first_stand.iiko.paths().count("/api/1/organizations"), 1)
        self.assertEqual(
            first_stand.iiko.bodies("/api/1/organizations"),
            [{"returnAdditionalInfo": True}],
        )
        self.assertEqual(first_stand.iiko.paths().count("/api/1/stop_lists"), stops)
        self.assertEqual(first_stand.iiko.paths().count("/api/1/payment_types"), 2)
        self.assertEqual(len(first_stand.iiko.bodies(_CREATE)), 2)
        created = first_stand.iiko.bodies(_CREATE)[1]
        assert created is not None
        self.assertEqual(created["organizationId"], ORG)
        self.assertNotIn("checkStopList", created)
        self.assertNotIn("terminalGroupId", created)


if __name__ == "__main__":
    unittest.main()
