"""POST /me/orders with iiko replaced by an in-memory transport. No live Postgres."""

import json
import unittest
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import patch
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI
from pydantic import ValidationError

from app.config import Settings
from app.deps import get_session
from app.iiko.cache import create_iiko_cache
from app.iiko.errors import IikoError
from app.main import iiko_error_handler
from app.models import Address, Order, OrderItem, User
from app.orders.create import CreateOrder, router
from app.orders.status import guest_status
from app.tokens import issue_access_token

ORG = "15576554-4ecb-4a45-928a-31af7dc91b74"
GROUP = "f86c3665-aa92-b42c-01a2-3b6028f2006a"
DISH = "11111111-1111-4111-8111-111111111111"
SIZE = "22222222-2222-4222-8222-222222222222"
FEE = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
CORR = "99999999-9999-4999-8999-999999999999"
_SECRET = "test-jwt-secret-with-32-bytes-ok"
MOSCOW = ZoneInfo("Europe/Moscow")
OPEN = datetime(2026, 12, 17, 15, 0, tzinfo=MOSCOW)
CLOSED = datetime(2026, 12, 17, 8, 0, tzinfo=MOSCOW)
SLOT = "2026-12-17 16:00:00.000"
_CREATE = "/api/1/deliveries/create"
_RETURN_URL = "https://pirogova.example/return"
_CONFIRMATION_URL = "https://yoomoney.example/pay"
_PAY_TYPE = "33333333-3333-4333-8333-333333333333"
_PAYMENT = "pay-11111111-1111-4111-8111-111111111111"
_FORBIDDEN = {
    "/api/1/commands/status",
    "/api/1/deliveries/by_id",
    "/api/1/deliveries/history/by_delivery_date_and_phone",
    "/api/1/loyalty/iiko/customer/create_or_update",
    "/api/1/deliveries/add_payments",
    "/api/1/payment_types",
}


def _settings(*, online: bool = False) -> Settings:
    values: dict[str, object] = {
        "IIKO_BASE_URL": "https://api-ru.iiko.services",
        "IIKO_APP_ID": "app-id-value",
        "IIKO_CLIENT_SECRET": "client-secret-value",
        "IIKO_API_KEY": "api-key-value",
        "IIKO_ORGANIZATION_ID": None,
        "IIKO_PRICE_CATEGORY_ID": None,
        "IIKO_TERMINAL_GROUP_ID": None,
        "DATABASE_URL": "postgresql+asyncpg://test:test@localhost:5432/test",
        "JWT_SECRET": _SECRET,
        "SMSRU_API_ID": "",
    }
    if online:
        values.update(
            {
                "YOOKASSA_SHOP_ID": "shop-id",
                "YOOKASSA_SECRET_KEY": "secret-key-value",
                "YOOKASSA_RETURN_URL": _RETURN_URL,
                "IIKO_ONLINE_PAYMENT_TYPE_ID": _PAY_TYPE,
            }
        )
    return Settings.model_construct(**values)


class _Auth:
    def __init__(self) -> None:
        self.invalidated = 0

    async def token(self) -> str:
        return "token-value"

    def invalidate(self) -> None:
        self.invalidated += 1


class _Iiko:
    def __init__(self, responses: dict[str, dict]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, dict | None]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.url.path, body))
        payload = self.responses.get(request.url.path)
        if (
            request.url.path == "/api/menu/v3/by_id"
            and isinstance(payload, dict)
            and isinstance(body, dict)
            and "itemsGroups" not in payload
        ):
            payload = payload.get(body.get("externalMenuId"))
        if payload is None:
            return httpx.Response(500, json={"errorDescription": f"unexpected {request.url.path}"})
        return httpx.Response(200, json=payload)

    def paths(self) -> list[str]:
        return [path for path, _body in self.calls]

    def bodies(self, path: str) -> list[dict | None]:
        return [body for called, body in self.calls if called == path]


class _YooKassa:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict | None]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, request.url.path, body))
        if request.method == "POST" and request.url.path == "/v3/payments":
            return httpx.Response(
                200,
                json={
                    "id": _PAYMENT,
                    "status": "pending",
                    "confirmation": {
                        "type": "redirect",
                        "confirmation_url": _CONFIRMATION_URL,
                    },
                },
            )
        return httpx.Response(500, json={"type": "error"})

    def creates(self) -> list[dict | None]:
        return [
            body
            for method, path, body in self.calls
            if method == "POST" and path == "/v3/payments"
        ]


