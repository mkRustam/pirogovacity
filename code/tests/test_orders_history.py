"""GET /me/orders with iiko replaced by an in-memory transport. No live Postgres."""

import json
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI
from sqlalchemy.dialects import postgresql

from app.config import Settings
from app.deps import get_session
from app.iiko.cache import create_iiko_cache
from app.iiko.errors import IikoError
from app.main import iiko_error_handler
from app.models import Order, OrderItem, User
from app.orders.history import router
from app.orders.status import guest_status
from app.tokens import issue_access_token

ORG = "15576554-4ecb-4a45-928a-31af7dc91b74"
GROUP = "f86c3665-aa92-b42c-01a2-3b6028f2006a"
DISH = "11111111-1111-4111-8111-111111111111"
SIZE = "22222222-2222-4222-8222-222222222222"
FEE = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
TYPE_ID = "33333333-3333-4333-8333-333333333333"
CORR = "99999999-9999-4999-8999-999999999999"
_SECRET = "test-jwt-secret-with-32-bytes-ok"
MOSCOW = ZoneInfo("Europe/Moscow")
NOW = datetime(2026, 12, 17, 15, 4, 5, 123000, tzinfo=MOSCOW)
PHONE = "+79990001122"
OTHER = "+79990003344"
_HISTORY = "/api/1/deliveries/history/by_delivery_date_and_phone"
_ORGANIZATIONS = "/api/1/organizations"
_FORBIDDEN = {
    "/api/1/commands/status",
    "/api/1/deliveries/by_id",
    "/api/1/deliveries/create",
    "/api/1/loyalty/iiko/customer/create_or_update",
    "/api/1/deliveries/add_payments",
    "/api/1/deliveries/by_delivery_date_and_phone",
}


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
    )


class _Auth:
    def __init__(self, token_value: str = "token-value") -> None:
        self.invalidated = 0
        self.token_value = token_value

    async def token(self) -> str:
        return self.token_value

    def invalidate(self) -> None:
        self.invalidated += 1
        self.token_value = "token-new"


class _Iiko:
    def __init__(self, orders: list[dict], unauthorized: str | None = None) -> None:
        self.orders = orders
        self.unauthorized = unauthorized
        self.history_network_failures = 0
        self.calls: list[tuple[str, dict | None]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.url.path, body))
        if self.unauthorized is not None and request.headers.get("authorization") == f"Bearer {self.unauthorized}":
            return httpx.Response(
                401,
                json={"errorDescription": "unauthorized", "correlationId": "corr-401"},
            )
        if request.url.path == _HISTORY and self.history_network_failures > 0:
            self.history_network_failures -= 1
            raise httpx.ConnectError("down")
        if request.url.path == _ORGANIZATIONS:
            return httpx.Response(
                200,
                json={
                    "correlationId": "corr-org",
                    "organizations": [{"id": ORG, "name": "Пирогова City"}],
                },
            )
        if request.url.path == _HISTORY:
            return httpx.Response(
                200,
                json={
                    "correlationId": CORR,
                    "maxRevision": 10,
                    "ordersByOrganizations": [{"organizationId": ORG, "orders": self.orders}],
                },
            )
        return httpx.Response(500, json={"errorDescription": f"unexpected {request.url.path}"})

    def paths(self) -> list[str]:
        return [path for path, _body in self.calls]

    def bodies(self, path: str) -> list[dict | None]:
        return [body for called, body in self.calls if called == path]


class _Rows:
    def __init__(self, rows: list[object]) -> None:
        self._rows = rows

    def all(self) -> list[object]:
        return list(self._rows)


