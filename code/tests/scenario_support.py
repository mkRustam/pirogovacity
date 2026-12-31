"""In-memory guest stand for the manual scenarios in ``server/tests``.

iiko and YooKassa HTTP are replaced with ``httpx.MockTransport``. The
database is a process memory store. No live Postgres and no live iiko.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

import httpx
from fastapi import FastAPI
from sqlalchemy.dialects import postgresql

from app.auth import router as auth_router
from app.config import Settings
from app.deps import get_session
from app.iiko.cache import create_iiko_cache
from app.iiko.errors import IikoError
from app.main import (
    check_stop_list,
    get_market_menu,
    get_service_menu,
    get_services,
    get_stop_list,
    get_stop_match,
    iiko_error_handler,
)
from app.me.addresses import router as addresses_router
from app.me.profile import router as profile_router
from app.models import Address, AuthCall, Order, OrderItem, User
from app.orders.active import router as active_order_router
from app.orders.create import router as create_order_router
from app.orders.history import router as history_router
from app.orders.timeout import expire_due_online_orders
from app.place import router as place_router
from app.yookassa_webhook import router as yookassa_webhook_router

ORG = "15576554-4ecb-4a45-928a-31af7dc91b74"
GROUP = "f86c3665-aa92-b42c-01a2-3b6028f2006a"
CAFE = "104138"
GYRO = "103037"
CAKE = "cb7c6eba-092d-414b-b5c7-305715d61b8a"
LEMONADE = "833e14a1-882a-4ecb-9b09-798b60d21754"
CASH_TYPE = "09322f46-578a-d210-add7-eec222a08871"
CORR = "99999999-9999-4999-8999-999999999999"
_SECRET = "test-jwt-secret-with-32-bytes-ok"
_CONFIRMATION_URL = "https://yoomoney.example/pay"
_RETURN_URL = "https://pirogova.example/return"
_CREATE = "/api/1/deliveries/create"
_COMMAND = "/api/1/commands/status"
_BY_ID = "/api/1/deliveries/by_id"
_HISTORY = "/api/1/deliveries/history/by_delivery_date_and_phone"
_IN_ZONE = {
    (42.9722222, 47.5063219),
    (42.9720885, 47.5065288),
}


def _settings(*, online: bool) -> Settings:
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
        "YOOKASSA_SHOP_ID": "",
        "YOOKASSA_SECRET_KEY": "",
        "YOOKASSA_RETURN_URL": "",
        "IIKO_ONLINE_PAYMENT_TYPE_ID": "",
    }
    if online:
        values.update(
            {
                "YOOKASSA_SHOP_ID": "shop-id",
                "YOOKASSA_SECRET_KEY": "secret-key-value",
                "YOOKASSA_RETURN_URL": _RETURN_URL,
                "IIKO_ONLINE_PAYMENT_TYPE_ID": CASH_TYPE,
            }
        )
    return Settings.model_construct(**values)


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


def _copy_state(obj: object) -> dict[str, object]:
    return {key: getattr(obj, key) for key in vars(obj) if not key.startswith("_")}


class MemoryStore:
    def __init__(self) -> None:
        self.users: dict[UUID, User] = {}
        self.calls: list[AuthCall] = []
        self.addresses: dict[UUID, Address] = {}
        self.orders: dict[UUID, Order] = {}
        self.items: dict[UUID, list[OrderItem]] = {}


class MemorySession:
    def __init__(self, store: MemoryStore) -> None:
        self.store = store
        self._added: list[object] = []
        self._originals: dict[int, tuple[object, dict[str, object]]] = {}
        self.committed = False

    def _remember(self, obj: object) -> None:
        self._originals.setdefault(id(obj), (obj, _copy_state(obj)))

    def _index(self, obj: object) -> None:
        if isinstance(obj, User):
            self.store.users[obj.id] = obj
        elif isinstance(obj, AuthCall):
            if obj not in self.store.calls:
                self.store.calls.append(obj)
        elif isinstance(obj, Address):
            self.store.addresses[obj.id] = obj
        elif isinstance(obj, Order):
            self.store.orders[obj.id] = obj
        elif isinstance(obj, OrderItem):
            rows = self.store.items.setdefault(obj.order_id, [])
            if obj not in rows:
                rows.append(obj)
        else:
            raise AssertionError(type(obj))

    def _unindex(self, obj: object) -> None:
        if isinstance(obj, User):
            self.store.users.pop(obj.id, None)
        elif isinstance(obj, AuthCall):
            if obj in self.store.calls:
                self.store.calls.remove(obj)
        elif isinstance(obj, Address):
            self.store.addresses.pop(obj.id, None)
        elif isinstance(obj, Order):
            self.store.orders.pop(obj.id, None)
        elif isinstance(obj, OrderItem):
            rows = self.store.items.get(obj.order_id, [])
            if obj in rows:
                rows.remove(obj)

    async def get(self, entity: type[object], ident: UUID, **_kwargs: object) -> object | None:
        row: object | None
        if entity is User:
            row = self.store.users.get(ident)
        elif entity is Address:
            row = self.store.addresses.get(ident)
        elif entity is Order:
            row = self.store.orders.get(ident)
        else:
            raise AssertionError(entity)
        if row is not None:
            self._remember(row)
        return row

    def add(self, obj: object) -> None:
        self._added.append(obj)
        self._index(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self._added.clear()
        self._originals.clear()
        self.committed = True

    async def refresh(self, obj: object) -> None:
        return None

    def drop_pending(self) -> None:
        if self.committed:
            return
        for obj in self._added:
            self._unindex(obj)
        for obj, state in self._originals.values():
            for name, value in state.items():
                setattr(obj, name, value)
        self._added.clear()
        self._originals.clear()

    async def scalar(self, statement: object) -> object | None:
        rows = await self._select(statement)
        return rows[0] if rows else None

    async def scalars(self, statement: object) -> _Rows:
        return _Rows(await self._select(statement))

    async def _select(self, statement: object) -> list[object]:
        entity = statement.column_descriptions[0]["entity"]  # type: ignore[attr-defined]
        compiled = statement.compile(dialect=postgresql.dialect())  # type: ignore[attr-defined]
        params = compiled.params
        sql = str(compiled)
        if entity is AuthCall:
            phones = [value for key, value in params.items() if "phone" in key]
            rows = [row for row in self.store.calls if not phones or row.phone == phones[0]]
            rows.sort(key=lambda row: (row.created_at, row.id), reverse=True)
            for row in rows:
                self._remember(row)
            return rows
        if entity is User:
            phones = [value for key, value in params.items() if "phone" in key]
            rows = [
                row
                for row in self.store.users.values()
                if not phones or row.phone == phones[0]
            ]
            for row in rows:
                self._remember(row)
            return rows
        if entity is Address:
            user_ids = [value for key, value in params.items() if "user_id" in key]
            rows = [
                row
                for row in self.store.addresses.values()
                if not user_ids or row.user_id == user_ids[0]
            ]
            rows.sort(key=lambda row: (row.created_at, row.id))
            for row in rows:
                self._remember(row)
            return rows
        if entity is Order:
            rows = list(self.store.orders.values())
            user_ids = [value for key, value in params.items() if "user_id" in key]
            if user_ids:
                rows = [row for row in rows if row.user_id == user_ids[0]]
            payments = [value for key, value in params.items() if "payment" in key]
            states = [value for key, value in params.items() if "submit_state" in key]
            statuses = [value for key, value in params.items() if "guest_status" in key]
            if states and payments and statuses:
                wanted_state = states[0].value if hasattr(states[0], "value") else states[0]
                wanted_payment = payments[0].value if hasattr(payments[0], "value") else payments[0]
                wanted_status = statuses[0]
                rows = [
                    row
                    for row in rows
                    if row.submit_state == wanted_state
                    or (
                        row.payment == wanted_payment
                        and row.guest_status == wanted_status
                        and (row.correlation_id is None or row.correlation_id == "")
                    )
                ]
            else:
                if payments:
                    wanted = payments[0].value if hasattr(payments[0], "value") else payments[0]
                    rows = [row for row in rows if row.payment == wanted]
                if states:
                    wanted_state = states[0].value if hasattr(states[0], "value") else states[0]
                    rows = [row for row in rows if row.submit_state == wanted_state]
                if statuses:
                    rows = [row for row in rows if row.guest_status == statuses[0]]
                if "correlation_id IS NULL" in sql:
                    rows = [row for row in rows if row.correlation_id is None]
            payment_ids = [value for key, value in params.items() if "yookassa_payment_id" in key]
            if payment_ids:
                rows = [row for row in rows if row.yookassa_payment_id == payment_ids[0]]
            for row in rows:
                self._remember(row)
            return rows
        if entity is OrderItem:
            order_ids = [value for key, value in params.items() if "order_id" in key]
            if len(order_ids) != 1 or not isinstance(order_ids[0], UUID):
                raise AssertionError(params)
            rows = list(self.store.items.get(order_ids[0], []))
            rows.sort(key=lambda row: row.id)
            return rows
        raise AssertionError(entity)


class _Iiko:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict | None]] = []
        self.kitchen_status = "Unconfirmed"
        self.command_state = "Success"
        self.history_orders: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.url.path, body))
        payload = self._payload(request.url.path, body if isinstance(body, dict) else None)
        if payload is None:
            return httpx.Response(500, json={"errorDescription": f"unexpected {request.url.path}"})
        return httpx.Response(200, json=payload)

    def paths(self) -> list[str]:
        return [path for path, _body in self.calls]

    def bodies(self, path: str) -> list[dict | None]:
        return [body for called, body in self.calls if called == path]

    def creates(self) -> list[dict | None]:
        return self.bodies(_CREATE)

    def _payload(self, path: str, body: dict | None) -> dict | None:
        if path == "/api/1/organizations":
            return {
                "correlationId": "corr-org",
                "organizations": [
                    {
                        "id": ORG,
                        "name": "Мой ресторан",
                        "restaurantAddress": "Республика Дагестан, Махачкала, ул. Кирова, д. 52",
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
                        "defaultFrom": 0,
                        "defaultTo": 1440,
                        "useSameRestrictionsOnAllWeek": True,
                        "defaultDeliveryServiceProductId": None,
                        "restrictions": [],
                    }
                ],
            }
        if path == "/api/1/delivery_restrictions/allowed":
            location = (body or {}).get("orderLocation") or {}
            pin = (location.get("latitude"), location.get("longitude"))
            in_zone = pin in _IN_ZONE
            if in_zone:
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
                            "deliveryDurationInMinutes": 60,
                            "zone": "Центр",
                            "deliveryServiceProductId": None,
                        }
                    ],
                    "rejectedItems": [],
                }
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
        if path == "/api/2/menu":
            return {
                "correlationId": "corr-menus",
                "externalMenus": [
                    {"id": GYRO, "name": "Гиро"},
                    {"id": CAFE, "name": "Кофейня"},
                ],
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
            menu_id = None if body is None else body.get("externalMenuId")
            if menu_id == CAFE:
                return _cafe_menu()
            if menu_id == GYRO:
                return _gyro_menu()
            return None
        if path == "/api/1/stop_lists":
            return {
                "correlationId": "corr-stops",
                "terminalGroupStopLists": [
                    {
                        "organizationId": ORG,
                        "items": [
                            {
                                "terminalGroupId": GROUP,
                                "items": [
                                    {
                                        "balance": 0.0,
                                        "productId": LEMONADE,
                                    }
                                ],
                            }
                        ],
                    }
                ],
            }
        if path == "/api/1/payment_types":
            return {
                "correlationId": "corr-pay",
                "paymentTypes": [
                    {
                        "id": CASH_TYPE,
                        "code": "CASH",
                        "name": "Наличные",
                        "paymentTypeKind": "Cash",
                        "isDeleted": False,
                    }
                ],
            }
        if path == _CREATE:
            return {"correlationId": CORR, "orderInfo": {"id": "ignored"}}
        if path == _COMMAND:
            return {"state": self.command_state}
        if path == _BY_ID:
            order_ids = (body or {}).get("orderIds") or []
            order_id = order_ids[0] if order_ids else ""
            return {
                "correlationId": "corr-by-id",
                "orders": [
                    {
                        "id": order_id,
                        "organizationId": ORG,
                        "timestamp": 10,
                        "creationStatus": "Success",
                        "order": {"status": self.kitchen_status},
                    }
                ],
            }
        if path == _HISTORY:
            return {
                "correlationId": CORR,
                "maxRevision": 10,
                "ordersByOrganizations": [{"organizationId": ORG, "orders": self.history_orders}],
            }
        return None


class _YooKassa:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict | None]] = []
        self.payments: dict[str, dict[str, Any]] = {}
        self.create_mode = "ok"
        self.status = "pending"
        self._n = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, request.url.path, body if isinstance(body, dict) else None))
        if request.method == "POST" and request.url.path == "/v3/payments":
            if self.create_mode == "http":
                return httpx.Response(500, json={"type": "error"})
            self._n += 1
            payment_id = f"pay-{self._n:04d}"
            confirmation = "" if self.create_mode == "invalid" else _CONFIRMATION_URL
            payload = {
                "id": payment_id,
                "status": "pending",
                "confirmation": {"type": "redirect", "confirmation_url": confirmation},
            }
            self.payments[payment_id] = {
                "id": payment_id,
                "status": self.status,
                "amount": (body or {}).get("amount"),
                "metadata": (body or {}).get("metadata") or {},
            }
            return httpx.Response(200, json=payload)
        if request.method == "GET" and request.url.path.startswith("/v3/payments/"):
            payment_id = request.url.path.rsplit("/", 1)[-1]
            stored = self.payments.get(payment_id)
            if stored is None:
                return httpx.Response(404, json={"type": "error"})
            stored = dict(stored)
            stored["status"] = self.status
            return httpx.Response(200, json=stored)
        if request.method == "POST" and request.url.path == "/v3/refunds":
            return httpx.Response(200, json={"id": "refund-1", "status": "succeeded"})
        return httpx.Response(500, json={"type": "error"})

    def creates(self) -> list[dict | None]:
        return [
            body
            for method, path, body in self.calls
            if method == "POST" and path == "/v3/payments"
        ]

    def gets(self) -> list[str]:
        return [
            path
            for method, path, _body in self.calls
            if method == "GET" and path.startswith("/v3/payments/")
        ]

    def refunds(self) -> list[dict | None]:
        return [
            body
            for method, path, body in self.calls
            if method == "POST" and path == "/v3/refunds"
        ]


def _cafe_menu() -> dict:
    return {
        "id": CAFE,
        "name": "Кофейня",
        "itemsGroups": [
            {
                "id": "group-cafe",
                "name": "Кофейня на Пирогова",
                "items": [
                    {
                        "name": "Банановый кекс",
                        "productId": CAKE,
                        "sizePrices": [{"price": 200, "isDefault": True}],
                    }
                ],
            }
        ],
    }


def _gyro_menu() -> dict:
    return {
        "id": GYRO,
        "name": "Гиро",
        "itemsGroups": [
            {
                "id": "group-drinks",
                "name": "Напитки",
                "items": [
                    {
                        "name": "Грушевый лимонад",
                        "productId": LEMONADE,
                        "sizePrices": [{"price": 17000, "isDefault": True}],
                    }
                ],
            }
        ],
    }


def cake_item(*, size_id: object = "omit") -> dict[str, object]:
    item: dict[str, object] = {
        "service_id": CAFE,
        "product_id": CAKE,
        "quantity": 1,
    }
    if size_id != "omit":
        item["size_id"] = size_id
    return item


def lemonade_item() -> dict[str, object]:
    return {"service_id": GYRO, "product_id": LEMONADE, "quantity": 1}


class ScenarioStand:
    def __init__(self, *, online: bool = False) -> None:
        self.store = MemoryStore()
        self.iiko = _Iiko()
        self.yoo = _YooKassa()
        self.settings = _settings(online=online)
        self.auth = _Auth()
        application = FastAPI()
        application.include_router(place_router)
        application.include_router(auth_router)
        application.include_router(profile_router)
        application.include_router(addresses_router)
        application.include_router(create_order_router)
        application.include_router(active_order_router)
        application.include_router(history_router)
        application.include_router(yookassa_webhook_router)
        application.add_api_route("/services", get_services, methods=["GET"])
        application.add_api_route("/services/{service_id}/menu", get_service_menu, methods=["GET"])
        application.add_api_route("/market/menu", get_market_menu, methods=["GET"])
        application.add_api_route("/stop-list", get_stop_list, methods=["GET"])
        application.add_api_route("/stop-list/{product_id}", get_stop_match, methods=["GET"])
        application.add_api_route("/stop-list/check", check_stop_list, methods=["POST"])
        application.add_exception_handler(IikoError, iiko_error_handler)
        application.state.settings = self.settings
        application.state.auth = self.auth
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
        self._iiko_client: httpx.AsyncClient | None = None
        self._yoo_client: httpx.AsyncClient | None = None
        self.api: httpx.AsyncClient | None = None

    async def __aenter__(self) -> "ScenarioStand":
        self._iiko_client = httpx.AsyncClient(transport=httpx.MockTransport(self.iiko))
        self._yoo_client = httpx.AsyncClient(transport=httpx.MockTransport(self.yoo))
        self.application.state.http_client = self._iiko_client
        self.application.state.yookassa_client = self._yoo_client
        self.api = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.application),
            base_url="http://test",
        )
        await self.api.__aenter__()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        if self.api is not None:
            await self.api.__aexit__(*_exc)
        if self._iiko_client is not None:
            await self._iiko_client.aclose()
        if self._yoo_client is not None:
            await self._yoo_client.aclose()

    def client(self) -> httpx.AsyncClient:
        assert self.api is not None
        return self.api

    async def login(self, phone: str) -> tuple[str, str]:
        called = await self.client().post("/auth/call", json={"phone": phone})
        if called.status_code != 200:
            raise AssertionError(called.text)
        saved = called.json()["phone"]
        confirmed = await self.client().post("/auth/code", json={"phone": saved, "code": "0000"})
        if confirmed.status_code != 200:
            raise AssertionError(confirmed.text)
        body = confirmed.json()
        if body.get("token_type") != "bearer":
            raise AssertionError(body)
        return saved, body["access_token"]

    def bearer(self, token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    def order_headers(self, token: str, key: UUID) -> dict[str, str]:
        headers = self.bearer(token)
        headers["Idempotency-Key"] = str(key)
        return headers

    async def expire_due(self, *, now: datetime | None = None) -> None:
        session = MemorySession(self.store)
        assert self._iiko_client is not None
        assert self._yoo_client is not None
        await expire_due_online_orders(
            session,  # type: ignore[arg-type]
            settings=self.settings,
            iiko_client=self._iiko_client,
            yookassa_client=self._yoo_client,
            auth=self.auth,  # type: ignore[arg-type]
            now=now or datetime.now(timezone.utc),
        )

    def find_menu_item(self, menu: dict, product_id: str) -> dict:
        for category in menu.get("categories") or []:
            for item in category.get("items") or []:
                if item.get("product_id") == product_id:
                    return item
        raise AssertionError(product_id)