def _organization() -> dict:
    return {
        "correlationId": "corr-org",
        "organizations": [
            {
                "responseType": "Extended",
                "id": ORG,
                "name": "Пирогова City",
                "restaurantAddress": "Махачкала, ул. Пример, 1",
                "addressFormatType": "City",
            }
        ],
    }


def _restrictions() -> dict:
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


def _allowed() -> dict:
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


def _out_of_zone() -> dict:
    return {
        "correlationId": "corr-allowed",
        "isAllowed": False,
        "rejectCause": None,
        "addressExternalId": None,
        "location": None,
        "allowedItems": [],
        "rejectedItems": [
            {
                "terminalGroupId": GROUP,
                "organizationId": ORG,
                "zone": "Центр",
                "rejectCode": "OutOfTerminalZone",
                "rejectHint": "no",
            }
        ],
    }


def _menu() -> dict:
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
                            {
                                "sizeId": SIZE,
                                "price": 350,
                                "isDefault": True,
                                "buttonImageUrl": "https://cdn.example/gyro.jpg",
                            }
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
                        "sizePrices": [{"price": 150, "isDefault": True}],
                    }
                ],
            },
        ],
    }


def _stops(stopped: bool) -> dict:
    rows: list[dict] = []
    if stopped:
        rows.append(
            {
                "balance": 0.0,
                "productId": DISH,
                "sku": "00003",
                "dateAdd": "2026-12-17 10:52:02.811",
            }
        )
    return {
        "correlationId": "corr-stops",
        "terminalGroupStopLists": [
            {
                "organizationId": ORG,
                "items": [{"terminalGroupId": GROUP, "items": rows}],
            }
        ],
    }


def _payloads(*, stopped: bool = False, in_zone: bool = True) -> dict[str, dict]:
    return {
        "/api/1/organizations": _organization(),
        "/api/1/delivery_restrictions": _restrictions(),
        "/api/1/delivery_restrictions/allowed": _allowed() if in_zone else _out_of_zone(),
        "/api/2/menu": {
            "correlationId": "corr-menus",
            "externalMenus": [{"id": "menu-ext", "name": "Внешнее"}],
            "priceCategories": [],
        },
        "/api/1/terminal_groups": {
            "correlationId": "corr-groups",
            "terminalGroups": [
                {"organizationId": ORG, "items": [{"id": GROUP, "name": "Основная группа"}]}
            ],
            "terminalGroupsInSleep": [],
        },
        "/api/menu/v3/by_id": _menu(),
        "/api/1/stop_lists": _stops(stopped),
        _CREATE: {"correlationId": CORR, "orderInfo": {"id": "ignored-by-this-stage"}},
    }


class MemoryStore:
    def __init__(self) -> None:
        self.users: dict[uuid.UUID, User] = {}
        self.addresses: dict[uuid.UUID, Address] = {}
        self.orders: dict[uuid.UUID, Order] = {}
        self.items: dict[uuid.UUID, list[OrderItem]] = {}
        self.commits = 0


class MemorySession:
    def __init__(self, store: MemoryStore) -> None:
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