class MemorySession:
    def __init__(
        self,
        users: dict[uuid.UUID, User],
        orders: dict[uuid.UUID, Order],
        items: dict[uuid.UUID, list[OrderItem]],
    ) -> None:
        self.users = users
        self.orders = orders
        self.items = items

    async def get(self, entity: type[object], ident: uuid.UUID, **_kwargs: object) -> object | None:
        if entity is User:
            return self.users.get(ident)
        if entity is Order:
            return self.orders.get(ident)
        raise AssertionError(entity)

    async def scalars(self, statement: object, **_kwargs: object) -> _Rows:
        entity = statement.column_descriptions[0]["entity"]  # type: ignore[attr-defined]
        compiled = statement.compile(dialect=postgresql.dialect())  # type: ignore[attr-defined]
        params = compiled.params
        if entity is Order:
            rows = list(self.orders.values())
            user_ids = [value for key, value in params.items() if "user_id" in key]
            if user_ids:
                rows = [row for row in rows if row.user_id == user_ids[0]]
            payments = [value for key, value in params.items() if "payment" in key]
            statuses = [value for key, value in params.items() if "guest_status" in key]
            submit_states = [value for key, value in params.items() if "submit_state" in key]
            if submit_states:
                wanted_state = (
                    submit_states[0].value
                    if hasattr(submit_states[0], "value")
                    else submit_states[0]
                )
                wanted_payment = None
                if payments:
                    wanted_payment = (
                        payments[0].value if hasattr(payments[0], "value") else payments[0]
                    )
                wanted_status = statuses[0] if statuses else None
                rows = [
                    row
                    for row in rows
                    if row.submit_state == wanted_state
                    or (
                        (wanted_payment is None or row.payment == wanted_payment)
                        and (wanted_status is None or row.guest_status == wanted_status)
                    )
                ]
            else:
                if payments:
                    wanted = payments[0].value if hasattr(payments[0], "value") else payments[0]
                    rows = [row for row in rows if row.payment == wanted]
                if statuses:
                    rows = [row for row in rows if row.guest_status == statuses[0]]
            return _Rows(rows)
        if entity is OrderItem:
            order_ids = [value for key, value in params.items() if "order_id" in key]
            if len(order_ids) != 1 or not isinstance(order_ids[0], uuid.UUID):
                raise AssertionError(params)
            rows = list(self.items.get(order_ids[0], []))
            rows.sort(key=lambda row: row.id)
            return _Rows(rows)
        raise AssertionError(entity)


class _Api:
    def __init__(self, orders: list[dict] | None = None, auth: _Auth | None = None) -> None:
        self.iiko = _Iiko(orders or [], unauthorized=None if auth is None else "token-old")
        self.users: dict[uuid.UUID, User] = {}
        self.local_orders: dict[uuid.UUID, Order] = {}
        self.local_items: dict[uuid.UUID, list[OrderItem]] = {}
        self.auth = auth or _Auth()
        application = FastAPI()
        application.include_router(router)
        application.add_exception_handler(IikoError, iiko_error_handler)
        application.state.settings = _settings()
        application.state.auth = self.auth
        application.state.http_client = None
        application.state.iiko_cache = create_iiko_cache()
        users = self.users
        local_orders = self.local_orders
        local_items = self.local_items

        async def session_override():
            yield MemorySession(users, local_orders, local_items)

        application.dependency_overrides[get_session] = session_override
        self.application = application

    def add_user(self, phone: str) -> User:
        user = User(
            id=uuid.uuid4(),
            phone=phone,
            name="",
            email="",
            created_at=datetime.now(timezone.utc),
        )
        self.users[user.id] = user
        return user

    def add_local_order(self, user: User, order_id: str, payment: str) -> Order:
        order = Order(
            id=uuid.UUID(order_id),
            user_id=user.id,
            fulfillment="pickup",
            submit_state="accepted",
            guest_status="Оплачен" if payment == "online" else "Принят",
            iiko_status="Unconfirmed",
            correlation_id=CORR,
            comment=None,
            complete_before=None,
            payment=payment,
            dishes_total=Decimal("350.00"),
            delivery_fee=None,
            created_at=NOW,
        )
        self.local_orders[order.id] = order
        self.local_items[order.id] = [
            OrderItem(
                id=uuid.uuid4(),
                order_id=order.id,
                service_id="menu-ext",
                product_id=DISH,
                size_id=SIZE,
                name="Классический гиро",
                quantity=1,
                unit_price=Decimal("350.00"),
                image_url="https://cdn.example/gyro.jpg",
            )
        ]
        return order

    def add_saved_order(
        self,
        user: User,
        *,
        payment: str = "online",
        guest_status: str | None = "Отменён",
        submit_state: str = "cancelled",
        correlation_id: str | None = None,
        created_at: datetime | None = None,
        fulfillment: str = "pickup",
        dishes_total: str = "350.00",
        delivery_fee: str | None = None,
        quantity: int = 1,
        order_id: str | None = None,
    ) -> Order:
        order = Order(
            id=uuid.UUID(order_id) if order_id is not None else uuid.uuid4(),
            user_id=user.id,
            fulfillment=fulfillment,
            submit_state=submit_state,
            guest_status=guest_status,
            iiko_status=None,
            correlation_id=correlation_id,
            comment=None,
            complete_before=None,
            payment=payment,
            dishes_total=Decimal(dishes_total),
            delivery_fee=None if delivery_fee is None else Decimal(delivery_fee),
            created_at=NOW - timedelta(minutes=20) if created_at is None else created_at,
            title="Дом" if fulfillment == "delivery" else None,
            street="Ленина" if fulfillment == "delivery" else None,
            house="1" if fulfillment == "delivery" else None,
            apartment="2" if fulfillment == "delivery" else None,
            entrance="3" if fulfillment == "delivery" else None,
            floor="4" if fulfillment == "delivery" else None,
            intercom="5" if fulfillment == "delivery" else None,
            latitude=42.98 if fulfillment == "delivery" else None,
            longitude=47.50 if fulfillment == "delivery" else None,
        )
        self.local_orders[order.id] = order
        self.local_items[order.id] = [
            OrderItem(
                id=uuid.uuid4(),
                order_id=order.id,
                service_id="menu-ext",
                product_id=DISH,
                size_id=SIZE,
                name="Классический гиро",
                quantity=quantity,
                unit_price=Decimal("350.00"),
                image_url="https://cdn.example/gyro.jpg",
            )
        ]
        return order

    async def get(self, user: User | None) -> httpx.Response:
        headers = {}
        if user is not None:
            headers["Authorization"] = f"Bearer {issue_access_token(user.id, _SECRET)}"
        transport = httpx.MockTransport(self.iiko)
        async with httpx.AsyncClient(transport=transport) as iiko_client:
            self.application.state.http_client = iiko_client
            asgi = httpx.ASGITransport(app=self.application)
            async with httpx.AsyncClient(transport=asgi, base_url="http://test") as api:
                from unittest.mock import patch

                with patch("app.orders.history.moscow_now", return_value=NOW):
                    return await api.get("/me/orders", headers=headers)


