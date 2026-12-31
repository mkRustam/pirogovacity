"""GET /me/orders/{order_id} with iiko replaced by an in-memory transport.

No live iiko and no Postgres. A skipped database check is not part of this
file: these tests never open one.
"""

import ast
import json
import unittest
import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from decimal import Decimal
from pathlib import Path

import httpx
from fastapi import FastAPI
from sqlalchemy.dialects import postgresql

from app.config import Settings
from app.deps import get_session
from app.iiko.cache import create_iiko_cache
from app.iiko.errors import IikoError
from app.main import iiko_error_handler
from app.models import Order, OrderItem, User
from app.orders.active import router
from app.orders.status import guest_status
from app.tokens import issue_access_token

ORG = "15576554-4ecb-4a45-928a-31af7dc91b74"
DISH = "11111111-1111-4111-8111-111111111111"
SIZE = "22222222-2222-4222-8222-222222222222"
CORR = "99999999-9999-4999-8999-999999999999"
_SECRET = "test-jwt-secret-with-32-bytes-ok"
_SERVER = Path(__file__).resolve().parents[1]
_COMMAND = "/api/1/commands/status"
_BY_ID = "/api/1/deliveries/by_id"
_ORGANIZATIONS = "/api/1/organizations"
_FORBIDDEN = {
    "/api/1/deliveries/create",
    "/api/1/deliveries/history/by_delivery_date_and_phone",
    "/api/1/loyalty/iiko/customer/create_or_update",
    "/api/1/deliveries/add_payments",
}
_CREATED = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)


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
        self.unauthorized = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.url.path, body))
        if self.unauthorized and request.url.path == _COMMAND:
            self.unauthorized -= 1
            return httpx.Response(
                401,
                json={"correlationId": "corr-401", "errorDescription": "Unauthorized"},
            )
        payload = self.responses.get(request.url.path)
        if payload is None:
            return httpx.Response(500, json={"errorDescription": f"unexpected {request.url.path}"})
        status = payload.pop("_status", None)
        if isinstance(status, int):
            return httpx.Response(status, json=payload)
        return httpx.Response(200, json=payload)

    def paths(self) -> list[str]:
        return [path for path, _body in self.calls]

    def bodies(self, path: str) -> list[dict | None]:
        return [body for called, body in self.calls if called == path]


def _organizations() -> dict:
    return {
        "correlationId": "corr-org",
        "organizations": [{"id": ORG, "name": "Пирогова City"}],
    }


def _command(state: str) -> dict:
    if state == "Error":
        return {"state": "Error", "exception": None, "errorReason": "rejected"}
    return {"state": state}


def _by_id(order_id: uuid.UUID, status: str, *, creation: str = "Success") -> dict:
    order: dict | None = {"status": status} if creation == "Success" else None
    return {
        "correlationId": "corr-by-id",
        "orders": [
            {
                "id": str(order_id),
                "organizationId": ORG,
                "timestamp": 10,
                "creationStatus": creation,
                "order": order,
            }
        ],
    }


class _Rows:
    def __init__(self, rows: list[object]) -> None:
        self._rows = rows

    def all(self) -> list[object]:
        return list(self._rows)


def _snapshot(order: Order) -> dict[str, object]:
    return {
        "submit_state": order.submit_state,
        "guest_status": order.guest_status,
        "iiko_status": order.iiko_status,
    }


class MemoryStore:
    def __init__(self) -> None:
        self.users: dict[uuid.UUID, User] = {}
        self.orders: dict[uuid.UUID, Order] = {}
        self.items: dict[uuid.UUID, list[OrderItem]] = {}
        self.commits = 0