class _Api:
    def __init__(
        self,
        *,
        stopped: bool = False,
        in_zone: bool = True,
        online: bool = False,
        payloads: dict[str, dict] | None = None,
    ) -> None:
        self.iiko = _Iiko(payloads or _payloads(stopped=stopped, in_zone=in_zone))
        self.yoo = _YooKassa() if online else None
        self.store = MemoryStore()
        self.settings = _settings(online=online)
        self.auth = _Auth()
        application = FastAPI()
        application.include_router(router)
        application.add_exception_handler(IikoError, iiko_error_handler)
        application.state.settings = self.settings
        application.state.auth = self.auth
        application.state.http_client = None
        application.state.iiko_cache = create_iiko_cache()
        store = self.store

        async def session_override():
            session = MemorySession(store)
            try:
                yield session
            finally:
                session.drop_pending()

        application.dependency_overrides[get_session] = session_override
        self.application = application

    def add_user(self, phone: str, name: str = "") -> User:
        user = User(
            id=uuid.uuid4(),
            phone=phone,
            name=name,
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

    def headers(self, user: User, key: uuid.UUID | None) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {issue_access_token(user.id, _SECRET)}"}
        if key is not None:
            headers["Idempotency-Key"] = str(key)
        return headers

    async def request(
        self,
        body: dict,
        headers: dict[str, str],
        *,
        moment: datetime = OPEN,
    ) -> httpx.Response:
        transport = httpx.MockTransport(self.iiko)
        async with httpx.AsyncClient(transport=transport) as iiko_client:
            self.application.state.http_client = iiko_client
            if self.yoo is None:
                return await self._post(body, headers, moment)
            async with httpx.AsyncClient(transport=httpx.MockTransport(self.yoo)) as yoo_client:
                self.application.state.yookassa_client = yoo_client
                return await self._post(body, headers, moment)

    async def _post(
        self,
        body: dict,
        headers: dict[str, str],
        moment: datetime,
    ) -> httpx.Response:
        asgi = httpx.ASGITransport(app=self.application)
        async with httpx.AsyncClient(transport=asgi, base_url="http://test") as api:
            with patch("app.place.service.moscow_now", return_value=moment):
                return await api.post("/me/orders", json=body, headers=headers)


def _line(quantity: int = 1) -> dict[str, object]:
    return {"service_id": "menu-ext", "product_id": DISH, "size_id": SIZE, "quantity": quantity}


def _pickup(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "payment": "on_receipt",
        "fulfillment": "pickup",
        "items": [_line()],
        "comment": "без лука",
        "time": "asap",
    }
    body.update(overrides)
    return body


def _delivery_address(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "title": "Дом",
        "street": "ул. Гамидова",
        "house": "7",
        "apartment": "12",
        "entrance": "2",
        "floor": "3",
        "intercom": "12K",
        "latitude": 42.98,
        "longitude": 47.50,
    }
    body.update(overrides)
    return body


def _delivery(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "payment": "on_receipt",
        "fulfillment": "delivery",
        "address": _delivery_address(),
        "items": [_line(2)],
        "comment": "домофон не работает",
        "time": SLOT,
    }
    body.update(overrides)
    return body


class OrderCreateTests(unittest.IsolatedAsyncioTestCase):
    def _assert_no_forbidden(self, api: _Api) -> None:
        self.assertTrue(_FORBIDDEN.isdisjoint(api.iiko.paths()))

    def test_status_map_covers_every_delivery_status(self) -> None:
        expected = {
            "Unconfirmed": "Принят",
            "WaitCooking": "Принят",
            "ReadyForCooking": "Принят",
            "CookingStarted": "Готовится",
            "CookingCompleted": "Готовится",
            "OnWay": "Передан курьеру",
            "Delivered": "Выполнен",
            "Closed": "Выполнен",
            "Cancelled": "Отменён",
        }
        for status, label in expected.items():
            self.assertEqual(guest_status(status, "pickup"), label)
            self.assertEqual(guest_status(status, "delivery"), label)
        self.assertEqual(guest_status("Waiting", "delivery"), "Готовится")
        self.assertEqual(guest_status("Waiting", "pickup"), "Готов к выдаче")
        with self.assertRaises(ValueError):
            guest_status("Cooked", "pickup")
        with self.assertRaises(ValueError):
            guest_status("Waiting", "dine-in")

    async def test_pickup_creates_a_pending_order(self) -> None:
        api = _Api()
        user = api.add_user("+79990001122")
        key = uuid.uuid4()
        response = await api.request(_pickup(), api.headers(user, key))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"id": str(key)})
        self._assert_no_forbidden(api)
        created = api.iiko.bodies(_CREATE)
        self.assertEqual(len(created), 1)
        body = created[0]
        assert body is not None
        self.assertEqual(set(body), {"organizationId", "order"})
        self.assertEqual(body["organizationId"], ORG)
        order = body["order"]
        self.assertEqual(
            order,
            {
                "id": str(key),
                "phone": "+79990001122",
                "orderServiceType": "DeliveryByClient",
                "customer": {"type": "one-time", "name": "Гость"},
                "comment": "без лука",
                "items": [
                    {
                        "type": "Product",
                        "amount": 1,
                        "productId": DISH,
                        "price": 350,
                        "productSizeId": SIZE,
                    }
                ],
            },
        )
        self.assertNotIn("/api/1/delivery_restrictions/allowed", api.iiko.paths())
        saved = api.store.orders[key]
        self.assertEqual(saved.user_id, user.id)
        self.assertEqual(saved.fulfillment, "pickup")
        self.assertEqual(saved.submit_state, "pending")
        self.assertIsNone(saved.guest_status)
        self.assertIsNone(saved.iiko_status)
        self.assertEqual(saved.correlation_id, CORR)
        self.assertEqual(saved.payment, "on_receipt")
        self.assertEqual(saved.dishes_total, Decimal("350.00"))
        self.assertIsNone(saved.delivery_fee)
        self.assertIsNone(saved.complete_before)
        self.assertIsNone(saved.street)
        self.assertEqual(saved.comment, "без лука")
        lines = api.store.items[key]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0].name, "Классический гиро")
        self.assertEqual(lines[0].unit_price, Decimal("350.00"))
        self.assertEqual(lines[0].quantity, 1)
        self.assertEqual(lines[0].service_id, "menu-ext")
        self.assertEqual(lines[0].product_id, DISH)
        self.assertEqual(lines[0].size_id, SIZE)
        self.assertEqual(lines[0].image_url, "https://cdn.example/gyro.jpg")
        self.assertEqual(api.store.commits, 1)

    async def test_delivery_copies_the_address_and_fee(self) -> None:
        api = _Api()
        user = api.add_user("+79990003344", name="Аня")
        api.add_address(user)
        key = uuid.uuid4()
        response = await api.request(_delivery(), api.headers(user, key))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"id": str(key)})
        self._assert_no_forbidden(api)
        created = api.iiko.bodies(_CREATE)
        self.assertEqual(len(created), 1)
        body = created[0]
        assert body is not None
        order = body["order"]
        self.assertEqual(order["orderServiceType"], "DeliveryByCourier")
        self.assertEqual(order["customer"], {"type": "one-time", "name": "Аня"})
        self.assertEqual(order["completeBefore"], SLOT)
        self.assertEqual(order["id"], str(key))
        self.assertEqual(order["phone"], "+79990003344")
        self.assertNotIn("payments", order)
        self.assertEqual(
            order["deliveryPoint"],
            {
                "coordinates": {"latitude": 42.98, "longitude": 47.50},
                "address": {
                    "type": "city",
                    "line1": "ул. Гамидова, 7",
                    "flat": "12",
                    "entrance": "2",
                    "floor": "3",
                    "doorphone": "12K",
                },
            },
        )
        allowed = api.iiko.bodies("/api/1/delivery_restrictions/allowed")
        self.assertEqual(len(allowed), 1)
        assert allowed[0] is not None
        self.assertEqual(
            allowed[0]["orderLocation"],
            {"latitude": 42.98, "longitude": 47.50},
        )
        self.assertNotIn("deliveryAddress", allowed[0])
        self.assertEqual(order["items"][0]["amount"], 2)
        self.assertEqual(order["items"][0]["price"], 350)
        saved = api.store.orders[key]
        self.assertEqual(saved.fulfillment, "delivery")
        self.assertEqual(saved.submit_state, "pending")
        self.assertEqual(saved.correlation_id, CORR)
        self.assertEqual(saved.dishes_total, Decimal("700.00"))
        self.assertEqual(saved.delivery_fee, Decimal("150.00"))
        self.assertEqual(saved.complete_before, datetime(2026, 12, 17, 16, 0, tzinfo=MOSCOW))
        self.assertEqual(saved.title, "Дом")
        self.assertEqual(saved.street, "ул. Гамидова")
        self.assertEqual(saved.house, "7")
        self.assertEqual(saved.apartment, "12")
        self.assertEqual(saved.entrance, "2")
        self.assertEqual(saved.floor, "3")
        self.assertEqual(saved.intercom, "12K")
        self.assertEqual(saved.latitude, 42.98)
        self.assertEqual(saved.longitude, 47.50)
        self.assertIsNone(saved.guest_status)
        self.assertEqual(api.store.items[key][0].quantity, 2)

    async def test_too_long_saved_address_is_422_and_does_not_call_iiko(self) -> None:
        api = _Api()
        user = api.add_user("+79990003344")
        response = await api.request(
            _delivery(address=_delivery_address(apartment="12345678901")),
            api.headers(user, uuid.uuid4()),
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn("apartment is longer than 10 characters", response.text)
        self.assertEqual(api.iiko.calls, [])
        self.assertEqual(api.store.orders, {})
        self.assertEqual(api.store.commits, 0)

    async def test_same_idempotency_key_does_not_call_iiko_again(self) -> None:
        api = _Api()
        user = api.add_user("+79990001122")
        key = uuid.uuid4()
        headers = api.headers(user, key)
        first = await api.request(_pickup(), headers)
        self.assertEqual(first.status_code, 200, first.text)
        calls = len(api.iiko.calls)
        self.assertEqual(len(api.iiko.bodies(_CREATE)), 1)
        second = await api.request(_pickup(comment="другой"), headers)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json(), {"id": str(key)})
        self.assertEqual(len(api.iiko.calls), calls)
        self.assertEqual(len(api.iiko.bodies(_CREATE)), 1)
        self.assertEqual(api.store.commits, 1)
        self.assertEqual(api.store.orders[key].comment, "без лука")

    async def test_same_idempotency_key_from_another_guest_is_404(self) -> None:
        api = _Api()
        owner = api.add_user("+79990001122")
        other = api.add_user("+79990002233")
        key = uuid.uuid4()
        first = await api.request(_pickup(), api.headers(owner, key))
        self.assertEqual(first.status_code, 200, first.text)
        calls = len(api.iiko.calls)
        second = await api.request(
            _pickup(comment="другой гость"),
            api.headers(other, key),
        )
        self.assertEqual(second.status_code, 404, second.text)
        self.assertEqual(second.json()["detail"], "order not found")
        self.assertEqual(len(api.iiko.calls), calls)
        self.assertEqual(len(api.iiko.bodies(_CREATE)), 1)
        self.assertEqual(api.store.orders[key].user_id, owner.id)
        self.assertEqual(api.store.orders[key].comment, "без лука")
        self.assertEqual(api.store.commits, 1)

    async def test_empty_items_are_422_and_do_not_create(self) -> None:
        api = _Api()
        user = api.add_user("+79990001122")
        key = uuid.uuid4()
        response = await api.request(_pickup(items=[]), api.headers(user, key))
        self.assertEqual(response.status_code, 422, response.text)
        detail = response.json()["detail"]
        self.assertTrue(
            any(
                item.get("loc") == ["body", "items"] and item.get("type") == "too_short"
                for item in detail
            ),
            detail,
        )
        self.assertEqual(api.iiko.calls, [])
        self.assertEqual(api.store.orders, {})
        self.assertEqual(api.store.commits, 0)

    async def test_online_payment_saves_online_and_does_not_create_in_iiko(self) -> None:
        api = _Api(online=True)
        user = api.add_user("+79990001122")
        key = uuid.uuid4()
        response = await api.request(_pickup(payment="online"), api.headers(user, key))
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(payload["id"], str(key))
        self.assertEqual(payload["confirmation_url"], _CONFIRMATION_URL)
        self.assertIn("payment_expires_at", payload)
        self.assertNotIn(_CREATE, api.iiko.paths())
        self.assertNotIn("/api/1/payment_types", api.iiko.paths())
        assert api.yoo is not None
        self.assertEqual(len(api.yoo.creates()), 1)
        saved = api.store.orders[key]
        self.assertEqual(saved.payment, "online")
        self.assertEqual(saved.submit_state, "pending")
        self.assertIsNone(saved.correlation_id)
        self.assertEqual(saved.yookassa_payment_id, _PAYMENT)

    async def test_unknown_payment_is_422_and_does_not_call_iiko(self) -> None:
        api = _Api()
        user = api.add_user("+79990001122")
        response = await api.request(_pickup(payment="card"), api.headers(user, uuid.uuid4()))
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(api.iiko.calls, [])
        self.assertEqual(api.store.orders, {})
        self.assertEqual(api.store.commits, 0)

    async def test_closed_place_is_422_and_does_not_create(self) -> None:
        api = _Api()
        user = api.add_user("+79990001122")
        response = await api.request(
            _pickup(),
            api.headers(user, uuid.uuid4()),
            moment=CLOSED,
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(response.json()["detail"], "place is closed")
        self.assertNotIn(_CREATE, api.iiko.paths())
        self.assertNotIn("/api/1/stop_lists", api.iiko.paths())
        self.assertEqual(api.store.orders, {})

    async def test_empty_slot_is_422_and_does_not_create(self) -> None:
        api = _Api()
        user = api.add_user("+79990001122")
        response = await api.request(
            _pickup(time="2026-12-17 09:00:00.000"),
            api.headers(user, uuid.uuid4()),
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(response.json()["detail"], "slot is empty")
        self.assertNotIn(_CREATE, api.iiko.paths())
        self.assertNotIn("/api/1/stop_lists", api.iiko.paths())
        self.assertEqual(api.store.orders, {})

    async def test_stop_list_is_409_and_does_not_create(self) -> None:
        api = _Api(stopped=True)
        user = api.add_user("+79990001122")
        response = await api.request(_pickup(), api.headers(user, uuid.uuid4()))
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()["detail"], "item is in the stop list")
        self.assertNotIn(_CREATE, api.iiko.paths())
        self.assertIn("/api/1/stop_lists", api.iiko.paths())
        self.assertEqual(api.store.orders, {})
        self.assertEqual(api.store.commits, 0)

    async def test_delivery_outside_the_zone_is_422_and_does_not_create(self) -> None:
        api = _Api(in_zone=False)
        user = api.add_user("+79990003344", name="Аня")
        response = await api.request(_delivery(), api.headers(user, uuid.uuid4()))
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(response.json()["detail"], "address is outside the delivery zone")
        self.assertNotIn(_CREATE, api.iiko.paths())
        self.assertIn("/api/1/delivery_restrictions/allowed", api.iiko.paths())
        self.assertEqual(api.store.orders, {})
        self.assertEqual(api.store.commits, 0)

    async def test_missing_address_is_422_and_does_not_call_iiko(self) -> None:
        api = _Api()
        user = api.add_user("+79990003344")
        body = _delivery()
        del body["address"]
        response = await api.request(body, api.headers(user, uuid.uuid4()))
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(api.iiko.calls, [])
        self.assertEqual(api.store.orders, {})

    async def test_delivery_does_not_need_a_saved_address(self) -> None:
        api = _Api()
        user = api.add_user("+79990003344", name="Аня")
        key = uuid.uuid4()
        response = await api.request(_delivery(), api.headers(user, key))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"id": str(key)})
        saved = api.store.orders[key]
        self.assertEqual(saved.street, "ул. Гамидова")
        self.assertEqual(saved.house, "7")
        self.assertEqual(saved.apartment, "12")
        self.assertEqual(api.store.addresses, {})

    async def test_missing_token_is_401(self) -> None:
        api = _Api()
        response = await api.request(_pickup(), {"Idempotency-Key": str(uuid.uuid4())})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(api.iiko.calls, [])

    async def test_missing_service_id_is_422(self) -> None:
        api = _Api()
        user = api.add_user("+79990001122")
        response = await api.request(
            _pickup(items=[{"product_id": DISH, "size_id": SIZE, "quantity": 1}]),
            api.headers(user, uuid.uuid4()),
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(api.iiko.calls, [])
        self.assertEqual(api.store.orders, {})

    async def test_unknown_service_is_422_and_does_not_create(self) -> None:
        api = _Api()
        user = api.add_user("+79990001122")
        response = await api.request(
            _pickup(items=[{"service_id": "missing", "product_id": DISH, "size_id": SIZE, "quantity": 1}]),
            api.headers(user, uuid.uuid4()),
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(response.json()["detail"], "service is not available")
        self.assertNotIn(_CREATE, api.iiko.paths())
        self.assertEqual(api.store.orders, {})

    async def test_product_from_another_service_is_422(self) -> None:
        coffee = "menu-coffee"
        dish = "33333333-3333-4333-8333-333333333333"
        payloads = _payloads()
        payloads["/api/2/menu"] = {
            "correlationId": "corr-menus",
            "externalMenus": [
                {"id": "menu-ext", "name": "Гиро"},
                {"id": coffee, "name": "Кофейня"},
            ],
            "priceCategories": [],
        }
        payloads["/api/menu/v3/by_id"] = {
            "menu-ext": _menu(),
            coffee: {
                "id": coffee,
                "name": "Кофейня",
                "itemsGroups": [
                    {
                        "id": "group-coffee",
                        "name": "Кофе",
                        "items": [
                            {
                                "name": "Капучино",
                                "productId": dish,
                                "sizePrices": [{"price": 200, "isDefault": True}],
                            }
                        ],
                    }
                ],
            },
        }
        api = _Api(payloads=payloads)
        user = api.add_user("+79990001122")
        response = await api.request(
            _pickup(items=[{"service_id": "menu-ext", "product_id": dish, "quantity": 1}]),
            api.headers(user, uuid.uuid4()),
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(response.json()["detail"], "item is not in the menu")
        self.assertNotIn(_CREATE, api.iiko.paths())

    async def test_mixed_services_create_one_order(self) -> None:
        coffee = "menu-coffee"
        dish = "33333333-3333-4333-8333-333333333333"
        payloads = _payloads()
        payloads["/api/2/menu"] = {
            "correlationId": "corr-menus",
            "externalMenus": [
                {"id": "menu-ext", "name": "Гиро"},
                {"id": coffee, "name": "Кофейня"},
            ],
            "priceCategories": [],
        }
        payloads["/api/menu/v3/by_id"] = {
            "menu-ext": _menu(),
            coffee: {
                "id": coffee,
                "name": "Кофейня",
                "itemsGroups": [
                    {
                        "id": "group-coffee",
                        "name": "Кофе",
                        "items": [
                            {
                                "name": "Капучино",
                                "productId": dish,
                                "sizePrices": [{"price": 200, "isDefault": True}],
                            }
                        ],
                    }
                ],
            },
        }
        api = _Api(payloads=payloads)
        user = api.add_user("+79990001122")
        key = uuid.uuid4()
        response = await api.request(
            _pickup(
                items=[
                    _line(),
                    {"service_id": coffee, "product_id": dish, "quantity": 1},
                ]
            ),
            api.headers(user, key),
        )
        self.assertEqual(response.status_code, 200, response.text)
        lines = api.store.items[key]
        self.assertEqual(
            [(line.service_id, line.product_id, line.unit_price) for line in lines],
            [
                ("menu-ext", DISH, Decimal("350.00")),
                (coffee, dish, Decimal("200.00")),
            ],
        )
        self.assertEqual(api.store.orders[key].dishes_total, Decimal("550.00"))

    async def test_repeated_create_reuses_cached_organization(self) -> None:
        api = _Api()
        api.application.state.iiko_cache = create_iiko_cache()
        user = api.add_user("+79990001122")
        first = await api.request(_pickup(), api.headers(user, uuid.uuid4()))
        self.assertEqual(first.status_code, 200, first.text)
        organizations = api.iiko.paths().count("/api/1/organizations")
        stops = api.iiko.paths().count("/api/1/stop_lists")
        second = await api.request(_pickup(), api.headers(user, uuid.uuid4()))

        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(organizations, 1)
        self.assertEqual(api.iiko.paths().count("/api/1/organizations"), 1)
        self.assertEqual(
            api.iiko.bodies("/api/1/organizations"),
            [{"returnAdditionalInfo": True}],
        )
        self.assertEqual(api.iiko.paths().count("/api/1/stop_lists"), stops)
        self.assertEqual(len(api.iiko.bodies(_CREATE)), 2)
        created = api.iiko.bodies(_CREATE)[1]
        assert created is not None
        self.assertEqual(created["organizationId"], ORG)
        self.assertNotIn("checkStopList", created)
        self.assertNotIn("terminalGroupId", created)
        self._assert_no_forbidden(api)


class PaymentSchemaTests(unittest.TestCase):
    def test_schema_accepts_on_receipt_and_online(self) -> None:
        receipt = CreateOrder.model_validate(_pickup())
        online = CreateOrder.model_validate(_pickup(payment="online"))
        self.assertEqual(receipt.payment, "on_receipt")
        self.assertEqual(online.payment, "online")

    def test_schema_rejects_unknown_payment(self) -> None:
        with self.assertRaises(ValidationError):
            CreateOrder.model_validate(_pickup(payment="card"))


class StatusMapTests(unittest.TestCase):
    def test_waiting_depends_on_fulfillment(self) -> None:
        self.assertEqual(guest_status("Waiting", "pickup"), "Готов к выдаче")
        self.assertEqual(guest_status("Waiting", "delivery"), "Готовится")


if __name__ == "__main__":
    unittest.main()