def _order_id(number: int) -> str:
    return f"{number:08x}-0000-4000-8000-000000000000"


def _product(amount: int = 1, *, deleted: bool = False) -> dict:
    line: dict = {
        "type": "Product",
        "status": "Added",
        "amount": amount,
        "product": {"id": DISH, "name": "Классический гиро"},
        "price": 350,
        "cost": 350 * amount,
        "pricePredefined": True,
        "size": {"id": SIZE, "name": "Обычный"},
    }
    if deleted:
        line["deleted"] = {"deletionMethod": {"id": FEE, "removalType": {"id": FEE, "name": "Списание"}}}
    return line


def _service() -> dict:
    return {
        "type": "Service",
        "status": "Added",
        "amount": 1,
        "service": {"id": FEE, "name": "Доставка"},
        "cost": 150,
    }


def _order(
    number: int,
    *,
    status: str = "Closed",
    service: str = "DeliveryByClient",
    items: list[dict] | None = None,
    total: float = 350,
) -> dict:
    return {
        "id": _order_id(number),
        "organizationId": ORG,
        "timestamp": number,
        "creationStatus": "Success",
        "order": {
            "phone": PHONE,
            "status": status,
            "completeBefore": "2026-12-17 16:00:00.000",
            "whenCreated": "2026-12-17 15:00:00.000",
            "cookingStartTime": "2026-12-17 15:10:00.000",
            "sum": total,
            "number": number,
            "guestsInfo": None,
            "items": items if items is not None else [_product()],
            "orderType": {
                "id": TYPE_ID,
                "name": "Самовывоз" if service == "DeliveryByClient" else "Доставка",
                "orderServiceType": service,
            },
            "terminalGroupId": GROUP,
            "processedPaymentsSum": 0,
            "deliveryPoint": None
            if service == "DeliveryByClient"
            else {
                "coordinates": {"latitude": 42.98, "longitude": 47.50},
                "address": {
                    "line1": "Ленина, 1",
                    "street": {"id": TYPE_ID, "name": "Ленина", "city": {"id": TYPE_ID, "name": "Махачкала"}},
                    "house": "1",
                    "flat": "2",
                    "entrance": "3",
                    "floor": "4",
                    "doorphone": "5",
                },
            },
        },
    }


