"""Address book. Delivery check is replaced at ``load_delivery``. No live iiko HTTP."""

import ast
import unittest
import uuid
from contextlib import AsyncExitStack
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi import FastAPI
from sqlalchemy.dialects import postgresql

from app.config import Settings
from app.deps import get_session
from app.iiko.cache import create_iiko_cache
from app.me.addresses import router
from app.models import Address, User
from app.place.schemas import DeliveryCheck, DeliveryQuote
from app.tokens import issue_access_token

_SECRET = "test-jwt-secret-with-32-bytes-ok"
_STREET = "ул. Гамидова"
_HOUSE = "7"
_LAT = 42.98
_LON = 47.50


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


def _payload(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "title": "Дом",
        "street": _STREET,
        "house": _HOUSE,
        "apartment": "12",
        "entrance": "2",
        "floor": "3",
        "intercom": "12K",
        "latitude": _LAT,
        "longitude": _LON,
    }
    body.update(overrides)
    return body


def _quote(
    *,
    in_zone: bool = True,
    reject_code: str | None = None,
    delivery_fee: float | None = None,
) -> DeliveryQuote:
    return DeliveryQuote(
        in_zone=in_zone,
        reject_code=reject_code,
        duration_minutes=40 if in_zone and reject_code is None else None,
        delivery_fee=delivery_fee,
    )


class _IikoAuth:
    def __init__(self) -> None:
        self.tokens = 0

    async def token(self) -> str:
        self.tokens += 1
        return "token-value"

    def invalidate(self) -> None:
        return None


class _Delivery:
    def __init__(self) -> None:
        self.calls: list[tuple[object, str, Settings, DeliveryCheck]] = []
        self.result: object = _quote()

    async def __call__(
        self,
        client: object,
        token: str,
        settings: Settings,
        check: DeliveryCheck,
        cache: object = None,
    ) -> object:
        self.calls.append((client, token, settings, check))
        return self.result


class _Rows:
    def __init__(self, rows: list[Address]) -> None:
        self._rows = rows

    def all(self) -> list[Address]:
        return list(self._rows)


def _snapshot(row: Address) -> dict[str, object]:
    return {
        "title": row.title,
        "street": row.street,
        "house": row.house,
        "apartment": row.apartment,
        "entrance": row.entrance,
        "floor": row.floor,
        "intercom": row.intercom,
        "comment": row.comment,
        "latitude": row.latitude,
        "longitude": row.longitude,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
        "user_id": row.user_id,
    }


class MemoryStore:
    def __init__(self) -> None:
        self.users: dict[uuid.UUID, User] = {}
        self.addresses: dict[uuid.UUID, Address] = {}
        self.commits = 0
        self.statements: list[object] = []


class MemorySession:
    """Request session. Uncommitted adds, deletes, and edits are dropped."""

    def __init__(self, store: MemoryStore) -> None:
        self.store = store
        self._added: list[Address] = []
        self._deleted: list[Address] = []
        self._originals: dict[uuid.UUID, dict[str, object]] = {}
        self.committed = False

    async def get(self, entity: type[object], ident: uuid.UUID, **_kwargs: object) -> object | None:
        if entity is User:
            return self.store.users.get(ident)
        if entity is Address:
            row = self.store.addresses.get(ident)
            if row is None:
                return None
            self._originals.setdefault(row.id, _snapshot(row))
            return row
        raise AssertionError(entity)

    def add(self, obj: Address) -> None:
        self._added.append(obj)

    async def delete(self, obj: Address) -> None:
        self._deleted.append(obj)

    async def commit(self) -> None:
        for row in self._deleted:
            self.store.addresses.pop(row.id, None)
        for row in self._added:
            self.store.addresses[row.id] = row
        self._added.clear()
        self._deleted.clear()
        self.committed = True
        self.store.commits += 1

    async def scalars(self, statement: object, **_kwargs: object) -> _Rows:
        self.store.statements.append(statement)
        descriptions = statement.column_descriptions  # type: ignore[attr-defined]
        if descriptions[0].get("entity") is not Address:
            raise AssertionError(descriptions)
        compiled = statement.compile(dialect=postgresql.dialect())  # type: ignore[attr-defined]
        values = [value for key, value in compiled.params.items() if "user_id" in key]
        if len(values) != 1 or not isinstance(values[0], uuid.UUID):
            raise AssertionError(compiled.params)
        user_id: uuid.UUID = values[0]
        hidden = {row.id for row in self._deleted}
        rows = [
            row
            for row in self.store.addresses.values()
            if row.user_id == user_id and row.id not in hidden
        ]
        rows.extend(row for row in self._added if row.user_id == user_id)
        rows.sort(key=lambda row: (row.created_at, row.id))
        return _Rows(rows)

    def drop_pending(self) -> None:
        if self.committed:
            return
        for row_id, state in self._originals.items():
            row = self.store.addresses.get(row_id)
            if row is None:
                continue
            for name, value in state.items():
                setattr(row, name, value)
        self._added.clear()
        self._deleted.clear()


