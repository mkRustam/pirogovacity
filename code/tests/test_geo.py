"""Guest DaData proxy. DaData HTTP is replaced with MockTransport."""

import json
import unittest
import uuid
from datetime import datetime, timezone

import httpx
from fastapi import FastAPI

from app.config import Settings
from app.deps import get_session
from app.geo import router
from app.geo.dadata import map_suggestion
from app.models import User
from app.tokens import issue_access_token

_SECRET = "test-jwt-secret-with-32-bytes-ok"
_API_KEY = "dadata-api-key-value"
_CREATED_AT = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)


def _settings(*, api_key: str = _API_KEY) -> Settings:
    return Settings.model_construct(
        IIKO_BASE_URL="https://api-ru.iiko.services",
        IIKO_APP_ID="app-id-value",
        IIKO_CLIENT_SECRET="client-secret-value",
        IIKO_API_KEY="api-key-value",
        JWT_SECRET=_SECRET,
        DATABASE_URL="postgresql+asyncpg://test:test@localhost:5432/test",
        SMSRU_API_ID="",
        DADATA_API_KEY=api_key,
        DADATA_SECRET_KEY="dadata-secret-value",
    )


def _guest() -> User:
    return User(
        id=uuid.uuid4(),
        phone="+79991234567",
        name="",
        email="",
        created_at=_CREATED_AT,
    )


class MemorySession:
    def __init__(self, user: User) -> None:
        self.user = user

    async def get(self, model: object, ident: object, *_args: object, **_kwargs: object) -> User | None:
        if model is not User or ident != self.user.id:
            return None
        return self.user

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None


def _suggestion(*, house: str = "52", block: str | None = None) -> dict[str, object]:
    data: dict[str, object] = {
        "street_with_type": "ул Кирова",
        "house": house,
        "geo_lat": "42.971644",
        "geo_lon": "47.5071895",
    }
    if block is not None:
        data["block"] = block
        data["block_type"] = "к"
    return {"value": "г Махачкала, ул Кирова, д 52", "data": data}


class MappingTests(unittest.TestCase):
    def test_house_and_coordinates_are_kept(self) -> None:
        mapped = map_suggestion(_suggestion(block="2"))
        self.assertEqual(
            mapped,
            {
                "value": "г Махачкала, ул Кирова, д 52",
                "street": "ул Кирова",
                "house": "52 к 2",
                "block": "2",
                "latitude": 42.971644,
                "longitude": 47.5071895,
            },
        )

    def test_missing_house_stays_empty(self) -> None:
        mapped = map_suggestion(
            {
                "value": "г Махачкала, ул Кирова",
                "data": {"street_with_type": "ул Кирова", "geo_lat": "42.97", "geo_lon": "47.50"},
            }
        )
        self.assertIsNotNone(mapped)
        assert mapped is not None
        self.assertEqual(mapped["house"], "")
        self.assertIsNone(mapped["block"])


class GeoRouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.user = _guest()
        self.requests: list[httpx.Request] = []
        self.payload: object = {"suggestions": [_suggestion()]}

        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return httpx.Response(200, json=self.payload)

        self.dadata = httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            base_url="https://suggestions.dadata.ru",
        )

    async def asyncTearDown(self) -> None:
        await self.dadata.aclose()

    def _app(self, *, api_key: str = _API_KEY) -> FastAPI:
        application = FastAPI()
        application.state.settings = _settings(api_key=api_key)
        application.state.dadata_client = self.dadata
        application.include_router(router)
        user = self.user

        async def override_session():
            yield MemorySession(user)

        application.dependency_overrides[get_session] = override_session
        return application

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {issue_access_token(self.user.id, _SECRET)}"}

    async def _client(self, application: FastAPI) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=application),
            base_url="http://test",
        )

    async def test_reverse_without_token_is_allowed(self) -> None:
        async with await self._client(self._app()) as client:
            response = await client.post(
                "/geo/reverse",
                json={"latitude": 42.97, "longitude": 47.50},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.requests), 1)

    async def test_reverse_sends_radius_50_and_count_1(self) -> None:
        async with await self._client(self._app()) as client:
            response = await client.post(
                "/geo/reverse",
                headers=self._headers(),
                json={"latitude": 42.971644, "longitude": 47.5071895},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.requests), 1)
        sent = self.requests[0]
        self.assertEqual(sent.url.path, "/suggestions/api/4_1/rs/geolocate/address")
        self.assertEqual(sent.headers["Authorization"], f"Token {_API_KEY}")
        body = json.loads(sent.content)
        self.assertEqual(body["radius_meters"], 50)
        self.assertEqual(body["count"], 1)
        self.assertEqual(body["lat"], 42.971644)
        self.assertEqual(body["lon"], 47.5071895)
        payload = response.json()
        self.assertEqual(payload["items"][0]["house"], "52")
        self.assertEqual(payload["items"][0]["latitude"], 42.971644)
        self.assertNotIn(_API_KEY, response.text)
        self.assertNotIn("dadata-secret-value", response.text)

    async def test_empty_dadata_list_stays_empty(self) -> None:
        self.payload = {"suggestions": []}
        async with await self._client(self._app()) as client:
            response = await client.post(
                "/geo/reverse",
                headers=self._headers(),
                json={"latitude": 42.97, "longitude": 47.50},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"items": []})

    async def test_missing_key_does_not_call_dadata(self) -> None:
        async with await self._client(self._app(api_key="")) as client:
            response = await client.post(
                "/geo/reverse",
                headers=self._headers(),
                json={"latitude": 42.97, "longitude": 47.50},
            )
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["detail"], "dadata api key is not configured")
        self.assertEqual(self.requests, [])

    async def test_suggest_limits_to_makhachkala(self) -> None:
        async with await self._client(self._app()) as client:
            response = await client.post(
                "/geo/suggest",
                headers=self._headers(),
                json={"query": "Кирова 52"},
            )
        self.assertEqual(response.status_code, 200)
        body = json.loads(self.requests[0].content)
        self.assertEqual(self.requests[0].url.path, "/suggestions/api/4_1/rs/suggest/address")
        self.assertEqual(body["query"], "Кирова 52")
        self.assertEqual(body["locations"], [{"region": "Дагестан", "city": "Махачкала"}])
        self.assertEqual(response.json()["items"][0]["street"], "ул Кирова")
        self.assertNotIn(_API_KEY, response.text)