class OrderHistoryTests(unittest.IsolatedAsyncioTestCase):
    def _assert_archive_request(self, api: _Api, phone: str) -> None:
        self.assertTrue(_FORBIDDEN.isdisjoint(api.iiko.paths()))
        self.assertEqual(api.iiko.bodies(_ORGANIZATIONS), [{"returnAdditionalInfo": True}])
        bodies = api.iiko.bodies(_HISTORY)
        self.assertEqual(len(bodies), 1)
        body = bodies[0]
        assert body is not None
        self.assertEqual(
            set(body),
            {"phone", "organizationIds", "rowsCount", "deliveryDateFrom", "deliveryDateTo"},
        )
        self.assertEqual(body["phone"], phone)
        self.assertNotEqual(body["phone"], OTHER)
        self.assertEqual(body["organizationIds"], [ORG])
        self.assertEqual(body["rowsCount"], 200)
        self.assertLessEqual(body["rowsCount"], 200)
        end = NOW
        start = end - timedelta(days=90)
        self.assertEqual(body["deliveryDateTo"], "2026-12-17 15:04:05.123")
        self.assertEqual(body["deliveryDateFrom"], "2026-09-18 15:04:05.123")
        self.assertEqual(end - start, timedelta(days=90))

    async def test_window_is_90_days_and_phone_is_the_guests(self) -> None:
        api = _Api([_order(1)])
        guest = api.add_user(PHONE)
        api.add_user(OTHER)
        response = await api.get(guest)

        self.assertEqual(response.status_code, 200, response.text)
        self._assert_archive_request(api, PHONE)
        self.assertEqual(len(response.json()["orders"]), 1)

    async def test_response_is_trimmed_to_200(self) -> None:
        api = _Api([_order(number) for number in range(1, 202)])
        guest = api.add_user(PHONE)
        response = await api.get(guest)

        self.assertEqual(response.status_code, 200, response.text)
        self._assert_archive_request(api, PHONE)
        orders = response.json()["orders"]
        self.assertEqual(len(orders), 200)
        self.assertEqual(orders[0]["id"], _order_id(1))
        self.assertEqual(orders[-1]["id"], _order_id(200))

    async def test_empty_history(self) -> None:
        api = _Api([])
        guest = api.add_user(PHONE)
        response = await api.get(guest)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"orders": []})
        self._assert_archive_request(api, PHONE)

    async def test_status_comes_from_guest_status(self) -> None:
        from unittest.mock import patch

        orders = [
            _order(
                1,
                status="Waiting",
                service="DeliveryByCourier",
                items=[_product(2), _product(1, deleted=True), _service()],
                total=700,
            ),
            _order(2, status="Waiting", service="DeliveryByClient"),
            _order(3, status="Closed", service="DeliveryByClient"),
        ]
        api = _Api(orders)
        guest = api.add_user(PHONE)
        with patch("app.orders.history.guest_status", wraps=guest_status) as mapped:
            response = await api.get(guest)

        self.assertEqual(response.status_code, 200, response.text)
        rows = response.json()["orders"]
        self.assertEqual(
            [row["status"] for row in rows],
            [
                guest_status("Waiting", "delivery"),
                guest_status("Waiting", "pickup"),
                guest_status("Closed", "pickup"),
            ],
        )
        self.assertEqual(rows[0]["fulfillment"], "delivery")
        self.assertEqual(rows[1]["fulfillment"], "pickup")
        self.assertEqual(rows[0]["sum"], 700)
        self.assertEqual(rows[0]["created_at"], "2026-12-17 15:00:00.000")
        self.assertEqual(rows[0]["number"], 1)
        self.assertEqual(rows[1]["number"], 2)
        self.assertIsNone(rows[1]["address"])
        self.assertEqual(
            rows[0]["address"],
            {
                "title": None,
                "street": "Ленина",
                "house": "1",
                "apartment": "2",
                "entrance": "3",
                "floor": "4",
                "intercom": "5",
                "latitude": 42.98,
                "longitude": 47.50,
            },
        )
        self.assertEqual(
            rows[0]["items"],
            [
                {
                    "product_id": DISH,
                    "size_id": SIZE,
                    "name": "Классический гиро",
                    "quantity": 2,
                    "price": 350.0,
                    "service_id": None,
                    "image_url": None,
                }
            ],
        )
        self.assertEqual(
            [call.args for call in mapped.call_args_list],
            [
                ("Waiting", "delivery"),
                ("Waiting", "pickup"),
                ("Closed", "pickup"),
            ],
        )

    async def test_online_early_kitchen_status_is_paid(self) -> None:
        for status in ("Unconfirmed", "WaitCooking", "ReadyForCooking"):
            with self.subTest(status=status):
                api = _Api([_order(1, status=status)])
                guest = api.add_user(PHONE)
                api.add_local_order(guest, _order_id(1), "online")
                response = await api.get(guest)

                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["orders"][0]["status"], "Оплачен")

    async def test_on_receipt_unconfirmed_stays_accepted(self) -> None:
        api = _Api([_order(1, status="Unconfirmed")])
        guest = api.add_user(PHONE)
        api.add_local_order(guest, _order_id(1), "on_receipt")
        response = await api.get(guest)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["orders"][0]["status"], "Принят")

    async def test_online_cooking_started_is_cooking(self) -> None:
        api = _Api([_order(1, status="CookingStarted")])
        guest = api.add_user(PHONE)
        api.add_local_order(guest, _order_id(1), "online")
        response = await api.get(guest)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["orders"][0]["status"], "Готовится")

    async def test_online_cancelled_is_cancelled(self) -> None:
        api = _Api([_order(1, status="Cancelled")])
        guest = api.add_user(PHONE)
        api.add_local_order(guest, _order_id(1), "online")
        response = await api.get(guest)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["orders"][0]["status"], "Отменён")

    async def test_history_network_error_is_retried_once(self) -> None:
        api = _Api([])
        api.iiko.history_network_failures = 1
        guest = api.add_user(PHONE)
        response = await api.get(guest)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"orders": []})
        self.assertEqual(api.iiko.paths().count(_HISTORY), 2)

    async def test_history_network_error_twice_is_502(self) -> None:
        api = _Api([])
        api.iiko.history_network_failures = 2
        guest = api.add_user(PHONE)
        response = await api.get(guest)

        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(
            response.json()["message"],
            "iiko network error calling /api/1/deliveries/history/by_delivery_date_and_phone",
        )
        self.assertEqual(api.iiko.paths().count(_HISTORY), 2)

    async def test_rejected_token_is_retried_once(self) -> None:
        api = _Api([_order(1)], auth=_Auth("token-old"))
        guest = api.add_user(PHONE)
        response = await api.get(guest)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(api.auth.invalidated, 1)
        self.assertGreaterEqual(len(api.iiko.bodies(_ORGANIZATIONS)), 2)
        self.assertTrue(_FORBIDDEN.isdisjoint(api.iiko.paths()))

    async def test_missing_token_is_401(self) -> None:
        api = _Api()
        response = await api.get(None)

        self.assertEqual(response.status_code, 401)
        self.assertEqual(api.iiko.paths(), [])

    async def test_failed_local_order_is_cancelled_in_history(self) -> None:
        api = _Api([])
        guest = api.add_user(PHONE)
        saved = api.add_saved_order(
            guest,
            payment="on_receipt",
            guest_status=None,
            submit_state="failed",
            correlation_id=CORR,
        )
        response = await api.get(guest)

        self.assertEqual(response.status_code, 200, response.text)
        rows = response.json()["orders"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], str(saved.id))
        self.assertEqual(rows[0]["status"], "Отменён")
        self.assertIsNone(rows[0]["number"])
        self._assert_archive_request(api, PHONE)

    async def test_cancelled_unpaid_online_is_in_history(self) -> None:
        api = _Api([])
        guest = api.add_user(PHONE)
        saved = api.add_saved_order(
            guest,
            fulfillment="delivery",
            dishes_total="700.00",
            delivery_fee="150.00",
            quantity=2,
        )
        response = await api.get(guest)

        self.assertEqual(response.status_code, 200, response.text)
        rows = response.json()["orders"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], str(saved.id))
        self.assertEqual(rows[0]["status"], "Отменён")
        self.assertEqual(rows[0]["fulfillment"], "delivery")
        self.assertEqual(rows[0]["sum"], 850.0)
        self.assertEqual(rows[0]["created_at"], "2026-12-17 14:44:05.123")
        self.assertIsNone(rows[0]["number"])
        self.assertEqual(
            rows[0]["address"],
            {
                "title": "Дом",
                "street": "Ленина",
                "house": "1",
                "apartment": "2",
                "entrance": "3",
                "floor": "4",
                "intercom": "5",
                "latitude": 42.98,
                "longitude": 47.50,
            },
        )
        self.assertEqual(
            rows[0]["items"],
            [
                {
                    "product_id": DISH,
                    "size_id": SIZE,
                    "name": "Классический гиро",
                    "quantity": 2,
                    "price": 350.0,
                    "service_id": "menu-ext",
                    "image_url": "https://cdn.example/gyro.jpg",
                }
            ],
        )
        self._assert_archive_request(api, PHONE)

    async def test_unpaid_younger_than_15_minutes_stays_out(self) -> None:
        api = _Api([])
        guest = api.add_user(PHONE)
        api.add_saved_order(
            guest,
            guest_status=None,
            submit_state="pending",
            created_at=NOW - timedelta(minutes=5),
        )
        response = await api.get(guest)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"orders": []})

    async def test_iiko_row_is_not_duplicated_from_local(self) -> None:
        api = _Api([_order(1, status="Cancelled")])
        guest = api.add_user(PHONE)
        api.add_saved_order(guest, order_id=_order_id(1), correlation_id=None)
        response = await api.get(guest)

        self.assertEqual(response.status_code, 200, response.text)
        rows = response.json()["orders"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], _order_id(1))
        self.assertEqual(rows[0]["status"], "Отменён")

    async def test_other_guest_does_not_see_local_cancel(self) -> None:
        api = _Api([])
        guest = api.add_user(PHONE)
        other = api.add_user(OTHER)
        api.add_saved_order(other)
        response = await api.get(guest)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"orders": []})

    async def test_merged_history_is_newest_first_and_capped_at_200(self) -> None:
        api = _Api([_order(number) for number in range(1, 201)])
        guest = api.add_user(PHONE)
        newer = api.add_saved_order(guest, created_at=NOW - timedelta(minutes=1))
        response = await api.get(guest)

        self.assertEqual(response.status_code, 200, response.text)
        rows = response.json()["orders"]
        self.assertEqual(len(rows), 200)
        self.assertEqual(rows[0]["id"], str(newer.id))
        self.assertEqual(rows[0]["status"], "Отменён")
        self.assertEqual(rows[1]["id"], _order_id(1))
        self.assertEqual(rows[-1]["id"], _order_id(199))
        self.assertNotIn(_order_id(200), [row["id"] for row in rows])

    async def test_local_order_fills_photo_and_service_id(self) -> None:
        api = _Api([_order(1, status="Closed")])
        guest = api.add_user(PHONE)
        api.add_local_order(guest, _order_id(1), "on_receipt")
        response = await api.get(guest)

        self.assertEqual(response.status_code, 200, response.text)
        row = response.json()["orders"][0]
        self.assertEqual(row["number"], 1)
        self.assertIsNone(row["address"])
        self.assertEqual(row["items"][0]["service_id"], "menu-ext")
        self.assertEqual(row["items"][0]["image_url"], "https://cdn.example/gyro.jpg")

    async def test_local_delivery_address_keeps_the_saved_title(self) -> None:
        api = _Api([_order(1, status="Closed", service="DeliveryByCourier")])
        guest = api.add_user(PHONE)
        api.add_saved_order(
            guest,
            payment="on_receipt",
            guest_status="Выполнен",
            submit_state="accepted",
            correlation_id=CORR,
            fulfillment="delivery",
            order_id=_order_id(1),
        )
        response = await api.get(guest)

        self.assertEqual(response.status_code, 200, response.text)
        row = response.json()["orders"][0]
        self.assertEqual(row["number"], 1)
        self.assertEqual(row["address"]["title"], "Дом")
        self.assertEqual(row["address"]["street"], "Ленина")
        self.assertEqual(row["items"][0]["service_id"], "menu-ext")
        self.assertEqual(row["items"][0]["image_url"], "https://cdn.example/gyro.jpg")

    async def test_repeated_history_reuses_cached_organization(self) -> None:
        api = _Api([_order(1)])
        api.application.state.iiko_cache = create_iiko_cache()
        guest = api.add_user(PHONE)
        first = await api.get(guest)
        second = await api.get(guest)

        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(api.iiko.bodies(_ORGANIZATIONS), [{"returnAdditionalInfo": True}])
        self.assertEqual(api.iiko.paths().count(_HISTORY), 2)
        self.assertTrue(_FORBIDDEN.isdisjoint(api.iiko.paths()))