class _Api:
    def __init__(self) -> None:
        self.delivery = _Delivery()
        self.store = MemoryStore()
        self.iiko_auth = _IikoAuth()
        self.settings = _settings()
        self.http_calls: list[str] = []
        self.client: httpx.AsyncClient
        self.http: httpx.AsyncClient
        self._stack: AsyncExitStack

    def _block_iiko(self, request: httpx.Request) -> httpx.Response:
        self.http_calls.append(request.url.path)
        return httpx.Response(500, json={"message": "iiko should not be called"})

    def add_user(self, phone: str) -> User:
        user = User(
            id=uuid.uuid4(),
            phone=phone,
            name="",
            email="",
            created_at=datetime.now(timezone.utc),
        )
        self.store.users[user.id] = user
        return user

    def headers(self, user: User) -> dict[str, str]:
        return {"Authorization": f"Bearer {issue_access_token(user.id, _SECRET)}"}

    async def __aenter__(self) -> "_Api":
        stack = AsyncExitStack()
        self._stack = stack
        await stack.__aenter__()
        try:
            stack.enter_context(patch("app.place.service.load_delivery", self.delivery))
            self.http = await stack.enter_async_context(
                httpx.AsyncClient(
                    transport=httpx.MockTransport(self._block_iiko),
                    base_url="https://api-ru.iiko.services",
                )
            )
            application = FastAPI()
            application.state.settings = self.settings
            application.state.http_client = self.http
            application.state.auth = self.iiko_auth
            application.state.iiko_cache = create_iiko_cache()
            application.include_router(router)
            store = self.store

            async def session_override():
                session = MemorySession(store)
                try:
                    yield session
                finally:
                    session.drop_pending()

            application.dependency_overrides[get_session] = session_override
            self.client = await stack.enter_async_context(
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=application),
                    base_url="http://test",
                )
            )
        except Exception:
            await stack.aclose()
            raise
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self._stack.aclose()