class MemorySession:
    """Request session. An uncommitted status change is restored."""

    def __init__(self, store: MemoryStore) -> None:
        self.store = store
        self._originals: dict[uuid.UUID, dict[str, object]] = {}
        self.committed = False

    async def get(self, entity: type[object], ident: uuid.UUID, **_kwargs: object) -> object | None:
        if entity is User:
            return self.store.users.get(ident)
        if entity is Order:
            row = self.store.orders.get(ident)
            if row is None:
                return None
            self._originals.setdefault(row.id, _snapshot(row))
            return row
        raise AssertionError(entity)

    async def scalars(self, statement: object, **_kwargs: object) -> _Rows:
        descriptions = statement.column_descriptions  # type: ignore[attr-defined]
        entity = descriptions[0].get("entity")
        compiled = statement.compile(dialect=postgresql.dialect())  # type: ignore[attr-defined]
        if entity is Order:
            values = [value for key, value in compiled.params.items() if "user_id" in key]
            rows = list(self.store.orders.values())
            if values:
                rows = [row for row in rows if row.user_id == values[0]]
            rows.sort(key=lambda row: row.created_at, reverse=True)
            return _Rows(rows)
        if entity is not OrderItem:
            raise AssertionError(descriptions)
        values = [value for key, value in compiled.params.items() if "order_id" in key]
        if len(values) != 1 or not isinstance(values[0], uuid.UUID):
            raise AssertionError(compiled.params)
        order_id: uuid.UUID = values[0]
        rows = list(self.store.items.get(order_id, []))
        rows.sort(key=lambda row: row.id)
        return _Rows(rows)

    async def commit(self) -> None:
        self.committed = True
        self.store.commits += 1

    def drop_pending(self) -> None:
        if self.committed:
            return
        for order_id, state in self._originals.items():
            row = self.store.orders.get(order_id)
            if row is None:
                continue
            for name, value in state.items():
                setattr(row, name, value)


