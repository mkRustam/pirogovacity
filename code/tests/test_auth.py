"""Phone sign-in. The database is in memory; delivery HTTP is mocked."""

import hashlib
import hmac
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs

import httpx
import jwt
from fastapi import FastAPI
from sqlalchemy.dialects import postgresql

from app.auth import router as auth_router
from app.auth.confirmation.factory import build_confirmation_service
from app.auth.confirmation.providers.smsru import FLASH_CALL_URL, SmsRuFlashCallProvider
from app.auth.confirmation.selector import ConfiguredSelector
from app.auth.confirmation.service import ConfirmationService
from app.auth.confirmation.types import ConfirmationMethod, Offer
from app.auth.store import SessionAuthRepository
from app.config import Settings
from app.models import AuthCall, User
from app.tokens import user_id_from_access_token

_SECRET = "test-jwt-secret-with-32-bytes-ok"
_PHONE = "+79991234567"
_SMS_KEY = "test-smsru-api-id"
_CALL_OK = {"phone": _PHONE, "method": "flash_call", "code_length": 4}


def _settings(api_id: str) -> Settings:
    return Settings.model_construct(
        IIKO_BASE_URL="https://api-ru.iiko.services",
        IIKO_APP_ID="app-id-value",
        IIKO_CLIENT_SECRET="client-secret-value",
        IIKO_API_KEY="api-key-value",
        JWT_SECRET=_SECRET,
        DATABASE_URL="postgresql+asyncpg://test:test@localhost:5432/test",
        SMSRU_API_ID=api_id,
    )


def _digest(code: str) -> str:
    return hmac.new(_SECRET.encode("utf-8"), code.encode("utf-8"), hashlib.sha256).hexdigest()


class MemoryAuthRepository:
    """Request-scoped stand-in. Uncommitted edits disappear at the end of the request."""

    def __init__(self) -> None:
        self.calls: list[AuthCall] = []
        self.users: list[User] = []
        self.commits = 0
        self._saved_calls: list[dict[str, object]] = []
        self._saved_users: list[dict[str, object]] = []

    async def add_call(self, row: AuthCall) -> None:
        self.calls.append(row)

    async def latest_call(self, phone: str) -> AuthCall | None:
        rows = [row for row in self.calls if row.phone == phone]
        if not rows:
            return None
        return max(rows, key=lambda row: (row.created_at, row.id))

    async def find_user(self, phone: str) -> User | None:
        for user in self.users:
            if user.phone == phone:
                return user
        return None

    async def add_user(self, user: User) -> None:
        self.users.append(user)

    async def commit(self) -> None:
        self.commits += 1
        self._saved_calls = [_call_state(row) for row in self.calls]
        self._saved_users = [_user_state(row) for row in self.users]

    async def rollback(self) -> None:
        self.calls = [AuthCall(**state) for state in self._saved_calls]
        self.users = [User(**state) for state in self._saved_users]


def _call_state(row: AuthCall) -> dict[str, object]:
    return {
        "id": row.id,
        "phone": row.phone,
        "code_hash": row.code_hash,
        "method": row.method,
        "provider": row.provider,
        "expires_at": row.expires_at,
        "attempts": row.attempts,
        "consumed_at": row.consumed_at,
        "created_at": row.created_at,
    }


def _user_state(row: User) -> dict[str, object]:
    return {
        "id": row.id,
        "phone": row.phone,
        "name": row.name,
        "email": row.email,
        "created_at": row.created_at,
    }


class _RecordingSession:
    def __init__(self) -> None:
        self.added: list[object] = []
        self.statements: list[object] = []
        self.commits = 0
        self.flushes = 0
        self.next_scalar: object = None

    def add(self, obj: object) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        self.flushes += 1

    async def commit(self) -> None:
        self.commits += 1

    async def scalar(self, statement: object) -> object:
        self.statements.append(statement)
        return self.next_scalar


class _FakeFlashCallProvider:
    """Stand-in used to prove the route does not depend on one delivery service."""

    name = "fake"

    def __init__(self, code: str) -> None:
        self.code = code
        self.phones: list[str] = []

    async def start_flash_call(self, phone: str, *, client_host: str | None) -> str:
        del client_host
        self.phones.append(phone)
        return self.code