class AddressHttpTests(unittest.IsolatedAsyncioTestCase):
    def _assert_zone_args(self, api: _Api) -> DeliveryCheck:
        client, token, settings, check = api.delivery.calls[-1]
        self.assertIs(client, api.http)
        self.assertEqual(token, "token-value")
        self.assertIs(settings, api.settings)
        self.assertEqual(check.latitude, _LAT)
        self.assertEqual(check.longitude, _LON)
        self.assertIsNone(check.dishes_total)
        self.assertIsNone(check.time)
        return check

    async def test_list_returns_only_this_guest_and_does_not_call_iiko(self) -> None:
        async with _Api() as api:
            guest = api.add_user("+79991111111")
            other = api.add_user("+79992222222")
            older = _stored(
                api,
                guest,
                "Старый",
                "ул. Старая",
                datetime(2026, 12, 17, 8, 0, tzinfo=timezone.utc),
            )
            newer = _stored(
                api,
                guest,
                "Новый",
                "ул. Новая",
                datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc),
            )
            _stored(
                api,
                other,
                "Чужой",
                "ул. Чужая",
                datetime(2026, 12, 17, 7, 0, tzinfo=timezone.utc),
            )
            response = await api.client.get("/me/addresses", headers=api.headers(guest))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["limit"], 5)
        self.assertEqual(
            [(item["id"], item["street"]) for item in response.json()["items"]],
            [(str(older.id), "ул. Старая"), (str(newer.id), "ул. Новая")],
        )
        self.assertEqual(api.delivery.calls, [])
        self.assertEqual(api.iiko_auth.tokens, 0)
        self.assertEqual(api.http_calls, [])
        self.assertEqual(len(api.store.statements), 1)
        text = " ".join(
            str(api.store.statements[0].compile(dialect=postgresql.dialect())).split()  # type: ignore[attr-defined]
        )
        self.assertIn("WHERE addresses.user_id =", text)
        self.assertIn("ORDER BY addresses.created_at, addresses.id", text)

    async def test_create_in_zone_stores_the_address(self) -> None:
        async with _Api() as api:
            api.delivery.result = _quote(delivery_fee=None)
            guest = api.add_user("+79991111111")
            response = await api.client.post(
                "/me/addresses",
                json=_payload(street=f"  {_STREET}  ", house=f"  {_HOUSE}  "),
                headers=api.headers(guest),
            )
            listed = await api.client.get("/me/addresses", headers=api.headers(guest))

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["title"], "Дом")
        self.assertEqual(body["street"], _STREET)
        self.assertEqual(body["house"], _HOUSE)
        self.assertEqual(body["apartment"], "12")
        self.assertEqual(body["entrance"], "2")
        self.assertEqual(body["floor"], "3")
        self.assertEqual(body["intercom"], "12K")
        self.assertEqual(body["comment"], "")
        self.assertEqual(body["latitude"], _LAT)
        self.assertEqual(body["longitude"], _LON)
        self.assertNotIn("delivery_fee", body)
        self.assertEqual(api.store.commits, 1)
        self.assertEqual(len(api.store.addresses), 1)
        saved = next(iter(api.store.addresses.values()))
        self.assertEqual(saved.user_id, guest.id)
        self.assertEqual(saved.street, _STREET)
        self.assertEqual(listed.json()["limit"], 5)
        self.assertEqual(listed.json()["items"][0]["id"], body["id"])
        self.assertEqual(api.iiko_auth.tokens, 1)
        self.assertEqual(api.http_calls, [])
        self._assert_zone_args(api)

    async def test_out_of_zone_is_422_and_stores_nothing(self) -> None:
        async with _Api() as api:
            api.delivery.result = _quote(
                in_zone=False,
                reject_code="OutOfTerminalZone",
                delivery_fee=80,
            )
            guest = api.add_user("+79991111111")
            response = await api.client.post(
                "/me/addresses",
                json=_payload(),
                headers=api.headers(guest),
            )
            listed = await api.client.get("/me/addresses", headers=api.headers(guest))

        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["detail"], "address is outside the delivery zone")
        self.assertEqual(api.store.addresses, {})
        self.assertEqual(api.store.commits, 0)
        self.assertEqual(listed.json(), {"items": [], "limit": 5})
        self.assertEqual(api.iiko_auth.tokens, 1)
        self.assertEqual(api.http_calls, [])
        self._assert_zone_args(api)

    async def test_sum_or_time_rejection_still_saves_when_in_zone(self) -> None:
        codes = (
            "SumIsLessThenMinimum",
            "DeliveryTimeIsUnacceptable",
            "DayOfWeekIsUnacceptable",
            "Undefined",
        )
        async with _Api() as api:
            guest = api.add_user("+79991111111")
            for index, code in enumerate(codes):
                with self.subTest(code=code):
                    api.delivery.result = _quote(in_zone=True, reject_code=code, delivery_fee=None)
                    response = await api.client.post(
                        "/me/addresses",
                        json=_payload(title=code, house=str(index + 1)),
                        headers=api.headers(guest),
                    )
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.json()["house"], str(index + 1))
                    check = self._assert_zone_args(api)
                    self.assertIsNone(check.dishes_total)
                    self.assertIsNone(check.time)

            listed = await api.client.get("/me/addresses", headers=api.headers(guest))

        self.assertEqual(api.store.commits, len(codes))
        self.assertEqual(listed.json()["limit"], 5)
        self.assertEqual([item["title"] for item in listed.json()["items"]], list(codes))
        self.assertEqual(api.http_calls, [])
        self.assertEqual(api.iiko_auth.tokens, len(codes))

    async def test_blank_street_and_missing_pin_stop_before_the_zone_check(self) -> None:
        async with _Api() as api:
            guest = api.add_user("+79991111111")
            blank = await api.client.post(
                "/me/addresses",
                json=_payload(street=" "),
                headers=api.headers(guest),
            )
            missing = dict(_payload())
            del missing["latitude"]
            del missing["longitude"]
            extra = await api.client.post(
                "/me/addresses",
                json=missing,
                headers=api.headers(guest),
            )

        self.assertEqual(blank.status_code, 422)
        self.assertEqual(extra.status_code, 422)
        self.assertEqual(api.delivery.calls, [])
        self.assertEqual(api.iiko_auth.tokens, 0)
        self.assertEqual(api.store.addresses, {})
        self.assertEqual(api.http_calls, [])

    async def test_comment_is_stored_and_limited_to_200_characters(self) -> None:
        async with _Api() as api:
            guest = api.add_user("+79991111111")
            saved = await api.client.post(
                "/me/addresses",
                json=_payload(comment="  Позвонить за 5 минут  "),
                headers=api.headers(guest),
            )
            too_long = await api.client.post(
                "/me/addresses",
                json=_payload(comment="я" * 201, house="8"),
                headers=api.headers(guest),
            )
            allowed = await api.client.post(
                "/me/addresses",
                json=_payload(comment="я" * 200, house="9"),
                headers=api.headers(guest),
            )

        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["comment"], "Позвонить за 5 минут")
        self.assertEqual(too_long.status_code, 422)
        self.assertEqual(allowed.status_code, 200, allowed.text)
        self.assertEqual(len(allowed.json()["comment"]), 200)
        self.assertEqual(len(api.store.addresses), 2)
        self.assertEqual(api.iiko_auth.tokens, 2)

    async def test_too_long_iiko_fields_stop_before_the_zone_check(self) -> None:
        async with _Api() as api:
            guest = api.add_user("+79991111111")
            long_flat = await api.client.post(
                "/me/addresses",
                json=_payload(apartment="12345678901"),
                headers=api.headers(guest),
            )
            long_line = await api.client.post(
                "/me/addresses",
                json=_payload(street="у" * 248, house="7"),
                headers=api.headers(guest),
            )
            allowed = await api.client.post(
                "/me/addresses",
                json=_payload(apartment="1234567890", street="у" * 247, house="7"),
                headers=api.headers(guest),
            )

        self.assertEqual(long_flat.status_code, 422)
        self.assertEqual(long_line.status_code, 422)
        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(len(api.store.addresses), 1)
        self.assertEqual(api.iiko_auth.tokens, 1)

    async def test_foreign_id_is_404_for_patch_and_delete(self) -> None:
        async with _Api() as api:
            owner = api.add_user("+79991111111")
            stranger = api.add_user("+79992222222")
            row = _stored(api, owner, "Дом", _STREET, datetime.now(timezone.utc))
            missing = uuid.uuid4()
            patch_foreign = await api.client.patch(
                f"/me/addresses/{row.id}",
                json=_payload(street="ул. Новая"),
                headers=api.headers(stranger),
            )
            delete_foreign = await api.client.delete(
                f"/me/addresses/{row.id}",
                headers=api.headers(stranger),
            )
            patch_missing = await api.client.patch(
                f"/me/addresses/{missing}",
                json=_payload(),
                headers=api.headers(owner),
            )
            delete_missing = await api.client.delete(
                f"/me/addresses/{missing}",
                headers=api.headers(owner),
            )
            own = await api.client.get("/me/addresses", headers=api.headers(owner))

        for response in (patch_foreign, delete_foreign, patch_missing, delete_missing):
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.json()["detail"], "address not found")
        self.assertEqual(own.json()["items"][0]["street"], _STREET)
        self.assertEqual(api.delivery.calls, [])
        self.assertEqual(api.iiko_auth.tokens, 0)
        self.assertEqual(api.http_calls, [])
        self.assertIn(row.id, api.store.addresses)

    async def test_patch_in_zone_replaces_the_address_and_checks_again(self) -> None:
        async with _Api() as api:
            guest = api.add_user("+79991111111")
            created = await api.client.post(
                "/me/addresses",
                json=_payload(),
                headers=api.headers(guest),
            )
            patched = await api.client.patch(
                f"/me/addresses/{created.json()['id']}",
                json=_payload(title="Офис", street="ул. Новая", house="9", apartment=None),
                headers=api.headers(guest),
            )

        self.assertEqual(created.status_code, 200)
        self.assertEqual(patched.status_code, 200)
        body = patched.json()
        self.assertEqual(body["id"], created.json()["id"])
        self.assertEqual(body["title"], "Офис")
        self.assertEqual(body["street"], "ул. Новая")
        self.assertEqual(body["house"], "9")
        self.assertEqual(body["apartment"], "")
        self.assertEqual(body["created_at"], created.json()["created_at"])
        self.assertEqual(api.store.commits, 2)
        self.assertEqual(len(api.store.addresses), 1)
        self.assertEqual(api.iiko_auth.tokens, 2)
        self.assertEqual(api.http_calls, [])
        self._assert_zone_args(api)

    async def test_patch_outside_zone_keeps_the_saved_row(self) -> None:
        async with _Api() as api:
            guest = api.add_user("+79991111111")
            created = await api.client.post(
                "/me/addresses",
                json=_payload(),
                headers=api.headers(guest),
            )
            api.delivery.result = _quote(in_zone=False, reject_code="OutOfTerminalZone")
            rejected = await api.client.patch(
                f"/me/addresses/{created.json()['id']}",
                json=_payload(street="ул. Далекая", house="1"),
                headers=api.headers(guest),
            )
            listed = await api.client.get("/me/addresses", headers=api.headers(guest))

        self.assertEqual(rejected.status_code, 422)
        self.assertEqual(listed.json()["items"][0]["street"], _STREET)
        self.assertEqual(listed.json()["items"][0]["house"], _HOUSE)
        self.assertEqual(api.store.commits, 1)
        self._assert_zone_args(api)

    async def test_delete_removes_own_address_without_iiko(self) -> None:
        async with _Api() as api:
            guest = api.add_user("+79991111111")
            created = await api.client.post(
                "/me/addresses",
                json=_payload(),
                headers=api.headers(guest),
            )
            calls_before_delete = len(api.delivery.calls)
            tokens_before_delete = api.iiko_auth.tokens
            deleted = await api.client.delete(
                f"/me/addresses/{created.json()['id']}",
                headers=api.headers(guest),
            )
            listed = await api.client.get("/me/addresses", headers=api.headers(guest))

        self.assertEqual(created.status_code, 200)
        self.assertEqual(deleted.status_code, 204)
        self.assertEqual(deleted.content, b"")
        self.assertEqual(listed.json(), {"items": [], "limit": 5})
        self.assertEqual(api.store.addresses, {})
        self.assertEqual(len(api.delivery.calls), calls_before_delete)
        self.assertEqual(api.iiko_auth.tokens, tokens_before_delete)
        self.assertEqual(api.http_calls, [])

    async def test_sixth_address_is_422_and_does_not_call_iiko(self) -> None:
        async with _Api() as api:
            guest = api.add_user("+79991111111")
            for index in range(5):
                created = await api.client.post(
                    "/me/addresses",
                    json=_payload(title=f"Адрес {index + 1}", house=str(index + 1)),
                    headers=api.headers(guest),
                )
                self.assertEqual(created.status_code, 200, created.text)
            calls_before = len(api.delivery.calls)
            tokens_before = api.iiko_auth.tokens
            sixth = await api.client.post(
                "/me/addresses",
                json=_payload(title="Шестой", house="6"),
                headers=api.headers(guest),
            )
            listed = await api.client.get("/me/addresses", headers=api.headers(guest))

        self.assertEqual(sixth.status_code, 422)
        self.assertEqual(sixth.json()["detail"], "address limit is 5")
        self.assertEqual(len(api.store.addresses), 5)
        self.assertEqual(api.store.commits, 5)
        self.assertEqual(listed.json()["limit"], 5)
        self.assertEqual(len(listed.json()["items"]), 5)
        self.assertEqual(len(api.delivery.calls), calls_before)
        self.assertEqual(api.iiko_auth.tokens, tokens_before)
        self.assertEqual(api.http_calls, [])

    async def test_missing_or_unknown_token_is_401(self) -> None:
        async with _Api() as api:
            api.add_user("+79991111111")
            missing = await api.client.get("/me/addresses")
            broken = await api.client.get(
                "/me/addresses",
                headers={"Authorization": "Bearer not-a-token"},
            )
            unknown = issue_access_token(uuid.uuid4(), _SECRET)
            stranger = await api.client.get(
                "/me/addresses",
                headers={"Authorization": f"Bearer {unknown}"},
            )

        self.assertEqual(missing.status_code, 401)
        self.assertEqual(broken.status_code, 401)
        self.assertEqual(stranger.status_code, 401)
        self.assertEqual(api.delivery.calls, [])
        self.assertEqual(api.http_calls, [])