class _Api:
    def __init__(self, responses: dict[str, dict] | None = None) -> None:
        payload = {_ORGANIZATIONS: _organizations()}
        if responses:
            payload.update(responses)
        self.iiko = _Iiko(payload)
        self.store = MemoryStore()
        self.auth = _Auth()
        application = FastAPI()
        application.include_router(router)
        application.add_exception_handler(IikoError, iiko_error_handler)
        application.state.settings = _settings()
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

    def add_user(self, phone: str) -> User:
        user = User(
            id=uuid.uuid4(),
            phone=phone,
            name="",
            email="",
            created_at=_CREATED,
        )
        self.store.users[user.id] = user
        return user

    def add_order(
        self,
        user: User,
        *,
        fulfillment: str = "pickup",
        submit_state: str = "pending",
        guest_status: str | None = None,
        iiko_status: str | None = None,
        dishes_total: str = "350.00",
        delivery_fee: str | None = None,
        correlation_id: str | None = CORR,
        quantity: int = 1,
        payment: str = "on_receipt",
        confirmation_url: str | None = None,
        payment_expires_at: datetime | None = None,
        created_at: datetime | None = None,
        image_url: str | None = None,
    ) -> Order:
        order = Order(
            id=uuid.uuid4(),
            user_id=user.id,
            fulfillment=fulfillment,
            submit_state=submit_state,
            guest_status=guest_status,
            iiko_status=iiko_status,
            correlation_id=correlation_id,
            comment=None,
            complete_before=None,
            payment=payment,
            dishes_total=Decimal(dishes_total),
            delivery_fee=None if delivery_fee is None else Decimal(delivery_fee),
            yookassa_confirmation_url=confirmation_url,
            payment_expires_at=payment_expires_at,
            created_at=_CREATED if created_at is None else created_at,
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
                quantity=quantity,
                unit_price=Decimal("350.00"),
                image_url=image_url,
            )
        ]
        return order

    def headers(self, user: User) -> dict[str, str]:
        return {"Authorization": f"Bearer {issue_access_token(user.id, _SECRET)}"}

    async def get(self, order_id: uuid.UUID, user: User) -> httpx.Response:
        return await self._get(f"/me/orders/{order_id}", user)

    async def list_active(self, user: User | None = None) -> httpx.Response:
        headers = None if user is None else self.headers(user)
        return await self._get("/me/orders/active", user, headers=headers)

    async def _get(
        self,
        path: str,
        user: User | None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        transport = httpx.MockTransport(self.iiko)
        async with httpx.AsyncClient(transport=transport) as iiko_client:
            self.application.state.http_client = iiko_client
            asgi = httpx.ASGITransport(app=self.application)
            async with httpx.AsyncClient(transport=asgi, base_url="http://test") as api:
                request_headers = headers
                if request_headers is None and user is not None:
                    request_headers = self.headers(user)
                return await api.get(path, headers=request_headers)


class ActiveOrderTests(unittest.IsolatedAsyncioTestCase):
    def _assert_no_forbidden(self, api: _Api) -> None:
        self.assertTrue(_FORBIDDEN.isdisjoint(api.iiko.paths()))

    def test_route_is_get_one_order(self) -> None:
        paths = [
            (tuple(sorted(route.methods or [])), route.path)  # type: ignore[attr-defined]
            for route in router.routes
        ]
        self.assertEqual(
            paths,
            [
                (("GET",), "/me/orders/active"),
                (("GET",), "/me/orders/{order_id}"),
            ],
        )

    def test_status_map_is_unchanged_and_active_calls_it(self) -> None:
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

        source = (_SERVER / "app" / "orders" / "active.py").read_text()
        tree = ast.parse(source)
        imported = False
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and node.module == "app.orders.status":
                imported = any(alias.name == "guest_status" for alias in node.names)
            if isinstance(node, (ast.Import, ast.ImportFrom)) and getattr(node, "module", None) == "app.main":
                self.fail("app.main is imported at module level")
        self.assertTrue(imported)
        called = any(
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "guest_status"
            for node in ast.walk(tree)
        )
        self.assertTrue(called)
        handler = next(
            node
            for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "get_order"
        )
        inside = any(
            isinstance(node, ast.ImportFrom) and node.module == "app.main" and any(
                alias.name == "_load_iiko" for alias in node.names
            )
            for node in ast.walk(handler)
        )
        self.assertTrue(inside)
        for label in ("Готовится", "Готов к выдаче", "Передан курьеру", "Выполнен", "Отменён"):
            self.assertNotIn(label, source)

    async def test_pending_success_accepts_with_one_command_status(self) -> None:
        api = _Api({_COMMAND: _command("Success"), _BY_ID: _by_id(uuid.uuid4(), "CookingStarted")})
        user = api.add_user("+79990001122")
        order = api.add_order(user)
        response = await api.get(order.id, user)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(),
            {
                "id": str(order.id),
                "guest_status": "Принят",
                "fulfillment": "pickup",
                "submit_state": "accepted",
                "address": None,
                "time": "asap",
                "payment": "on_receipt",
                "items": [
                    {
                        "service_id": "menu-ext",
                        "product_id": DISH,
                        "size_id": SIZE,
                        "name": "Классический гиро",
                        "quantity": 1,
                        "unit_price": "350.00",
                        "image_url": None,
                    }
                ],
                "dishes_total": "350.00",
                "delivery_fee": None,
                "total": "350.00",
            },
        )
        self._assert_no_forbidden(api)
        self.assertEqual(api.iiko.paths().count(_COMMAND), 1)
        self.assertNotIn(_BY_ID, api.iiko.paths())
        self.assertEqual(
            api.iiko.bodies(_COMMAND),
            [{"organizationId": ORG, "correlationId": CORR}],
        )
        self.assertEqual(api.iiko.bodies(_ORGANIZATIONS), [{"returnAdditionalInfo": True}])
        saved = api.store.orders[order.id]
        self.assertEqual(saved.submit_state, "accepted")
        self.assertEqual(saved.guest_status, "Принят")
        self.assertIsNone(saved.iiko_status)
        self.assertEqual(api.store.commits, 1)

    async def test_command_error_marks_the_order_failed(self) -> None:
        api = _Api({_COMMAND: _command("Error")})
        user = api.add_user("+79990001122")
        order = api.add_order(user)
        response = await api.get(order.id, user)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["submit_state"], "failed")
        self.assertEqual(body["guest_status"], "Отменён")
        self.assertEqual(api.iiko.paths().count(_COMMAND), 1)
        self.assertNotIn(_BY_ID, api.iiko.paths())
        self._assert_no_forbidden(api)
        saved = api.store.orders[order.id]
        self.assertEqual(saved.submit_state, "failed")
        self.assertEqual(saved.guest_status, "Отменён")
        self.assertIsNone(saved.iiko_status)
        self.assertEqual(api.store.commits, 1)
        calls = len(api.iiko.calls)
        again = await api.get(order.id, user)
        self.assertEqual(again.status_code, 200, again.text)
        self.assertEqual(again.json()["submit_state"], "failed")
        self.assertEqual(again.json()["guest_status"], "Отменён")
        self.assertEqual(len(api.iiko.calls), calls)

    async def test_in_progress_stays_pending_until_a_later_get(self) -> None:
        api = _Api({_COMMAND: _command("InProgress")})
        user = api.add_user("+79990001122")
        order = api.add_order(user)
        first = await api.get(order.id, user)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["submit_state"], "pending")
        self.assertIsNone(first.json()["guest_status"])
        self.assertEqual(api.store.orders[order.id].submit_state, "pending")
        self.assertEqual(api.store.commits, 0)
        self.assertEqual(api.iiko.paths().count(_COMMAND), 1)
        api.iiko.responses[_COMMAND] = _command("Success")
        second = await api.get(order.id, user)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json()["guest_status"], "Принят")
        self.assertEqual(second.json()["submit_state"], "accepted")
        self.assertEqual(api.iiko.paths().count(_COMMAND), 2)
        self.assertNotIn(_BY_ID, api.iiko.paths())

    async def test_http_error_from_command_status_leaves_the_order_pending(self) -> None:
        api = _Api({_COMMAND: {"_status": 500, "errorDescription": "boom", "correlationId": "corr-err"}})
        user = api.add_user("+79990001122")
        order = api.add_order(user)
        response = await api.get(order.id, user)
        self.assertEqual(response.status_code, 500, response.text)
        self.assertEqual(api.store.orders[order.id].submit_state, "pending")
        self.assertIsNone(api.store.orders[order.id].guest_status)
        self.assertEqual(api.store.commits, 0)
        self.assertEqual(api.iiko.paths().count(_COMMAND), 1)
        self.assertEqual(api.auth.invalidated, 0)

    async def test_rejected_token_is_retried_once(self) -> None:
        api = _Api({_COMMAND: _command("Success")})
        api.iiko.unauthorized = 1
        user = api.add_user("+79990001122")
        order = api.add_order(user)
        response = await api.get(order.id, user)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["submit_state"], "accepted")
        self.assertEqual(response.json()["guest_status"], "Принят")
        self.assertEqual(api.auth.invalidated, 1)
        self.assertEqual(api.iiko.paths().count(_COMMAND), 2)
        self.assertEqual(api.iiko.paths().count(_ORGANIZATIONS), 1)
        self.assertEqual(api.iiko.bodies(_ORGANIZATIONS), [{"returnAdditionalInfo": True}])
        self.assertEqual(api.iiko.bodies(_COMMAND)[-1], {"organizationId": ORG, "correlationId": CORR})

    async def test_accepted_get_reads_by_id_and_skips_command_status(self) -> None:
        api = _Api({_COMMAND: _command("Success")})
        user = api.add_user("+79990001122")
        order = api.add_order(user)
        opened = await api.get(order.id, user)
        self.assertEqual(opened.status_code, 200, opened.text)
        self.assertEqual(api.iiko.paths().count(_COMMAND), 1)
        self.assertNotIn(_BY_ID, api.iiko.paths())
        api.iiko.responses[_BY_ID] = _by_id(order.id, "CookingStarted")
        again = await api.get(order.id, user)
        self.assertEqual(again.status_code, 200, again.text)
        body = again.json()
        self.assertEqual(body["guest_status"], "Готовится")
        self.assertEqual(body["fulfillment"], "pickup")
        self.assertEqual(body["submit_state"], "accepted")
        self.assertEqual(api.iiko.paths().count(_COMMAND), 1)
        self.assertEqual(api.iiko.paths().count(_BY_ID), 1)
        self.assertEqual(
            api.iiko.bodies(_BY_ID),
            [{"organizationId": ORG, "orderIds": [str(order.id)]}],
        )
        self.assertEqual(
            api.iiko.bodies(_ORGANIZATIONS),
            [{"returnAdditionalInfo": True}],
        )
        saved = api.store.orders[order.id]
        self.assertEqual(saved.iiko_status, "CookingStarted")
        self.assertEqual(saved.guest_status, "Готовится")
        self.assertEqual(saved.submit_state, "accepted")
        self._assert_no_forbidden(api)

    async def test_waiting_follows_fulfillment(self) -> None:
        pickup_api = _Api()
        pickup_user = pickup_api.add_user("+79990001122")
        pickup = pickup_api.add_order(
            pickup_user,
            submit_state="accepted",
            guest_status="Принят",
        )
        pickup_api.iiko.responses[_BY_ID] = _by_id(pickup.id, "Waiting")
        pickup_response = await pickup_api.get(pickup.id, pickup_user)
        self.assertEqual(pickup_response.status_code, 200, pickup_response.text)
        self.assertEqual(pickup_response.json()["guest_status"], "Готов к выдаче")
        self.assertEqual(pickup_api.store.orders[pickup.id].iiko_status, "Waiting")
        self.assertNotIn(_COMMAND, pickup_api.iiko.paths())

        delivery_api = _Api()
        delivery_user = delivery_api.add_user("+79990003344")
        delivery = delivery_api.add_order(
            delivery_user,
            fulfillment="delivery",
            submit_state="accepted",
            guest_status="Принят",
            dishes_total="700.00",
            delivery_fee="150.00",
            quantity=2,
        )
        delivery_api.iiko.responses[_BY_ID] = _by_id(delivery.id, "Waiting")
        delivery_response = await delivery_api.get(delivery.id, delivery_user)
        self.assertEqual(delivery_response.status_code, 200, delivery_response.text)
        body = delivery_response.json()
        self.assertEqual(body["guest_status"], "Готовится")
        self.assertEqual(body["fulfillment"], "delivery")
        self.assertEqual(body["dishes_total"], "700.00")
        self.assertEqual(body["delivery_fee"], "150.00")
        self.assertEqual(body["total"], "850.00")
        self.assertEqual(body["items"][0]["quantity"], 2)
        self.assertEqual(delivery_api.store.orders[delivery.id].iiko_status, "Waiting")
        self.assertNotIn(_COMMAND, delivery_api.iiko.paths())
        self._assert_no_forbidden(delivery_api)

    async def test_foreign_and_missing_orders_are_404(self) -> None:
        api = _Api({_COMMAND: _command("Success")})
        owner = api.add_user("+79990001122")
        other = api.add_user("+79990002233")
        order = api.add_order(owner)
        foreign = await api.get(order.id, other)
        self.assertEqual(foreign.status_code, 404, foreign.text)
        self.assertEqual(foreign.json()["detail"], "order not found")
        missing = await api.get(uuid.uuid4(), owner)
        self.assertEqual(missing.status_code, 404, missing.text)
        self.assertEqual(missing.json()["detail"], "order not found")
        self.assertEqual(api.iiko.calls, [])
        self.assertEqual(api.store.orders[order.id].submit_state, "pending")
        self.assertEqual(api.store.commits, 0)

    async def test_unpaid_online_get_reads_the_local_row(self) -> None:
        api = _Api({_COMMAND: _command("Success")})
        user = api.add_user("+79990001122")
        order = api.add_order(
            user,
            payment="online",
            submit_state="pending",
            correlation_id=None,
        )
        response = await api.get(order.id, user)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["submit_state"], "pending")
        self.assertIsNone(body["guest_status"])
        self.assertEqual(body["id"], str(order.id))
        self.assertEqual(api.iiko.calls, [])
        self.assertNotIn(_COMMAND, api.iiko.paths())
        self.assertEqual(api.store.orders[order.id].submit_state, "pending")
        self.assertIsNone(api.store.orders[order.id].guest_status)
        self.assertIsNone(api.store.orders[order.id].correlation_id)
        self.assertEqual(api.store.commits, 0)

    async def test_paid_online_before_create_keeps_empty_guest_status(self) -> None:
        api = _Api({_COMMAND: _command("Success")})
        user = api.add_user("+79990001122")
        order = api.add_order(
            user,
            payment="online",
            submit_state="pending",
            guest_status=None,
            correlation_id=None,
        )
        response = await api.get(order.id, user)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertIsNone(body["guest_status"])
        self.assertEqual(body["submit_state"], "pending")
        self.assertEqual(api.iiko.calls, [])
        self.assertNotIn(_COMMAND, api.iiko.paths())
        self.assertEqual(api.store.commits, 0)

    async def test_cancelled_get_reads_the_local_row(self) -> None:
        api = _Api({_COMMAND: _command("Success"), _BY_ID: _by_id(uuid.uuid4(), "CookingStarted")})
        user = api.add_user("+79990001122")
        order = api.add_order(
            user,
            payment="online",
            submit_state="cancelled",
            guest_status="Отменён",
            correlation_id=None,
        )
        response = await api.get(order.id, user)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["submit_state"], "cancelled")
        self.assertEqual(body["guest_status"], "Отменён")
        self.assertEqual(api.iiko.calls, [])
        self.assertNotIn(_COMMAND, api.iiko.paths())
        self.assertNotIn(_BY_ID, api.iiko.paths())
        self.assertEqual(api.store.commits, 0)

        with_correlation = api.add_order(
            user,
            payment="online",
            submit_state="cancelled",
            guest_status="Отменён",
            correlation_id=CORR,
        )
        again = await api.get(with_correlation.id, user)
        self.assertEqual(again.status_code, 200, again.text)
        self.assertEqual(again.json()["submit_state"], "cancelled")
        self.assertEqual(api.iiko.calls, [])
        self.assertEqual(api.store.commits, 0)

    async def test_online_pending_with_correlation_still_settles(self) -> None:
        api = _Api({_COMMAND: _command("Success")})
        user = api.add_user("+79990001122")
        order = api.add_order(user, payment="online", submit_state="pending")
        response = await api.get(order.id, user)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["submit_state"], "accepted")
        self.assertEqual(response.json()["guest_status"], "Оплачен")
        self.assertEqual(api.store.orders[order.id].guest_status, "Оплачен")
        self.assertEqual(api.iiko.paths().count(_COMMAND), 1)
        self.assertNotIn(_BY_ID, api.iiko.paths())
        self._assert_no_forbidden(api)

    async def test_online_in_progress_keeps_empty_guest_status(self) -> None:
        api = _Api({_COMMAND: _command("InProgress")})
        user = api.add_user("+79990001122")
        order = api.add_order(user, payment="online", submit_state="pending")
        response = await api.get(order.id, user)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertIsNone(body["guest_status"])
        self.assertEqual(body["submit_state"], "pending")
        self.assertEqual(api.iiko.paths().count(_COMMAND), 1)
        self.assertNotIn(_BY_ID, api.iiko.paths())
        self.assertIsNone(api.store.orders[order.id].guest_status)
        self.assertEqual(api.store.orders[order.id].submit_state, "pending")
        self.assertEqual(api.store.commits, 0)

    async def test_accepted_online_early_kitchen_stays_paid(self) -> None:
        api = _Api()
        user = api.add_user("+79990001122")
        order = api.add_order(
            user,
            payment="online",
            submit_state="accepted",
            guest_status="Оплачен",
        )
        api.iiko.responses[_BY_ID] = _by_id(order.id, "WaitCooking")
        response = await api.get(order.id, user)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["guest_status"], "Оплачен")
        self.assertEqual(response.json()["submit_state"], "accepted")
        self.assertEqual(api.iiko.paths().count(_BY_ID), 1)
        self.assertNotIn(_COMMAND, api.iiko.paths())
        self.assertEqual(api.store.orders[order.id].guest_status, "Оплачен")
        self.assertEqual(api.store.orders[order.id].iiko_status, "WaitCooking")

    async def test_get_returns_address_time_payment_and_photo(self) -> None:
        api = _Api()
        user = api.add_user("+79990001122")
        order = api.add_order(
            user,
            fulfillment="delivery",
            submit_state="accepted",
            guest_status="Принят",
            payment="online",
            correlation_id=None,
        )
        order.complete_before = datetime(2026, 12, 17, 16, 0, tzinfo=ZoneInfo("Europe/Moscow"))
        order.title = "Дом"
        order.street = "улица Пирогова"
        order.house = "4"
        order.apartment = "12"
        order.entrance = "2"
        order.floor = "3"
        order.intercom = "12K"
        order.latitude = 42.97
        order.longitude = 47.50
        api.store.items[order.id][0].image_url = "https://cdn.example/gyro.jpg"
        response = await api.get(order.id, user)
        body = response.json()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(body["payment"], "online")
        self.assertEqual(body["time"], "2026-12-17 16:00:00.000")
        self.assertEqual(
            body["address"],
            {
                "title": "Дом",
                "street": "улица Пирогова",
                "house": "4",
                "apartment": "12",
                "entrance": "2",
                "floor": "3",
                "intercom": "12K",
                "latitude": 42.97,
                "longitude": 47.50,
            },
        )
        self.assertEqual(body["items"][0]["image_url"], "https://cdn.example/gyro.jpg")
        self.assertEqual(api.iiko.paths(), [])

    async def test_accepted_online_unconfirmed_stays_paid(self) -> None:
        api = _Api()
        user = api.add_user("+79990001122")
        order = api.add_order(
            user,
            payment="online",
            submit_state="accepted",
            guest_status="Оплачен",
        )
        api.iiko.responses[_BY_ID] = _by_id(order.id, "Unconfirmed")
        response = await api.get(order.id, user)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["guest_status"], "Оплачен")
        self.assertEqual(response.json()["submit_state"], "accepted")
        self.assertEqual(api.iiko.paths().count(_BY_ID), 1)
        self.assertEqual(api.store.orders[order.id].guest_status, "Оплачен")
        self.assertEqual(api.store.orders[order.id].iiko_status, "Unconfirmed")

    async def test_active_list_requires_a_token(self) -> None:
        api = _Api()
        response = await api.list_active()
        self.assertEqual(response.status_code, 401, response.text)

    async def test_active_list_includes_unpaid_online_and_skips_done(self) -> None:
        api = _Api({_COMMAND: _command("Success")})
        user = api.add_user("+79990001122")
        other = api.add_user("+79990003344")
        unpaid = api.add_order(
            user,
            payment="online",
            submit_state="pending",
            correlation_id=None,
            confirmation_url="https://yoomoney.example/pay",
            payment_expires_at=datetime(2026, 12, 17, 12, 15, tzinfo=timezone.utc),
            image_url="https://cdn.example/gyro.jpg",
        )
        accepted = api.add_order(
            user,
            submit_state="accepted",
            guest_status="Принят",
            created_at=datetime(2026, 12, 17, 11, 0, tzinfo=timezone.utc),
        )
        api.iiko.responses[_BY_ID] = _by_id(accepted.id, "CookingStarted")
        api.add_order(
            user,
            submit_state="accepted",
            guest_status="Выполнен",
            created_at=datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc),
        )
        api.add_order(
            user,
            payment="online",
            submit_state="cancelled",
            guest_status="Отменён",
            correlation_id=None,
            created_at=datetime(2026, 12, 16, 11, 0, tzinfo=timezone.utc),
        )
        api.add_order(
            user,
            submit_state="failed",
            guest_status=None,
            created_at=datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc),
        )
        api.add_order(other, submit_state="pending")
        response = await api.list_active(user)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        ids = [row["id"] for row in body["orders"]]
        self.assertEqual(ids, [str(unpaid.id), str(accepted.id)])
        first = body["orders"][0]
        self.assertEqual(first["payment"], "online")
        self.assertEqual(first["submit_state"], "pending")
        self.assertIsNone(first["guest_status"])
        self.assertEqual(first["fulfillment"], "pickup")
        self.assertEqual(first["total"], "350.00")
        self.assertEqual(first["created_at"], "2026-12-17 15:00:00.000")
        self.assertEqual(first["confirmation_url"], "https://yoomoney.example/pay")
        self.assertTrue(first["payment_expires_at"].startswith("2026-12-17T12:15:00"))
        self.assertEqual(first["items"][0]["image_url"], "https://cdn.example/gyro.jpg")
        second = body["orders"][1]
        self.assertEqual(second["guest_status"], "Готовится")
        self.assertEqual(second["submit_state"], "accepted")
        self.assertIsNone(second["confirmation_url"])
        self.assertEqual(api.iiko.paths().count(_BY_ID), 1)
        self.assertNotIn(_COMMAND, api.iiko.paths())
        self._assert_no_forbidden(api)

    async def test_get_order_does_not_return_410_when_iiko_command_is_missing(self) -> None:
        api = _Api(
            {
                _COMMAND: {
                    "_status": 410,
                    "errorDescription": "Command not found in commands storage",
                    "correlationId": CORR,
                }
            }
        )
        user = api.add_user("+79990001122")
        order = api.add_order(user, submit_state="pending", correlation_id=CORR)
        api.iiko.responses[_BY_ID] = _by_id(order.id, "CookingStarted")
        listed = await api.list_active(user)
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual([row["id"] for row in listed.json()["orders"]], [str(order.id)])
        api.iiko.responses[_COMMAND] = {
            "_status": 410,
            "errorDescription": "Command not found in commands storage",
            "correlationId": CORR,
        }
        one = await api.get(order.id, user)
        self.assertEqual(one.status_code, 200, one.text)
        body = one.json()
        self.assertEqual(body["id"], str(order.id))
        self.assertEqual(body["submit_state"], "accepted")
        self.assertEqual(body["guest_status"], "Готовится")
        self.assertEqual(api.store.orders[order.id].submit_state, "accepted")
        self.assertEqual(api.store.orders[order.id].iiko_status, "CookingStarted")
        self.assertIn(_BY_ID, api.iiko.paths())
        self._assert_no_forbidden(api)

    async def test_missing_command_marks_failed_when_iiko_creation_errored(self) -> None:
        api = _Api(
            {
                _COMMAND: {
                    "_status": 410,
                    "errorDescription": "Command not found in commands storage",
                    "correlationId": CORR,
                }
            }
        )
        user = api.add_user("+79990001122")
        order = api.add_order(user, submit_state="pending", correlation_id=CORR)
        api.iiko.responses[_BY_ID] = _by_id(order.id, "WaitCooking", creation="Error")
        response = await api.get(order.id, user)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["id"], str(order.id))
        self.assertEqual(body["submit_state"], "failed")
        self.assertEqual(body["guest_status"], "Отменён")
        self.assertEqual(api.store.orders[order.id].submit_state, "failed")
        self.assertEqual(api.store.orders[order.id].guest_status, "Отменён")
        self.assertEqual(api.iiko.paths().count(_COMMAND), 1)
        self.assertEqual(api.iiko.paths().count(_BY_ID), 1)
        self._assert_no_forbidden(api)

    async def test_active_list_is_empty_when_nothing_is_open(self) -> None:
        api = _Api()
        user = api.add_user("+79990001122")
        api.add_order(user, submit_state="accepted", guest_status="Выполнен")
        response = await api.list_active(user)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"orders": []})
        self.assertEqual(api.iiko.calls, [])

    async def test_repeated_status_reuses_cached_organization(self) -> None:
        api = _Api({_COMMAND: _command("Success")})
        api.application.state.iiko_cache = create_iiko_cache()
        user = api.add_user("+79990001122")
        order = api.add_order(user)
        opened = await api.get(order.id, user)
        self.assertEqual(opened.status_code, 200, opened.text)
        self.assertEqual(opened.json()["submit_state"], "accepted")
        api.iiko.responses[_BY_ID] = _by_id(order.id, "CookingStarted")
        again = await api.get(order.id, user)

        self.assertEqual(again.status_code, 200, again.text)
        self.assertEqual(again.json()["guest_status"], "Готовится")
        self.assertEqual(api.iiko.bodies(_ORGANIZATIONS), [{"returnAdditionalInfo": True}])
        self.assertEqual(api.iiko.paths().count(_COMMAND), 1)
        self.assertEqual(api.iiko.paths().count(_BY_ID), 1)
        self.assertEqual(
            api.iiko.bodies(_COMMAND),
            [{"organizationId": ORG, "correlationId": CORR}],
        )
        self.assertEqual(
            api.iiko.bodies(_BY_ID),
            [{"organizationId": ORG, "orderIds": [str(order.id)]}],
        )
        self._assert_no_forbidden(api)


if __name__ == "__main__":
    unittest.main()
