"""GET /me and PATCH /me.

The request session is in memory. A check against Postgres runs only when
``PIROGOVA_TEST_DATABASE_URL`` is set and is skipped otherwise.
"""

import ast
import os
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import TypedDict
from uuid import UUID

import httpx
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.config import Settings
from app.db import Base, make_session_factory
from app.deps import get_session
from app.me.profile import router
from app.models import User
from app.tokens import issue_access_token

_SERVER = Path(__file__).resolve().parents[1]
_SECRET = "test-jwt-secret-with-32-bytes-ok"
_PHONE = "+79991234567"
_OTHER_PHONE = "+79997654321"
_CREATED_AT = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)


class _UserState(TypedDict):
    id: UUID
    phone: str
    name: str
    email: str
    created_at: datetime


def _settings() -> Settings:
    return Settings.model_construct(
        IIKO_BASE_URL="https://api-ru.iiko.services",
        IIKO_APP_ID="app-id-value",
        IIKO_CLIENT_SECRET="client-secret-value",
        IIKO_API_KEY="api-key-value",
        JWT_SECRET=_SECRET,
        DATABASE_URL="postgresql+asyncpg://test:test@localhost:5432/test",
        SMSRU_API_ID="",
    )


def _state(user: User) -> _UserState:
    return {
        "id": user.id,
        "phone": user.phone,
        "name": user.name,
        "email": user.email,
        "created_at": user.created_at,
    }


def _guest(
    *,
    phone: str = _PHONE,
    name: str = "",
    email: str = "",
    user_id: UUID | None = None,
) -> User:
    return User(
        id=user_id or uuid.uuid4(),
        phone=phone,
        name=name,
        email=email,
        created_at=_CREATED_AT,
    )


def _bearer(user_id: UUID) -> dict[str, str]:
    return {"Authorization": f"Bearer {issue_access_token(user_id, _SECRET)}"}


class MemoryStore:
    """Committed guest rows. A session sees them only after ``commit``."""

    def __init__(self, users: list[User]) -> None:
        self.committed = {user.id: _state(user) for user in users}
        self.commits = 0
        self.opened = 0


class MemorySession:
    """One request. Uncommitted edits stay on this object and are dropped."""

    def __init__(self, store: MemoryStore) -> None:
        self.store = store
        self.loaded: dict[UUID, User] = {}
        self.committed = False

    async def get(self, model: object, ident: object, *_args: object, **_kwargs: object) -> User | None:
        if model is not User or not isinstance(ident, UUID):
            return None
        state = self.store.committed.get(ident)
        if state is None:
            return None
        if ident not in self.loaded:
            self.loaded[ident] = User(**state)
        return self.loaded[ident]

    async def commit(self) -> None:
        for user_id, user in self.loaded.items():
            self.store.committed[user_id] = _state(user)
        self.store.commits += 1
        self.committed = True

    async def rollback(self) -> None:
        self.loaded.clear()