class AuthHttpTests(unittest.IsolatedAsyncioTestCase):
    async def test_empty_key_accepts_fixed_code_0000_and_stores_only_the_hash(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(500)

        async with _client("", handler) as (client, memory):
            requested = await client.post("/auth/call", json={"phone": "8 (999) 123-45-67"})
            self.assertEqual(requested.status_code, 200)
            self.assertEqual(requested.json(), _CALL_OK)
            self.assertNotIn("0000", requested.text)
            self.assertNotIn("smsru", requested.text)
            self.assertNotIn("stand", requested.text)
            self.assertNotIn("provider", requested.json())
            confirmed = await client.post("/auth/code", json={"phone": _PHONE, "code": "0000"})

        self.assertEqual(seen, [])
        self.assertEqual(confirmed.status_code, 200)
        self.assertEqual(len(memory.calls), 1)
        self.assertEqual(memory.calls[0].phone, _PHONE)
        self.assertEqual(memory.calls[0].code_hash, _digest("0000"))
        self.assertEqual(memory.calls[0].method, "flash_call")
        self.assertEqual(memory.calls[0].provider, "stand")
        self.assertNotEqual(memory.calls[0].code_hash, "0000")
        self.assertEqual(memory.calls[0].expires_at - memory.calls[0].created_at, timedelta(minutes=10))
        self.assertIsNotNone(memory.calls[0].consumed_at)

    async def test_wrong_code_is_401_and_does_not_create_a_user(self) -> None:
        async with _client("", _unused_delivery) as (client, memory):
            self.assertEqual((await client.post("/auth/call", json={"phone": _PHONE})).status_code, 200)
            rejected = await client.post("/auth/code", json={"phone": _PHONE, "code": "1111"})

        self.assertEqual(rejected.status_code, 401)
        self.assertEqual(memory.users, [])
        self.assertEqual(memory.calls[0].attempts, 1)
        self.assertIsNone(memory.calls[0].consumed_at)
        self.assertGreaterEqual(memory.commits, 2)

    async def test_third_wrong_code_invalidates_a_later_correct_code(self) -> None:
        async with _client("", _unused_delivery) as (client, memory):
            self.assertEqual((await client.post("/auth/call", json={"phone": _PHONE})).status_code, 200)
            for _ in range(3):
                rejected = await client.post("/auth/code", json={"phone": _PHONE, "code": "1111"})
                self.assertEqual(rejected.status_code, 401)
            correct = await client.post("/auth/code", json={"phone": _PHONE, "code": "0000"})

        self.assertEqual(correct.status_code, 401)
        self.assertEqual(memory.users, [])
        self.assertEqual(memory.calls[0].attempts, 3)
        self.assertIsNone(memory.calls[0].consumed_at)

    async def test_correct_code_still_works_after_two_failures(self) -> None:
        async with _client("", _unused_delivery) as (client, memory):
            await client.post("/auth/call", json={"phone": _PHONE})
            await client.post("/auth/code", json={"phone": _PHONE, "code": "1111"})
            await client.post("/auth/code", json={"phone": _PHONE, "code": "1111"})
            accepted = await client.post("/auth/code", json={"phone": _PHONE, "code": "0000"})

        self.assertEqual(accepted.status_code, 200)
        self.assertEqual(len(memory.users), 1)
        self.assertEqual(memory.calls[0].attempts, 2)

    async def test_expired_code_is_401_and_does_not_create_a_user(self) -> None:
        async with _client("", _unused_delivery) as (client, memory):
            self.assertEqual((await client.post("/auth/call", json={"phone": _PHONE})).status_code, 200)
            memory.calls[0].expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            rejected = await client.post("/auth/code", json={"phone": _PHONE, "code": "0000"})

        self.assertEqual(rejected.status_code, 401)
        self.assertEqual(memory.users, [])
        self.assertEqual(memory.calls[0].attempts, 0)
        self.assertIsNone(memory.calls[0].consumed_at)

    async def test_consumed_code_cannot_be_reused(self) -> None:
        async with _client("", _unused_delivery) as (client, memory):
            await client.post("/auth/call", json={"phone": _PHONE})
            first = await client.post("/auth/code", json={"phone": _PHONE, "code": "0000"})
            second = await client.post("/auth/code", json={"phone": _PHONE, "code": "0000"})

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 401)
        self.assertEqual(len(memory.users), 1)
        self.assertIsNotNone(memory.calls[0].consumed_at)

    async def test_success_creates_a_guest_and_returns_a_seven_day_jwt(self) -> None:
        async with _client("", _unused_delivery) as (client, memory):
            await client.post("/auth/call", json={"phone": _PHONE})
            accepted = await client.post("/auth/code", json={"phone": _PHONE, "code": "0000"})

        self.assertEqual(accepted.status_code, 200)
        body = accepted.json()
        self.assertEqual(body["token_type"], "bearer")
        self.assertEqual(len(memory.users), 1)
        user = memory.users[0]
        self.assertEqual(user.phone, _PHONE)
        self.assertEqual(user.name, "")
        self.assertEqual(user.email, "")
        self.assertEqual(user_id_from_access_token(body["access_token"], _SECRET), user.id)
        payload = jwt.decode(body["access_token"], _SECRET, algorithms=["HS256"])
        self.assertEqual(payload["sub"], str(user.id))
        remaining = datetime.fromtimestamp(payload["exp"], timezone.utc) - datetime.now(timezone.utc)
        self.assertAlmostEqual(remaining.total_seconds(), 7 * 24 * 3600, delta=60)

    async def test_success_finds_the_existing_guest(self) -> None:
        guest_id = uuid.uuid4()
        async with _client("", _unused_delivery) as (client, memory):
            memory.users.append(
                User(
                    id=guest_id,
                    phone=_PHONE,
                    name="Аня",
                    email="anya@example.com",
                    created_at=datetime.now(timezone.utc),
                )
            )
            await memory.commit()
            await client.post("/auth/call", json={"phone": _PHONE})
            accepted = await client.post("/auth/code", json={"phone": _PHONE, "code": "0000"})

        self.assertEqual(accepted.status_code, 200)
        self.assertEqual(len(memory.users), 1)
        self.assertEqual(memory.users[0].id, guest_id)
        self.assertEqual(memory.users[0].name, "Аня")
        payload = jwt.decode(accepted.json()["access_token"], _SECRET, algorithms=["HS256"])
        self.assertEqual(payload["sub"], str(guest_id))

    async def test_configured_key_posts_flash_call_and_uses_the_returned_code(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(
                200,
                json={
                    "status": "OK",
                    "code": "1435",
                    "call_id": "000000-10000000",
                    "cost": 0.6,
                    "balance": 4122.56,
                },
            )

        async with _client(_SMS_KEY, handler, client_host="8.8.8.8") as (client, memory):
            requested = await client.post("/auth/call", json={"phone": _PHONE})
            self.assertEqual(requested.status_code, 200)
            self.assertEqual(requested.json(), _CALL_OK)
            self.assertNotIn("1435", requested.text)
            self.assertNotIn(_SMS_KEY, requested.text)
            self.assertNotIn("smsru", requested.text)
            wrong = await client.post("/auth/code", json={"phone": _PHONE, "code": "0000"})
            accepted = await client.post("/auth/code", json={"phone": _PHONE, "code": "1435"})

        self.assertEqual(len(seen), 1)
        self.assertEqual(wrong.status_code, 401)
        self.assertEqual(accepted.status_code, 200)
        self.assertEqual(memory.calls[0].code_hash, _digest("1435"))
        self.assertEqual(memory.calls[0].method, "flash_call")
        self.assertEqual(memory.calls[0].provider, "smsru")
        self.assertEqual(len(memory.users), 1)

    async def test_delivery_failure_does_not_store_a_code(self) -> None:
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"status": "ERROR", "status_text": "denied"})

        async with _client(_SMS_KEY, handler) as (client, memory):
            response = await client.post("/auth/call", json={"phone": _PHONE})

        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["detail"], "confirmation failed")
        self.assertNotIn("denied", response.text)
        self.assertEqual(memory.calls, [])
        self.assertEqual(memory.users, [])

    async def test_malformed_phone_or_code_is_422(self) -> None:
        async with _client("", _unused_delivery) as (client, memory):
            phone = await client.post("/auth/call", json={"phone": "123"})
            await client.post("/auth/call", json={"phone": _PHONE})
            code = await client.post("/auth/code", json={"phone": _PHONE, "code": "12"})

        self.assertEqual(phone.status_code, 422)
        self.assertEqual(code.status_code, 422)
        self.assertEqual(memory.users, [])
        self.assertEqual(memory.calls[0].attempts, 0)

    async def test_route_accepts_a_provider_other_than_smsru(self) -> None:
        fake = _FakeFlashCallProvider("2468")
        service = ConfirmationService(
            settings=_settings(""),
            selector=ConfiguredSelector(
                Offer(method=ConfirmationMethod.FLASH_CALL, provider=fake.name)
            ),
            flash_call_providers={fake.name: fake},
        )
        async with _client("", _unused_delivery, confirmation=service) as (client, memory):
            requested = await client.post("/auth/call", json={"phone": _PHONE})
            accepted = await client.post("/auth/code", json={"phone": _PHONE, "code": "2468"})

        self.assertEqual(requested.status_code, 200)
        self.assertEqual(requested.json(), _CALL_OK)
        self.assertNotIn("fake", requested.text)
        self.assertEqual(fake.phones, [_PHONE])
        self.assertEqual(accepted.status_code, 200)
        self.assertEqual(memory.calls[0].provider, "fake")
        self.assertEqual(memory.calls[0].code_hash, _digest("2468"))


class SmsRuProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_flash_call_posts_documented_form_and_returns_the_code(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"status": "OK", "code": "1435"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            provider = SmsRuFlashCallProvider(client, api_id=_SMS_KEY)
            code = await provider.start_flash_call(_PHONE, client_host="8.8.8.8")

        self.assertEqual(code, "1435")
        self.assertEqual(len(seen), 1)
        sent = seen[0]
        self.assertEqual(sent.method, "POST")
        self.assertEqual(FLASH_CALL_URL, "https://sms.ru/code/call")
        self.assertEqual(str(sent.url), "https://sms.ru/code/call")
        self.assertEqual(sent.url.query, b"")
        form = parse_qs(sent.content.decode())
        self.assertEqual(form["phone"], ["79991234567"])
        self.assertEqual(form["api_id"], [_SMS_KEY])
        self.assertEqual(form["ip"], ["8.8.8.8"])

    async def test_local_peer_sends_documented_fallback_ip(self) -> None:
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json={"status": "OK", "code": "1435"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            provider = SmsRuFlashCallProvider(client, api_id=_SMS_KEY)
            await provider.start_flash_call(_PHONE, client_host="127.0.0.1")

        form = parse_qs(seen[0].content.decode())
        self.assertEqual(form["ip"], ["-1"])


class RepositoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_session_repository_reads_the_latest_call_and_commits(self) -> None:
        session = _RecordingSession()
        repo = SessionAuthRepository(session)  # type: ignore[arg-type]
        call = AuthCall(
            id=uuid.uuid4(),
            phone=_PHONE,
            code_hash=_digest("0000"),
            method="flash_call",
            provider="stand",
            expires_at=datetime.now(timezone.utc),
            attempts=0,
            created_at=datetime.now(timezone.utc),
        )
        user = User(id=uuid.uuid4(), phone=_PHONE, name="", email="")
        await repo.add_call(call)
        await repo.add_user(user)
        await repo.commit()
        session.next_scalar = call
        found_call = await repo.latest_call(_PHONE)
        found_user = await repo.find_user(_PHONE)

        self.assertIs(found_call, call)
        self.assertIs(found_user, call)
        self.assertEqual(session.added, [call, user])
        self.assertEqual(session.commits, 1)
        self.assertEqual(session.flushes, 1)
        compiled = [
            str(statement.compile(dialect=postgresql.dialect()))
            for statement in session.statements
        ]
        self.assertIn("auth_calls", compiled[0])
        self.assertIn("ORDER BY", compiled[0])
        self.assertIn("users", compiled[1])
        self.assertNotIn(" code ", f" {compiled[0]} ")


class RouteTableTests(unittest.TestCase):
    def test_auth_routes(self) -> None:
        found = {
            (tuple(sorted(route.methods or [])), route.path)
            for route in auth_router.routes
        }
        self.assertIn((("POST",), "/auth/call"), found)
        self.assertIn((("POST",), "/auth/code"), found)


class RouteSourceTests(unittest.TestCase):
    def test_routes_do_not_import_a_delivery_service(self) -> None:
        from pathlib import Path

        source = Path(__file__).resolve().parents[1] / "app" / "auth" / "routes.py"
        text = source.read_text()
        self.assertNotIn("smsru", text)
        self.assertNotIn("SMSRU_API_ID", text)
        self.assertNotIn("sms.ru", text)


def _unused_delivery(_request: httpx.Request) -> httpx.Response:
    raise AssertionError("a delivery service was called")


class _Client:
    def __init__(
        self,
        api_id: str,
        handler: object,
        client_host: str = "127.0.0.1",
        confirmation: ConfirmationService | None = None,
    ) -> None:
        self.api_id = api_id
        self.handler = handler
        self.client_host = client_host
        self.confirmation = confirmation
        self.memory = MemoryAuthRepository()
        self._delivery: httpx.AsyncClient | None = None
        self._api: httpx.AsyncClient | None = None

    async def __aenter__(self) -> tuple[httpx.AsyncClient, MemoryAuthRepository]:
        from app.auth.store import get_repository

        self._delivery = httpx.AsyncClient(transport=httpx.MockTransport(self.handler))
        application = FastAPI()
        settings = _settings(self.api_id)
        application.state.settings = settings
        application.state.confirmation_client = self._delivery
        application.state.confirmation = self.confirmation or build_confirmation_service(
            settings,
            self._delivery,
        )
        application.include_router(auth_router)
        memory = self.memory

        async def override_repository():
            try:
                yield memory
            finally:
                await memory.rollback()

        application.dependency_overrides[get_repository] = override_repository
        self._api = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=application, client=(self.client_host, 123)),
            base_url="http://test",
        )
        await self._api.__aenter__()
        return self._api, memory

    async def __aexit__(self, *_exc: object) -> None:
        if self._api is not None:
            await self._api.aclose()
        if self._delivery is not None:
            await self._delivery.aclose()


def _client(
    api_id: str,
    handler: object,
    client_host: str = "127.0.0.1",
    confirmation: ConfirmationService | None = None,
) -> _Client:
    return _Client(api_id, handler, client_host, confirmation)


if __name__ == "__main__":
    unittest.main()