def _stored(api: _Api, user: User, title: str, street: str, created_at: datetime) -> Address:
    row = Address(
        id=uuid.uuid4(),
        user_id=user.id,
        title=title,
        street=street,
        house=_HOUSE,
        apartment="",
        entrance="",
        floor="",
        intercom="",
        comment="",
        latitude=_LAT,
        longitude=_LON,
        created_at=created_at,
        updated_at=created_at,
    )
    api.store.addresses[row.id] = row
    return row


class RouteTests(unittest.TestCase):
    def test_routes_are_mounted_on_the_address_router(self) -> None:
        found = {
            (tuple(sorted(route.methods or [])), route.path)
            for route in router.routes
        }
        self.assertEqual(
            found,
            {
                (("GET",), "/me/addresses"),
                (("POST",), "/me/addresses"),
                (("PATCH",), "/me/addresses/{address_id}"),
                (("DELETE",), "/me/addresses/{address_id}"),
            },
        )

    def test_place_and_main_are_imported_inside_the_zone_check_only(self) -> None:
        path = Path(__file__).resolve().parents[1] / "app" / "me" / "addresses.py"
        tree = ast.parse(path.read_text())
        modules: set[str] = set()
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and node.module:
                modules.add(node.module)
            elif isinstance(node, ast.Import):
                modules.update(alias.name for alias in node.names)
        self.assertNotIn("app.main", modules)
        self.assertFalse(any(name == "app.place" or name.startswith("app.place.") for name in modules))
        self.assertFalse(any(name == "app.iiko" or name.startswith("app.iiko.") for name in modules))


if __name__ == "__main__":
    unittest.main()