class ProfileHttpTests(unittest.IsolatedAsyncioTestCase):
    async def test_get_returns_phone_name_and_email(self) -> None:
        guest = _guest(name="Аня", email="anya@example.com")
        async with _client([guest]) as (client, store):
            response = await client.get("/me", headers=_bearer(guest.id))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {"phone": _PHONE, "name": "Аня", "email": "anya@example.com"},
        )
        self.assertEqual(store.commits, 0)
        self.assertEqual(store.opened, 1)

    async def test_get_returns_empty_name_and_email(self) -> None:
        guest = _guest()
        async with _client([guest]) as (client, store):
            response = await client.get("/me", headers=_bearer(guest.id))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"phone": _PHONE, "name": "", "email": ""})
        self.assertEqual(set(response.json()), {"phone", "name", "email"})
        self.assertEqual(store.commits, 0)

    async def test_get_reads_only_the_token_guest(self) -> None:
        anya = _guest(name="Аня", email="anya@example.com")
        boris = _guest(phone=_OTHER_PHONE, name="Борис", email="boris@example.com")
        async with _client([anya, boris]) as (client, _store):
            response = await client.get("/me", headers=_bearer(boris.id))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {"phone": _OTHER_PHONE, "name": "Борис", "email": "boris@example.com"},
        )

    async def test_missing_bad_and_unknown_bearer_are_401(self) -> None:
        guest = _guest(name="Аня", email="anya@example.com")
        unknown = _bearer(uuid.uuid4())
        async with _client([guest]) as (client, store):
            missing = await client.get("/me")
            broken = await client.get("/me", headers={"Authorization": "Bearer not-a-token"})
            basic = await client.get("/me", headers={"Authorization": "Basic abc"})
            absent = await client.get("/me", headers=unknown)
            patch = await client.patch(
                "/me",
                headers=unknown,
                json={"name": "Чужой", "email": "other@example.com"},
            )

        for response in (missing, broken, basic, absent, patch):
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.headers["www-authenticate"], "Bearer")
        self.assertEqual(store.commits, 0)
        self.assertEqual(store.committed[guest.id]["name"], "Аня")
        self.assertEqual(store.committed[guest.id]["email"], "anya@example.com")
        self.assertEqual(store.committed[guest.id]["phone"], _PHONE)

    async def test_patch_writes_name_and_email_and_keeps_phone(self) -> None:
        guest = _guest(name="Аня", email="anya@example.com")
        async with _client([guest]) as (client, store):
            updated = await client.patch(
                "/me",
                headers=_bearer(guest.id),
                json={"name": "Анна", "email": "anna@example.com"},
            )
            self.assertEqual(updated.status_code, 200)
            again = await client.get("/me", headers=_bearer(guest.id))

        self.assertEqual(
            updated.json(),
            {"phone": _PHONE, "name": "Анна", "email": "anna@example.com"},
        )
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.json(), updated.json())
        saved = store.committed[guest.id]
        self.assertEqual(saved["name"], "Анна")
        self.assertEqual(saved["email"], "anna@example.com")
        self.assertEqual(saved["phone"], _PHONE)
        self.assertEqual(saved["created_at"], _CREATED_AT)
        self.assertEqual(store.commits, 1)

    async def test_patch_can_clear_name_and_email(self) -> None:
        guest = _guest(name="Аня", email="anya@example.com")
        async with _client([guest]) as (client, store):
            response = await client.patch(
                "/me",
                headers=_bearer(guest.id),
                json={"name": "", "email": ""},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"phone": _PHONE, "name": "", "email": ""})
        self.assertEqual(store.committed[guest.id]["name"], "")
        self.assertEqual(store.committed[guest.id]["email"], "")
        self.assertEqual(store.commits, 1)

    async def test_patch_does_not_change_another_guest(self) -> None:
        anya = _guest(name="Аня", email="anya@example.com")
        boris = _guest(phone=_OTHER_PHONE, name="Борис", email="boris@example.com")
        async with _client([anya, boris]) as (client, store):
            response = await client.patch(
                "/me",
                headers=_bearer(anya.id),
                json={"name": "Анна", "email": "anna@example.com"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(store.committed[boris.id]["name"], "Борис")
        self.assertEqual(store.committed[boris.id]["email"], "boris@example.com")
        self.assertEqual(store.committed[boris.id]["phone"], _OTHER_PHONE)
        self.assertEqual(store.commits, 1)

    async def test_patch_rejects_phone_and_leaves_the_row(self) -> None:
        guest = _guest(name="Аня", email="anya@example.com")
        async with _client([guest]) as (client, store):
            response = await client.patch(
                "/me",
                headers=_bearer(guest.id),
                json={"name": "Анна", "email": "anna@example.com", "phone": "+70000000000"},
            )

        self.assertEqual(response.status_code, 422)
        self.assertEqual(store.commits, 0)
        saved = store.committed[guest.id]
        self.assertEqual(saved["name"], "Аня")
        self.assertEqual(saved["email"], "anya@example.com")
        self.assertEqual(saved["phone"], _PHONE)

    async def test_patch_rejects_a_partial_or_null_body(self) -> None:
        guest = _guest(name="Аня", email="anya@example.com")
        async with _client([guest]) as (client, store):
            missing = await client.patch("/me", headers=_bearer(guest.id), json={"name": "Анна"})
            empty = await client.patch("/me", headers=_bearer(guest.id), json={})
            null_name = await client.patch(
                "/me",
                headers=_bearer(guest.id),
                json={"name": None, "email": "anna@example.com"},
            )

        self.assertEqual(missing.status_code, 422)
        self.assertEqual(empty.status_code, 422)
        self.assertEqual(null_name.status_code, 422)
        self.assertEqual(store.commits, 0)
        self.assertEqual(store.committed[guest.id]["name"], "Аня")
        self.assertEqual(store.committed[guest.id]["email"], "anya@example.com")


class RouteTests(unittest.TestCase):
    def test_profile_routes(self) -> None:
        found = {
            (tuple(sorted(route.methods or [])), route.path)
            for route in router.routes
        }
        self.assertEqual(found, {(("GET",), "/me"), (("PATCH",), "/me")})
        self.assertEqual(router.prefix, "/me")

    def test_profile_module_does_not_call_iiko(self) -> None:
        source = (_SERVER / "app" / "me" / "profile.py").read_text()
        imported: list[str] = []
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                imported.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.append(node.module)
        for name in imported:
            self.assertNotIn("iiko", name)
            self.assertFalse(name == "httpx" or name.startswith("httpx."))
            self.assertNotEqual(name, "requests")
        self.assertNotIn("time.sleep", source)


class PostgresProfileTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        url = os.environ.get("PIROGOVA_TEST_DATABASE_URL")
        if not url:
            self.skipTest("PIROGOVA_TEST_DATABASE_URL is not set")
        self.engine = create_async_engine(url, poolclass=NullPool)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.drop_all)
            await connection.run_sync(Base.metadata.create_all)
        self.factory = make_session_factory(self.engine)

    async def asyncTearDown(self) -> None:
        engine = getattr(self, "engine", None)
        if engine is None:
            return
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.drop_all)
        await engine.dispose()

    async def test_patch_persists_name_and_email(self) -> None:
        guest_id = uuid.uuid4()
        async with self.factory() as session:
            session.add(User(id=guest_id, phone=_PHONE, name="", email=""))
            await session.commit()

        application = FastAPI()
        application.state.settings = _settings()
        application.state.session_factory = self.factory
        application.include_router(router)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=application),
            base_url="http://test",
        ) as client:
            before = await client.get("/me", headers=_bearer(guest_id))
            updated = await client.patch(
                "/me",
                headers=_bearer(guest_id),
                json={"name": "Аня", "email": "anya@example.com"},
            )

        self.assertEqual(before.status_code, 200)
        self.assertEqual(before.json(), {"phone": _PHONE, "name": "", "email": ""})
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(
            updated.json(),
            {"phone": _PHONE, "name": "Аня", "email": "anya@example.com"},
        )
        async with AsyncSession(self.engine) as session:
            saved = await session.get(User, guest_id)
        self.assertIsNotNone(saved)
        assert saved is not None
        self.assertEqual(saved.phone, _PHONE)
        self.assertEqual(saved.name, "Аня")
        self.assertEqual(saved.email, "anya@example.com")


class _Client:
    def __init__(self, users: list[User]) -> None:
        self.store = MemoryStore(users)
        self._api: httpx.AsyncClient | None = None

    async def __aenter__(self) -> tuple[httpx.AsyncClient, MemoryStore]:
        application = FastAPI()
        application.state.settings = _settings()
        application.include_router(router)
        store = self.store

        async def override_session():
            session = MemorySession(store)
            store.opened += 1
            try:
                yield session
            finally:
                if not session.committed:
                    await session.rollback()

        application.dependency_overrides[get_session] = override_session
        self._api = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=application),
            base_url="http://test",
        )
        await self._api.__aenter__()
        return self._api, store

    async def __aexit__(self, *_exc: object) -> None:
        if self._api is not None:
            await self._api.aclose()


def _client(users: list[User]) -> _Client:
    return _Client(users)


if __name__ == "__main__":
    unittest.main()
