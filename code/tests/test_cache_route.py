"""One guest route proves the iiko cache while it is still fresh.

The example is ``GET /market/menu``. The check does not walk the other
guest routes, so a live iiko run does not multiply calls and risk HTTP 429.

The mocked test always runs. The live test talks to real iiko and stays
skipped unless ``PIROGOVA_LIVE_CACHE=1``.
"""

from __future__ import annotations

import json
import os
import unittest

import httpx
from fastapi import FastAPI

from app.config import Settings, get_settings
from app.iiko.auth import IikoAuth
from app.iiko.cache import create_iiko_cache
from app.iiko.errors import IikoError
from app.main import get_market_menu, iiko_error_handler

ORG = "15576554-4ecb-4a45-928a-31af7dc91b74"
GROUP = "f86c3665-aa92-b42c-01a2-3b6028f2006a"
MARKET = "104222"
_ROUTE = "/market/menu"
_TIMEOUT_SECONDS = 30.0
_LIVE_FLAG = "PIROGOVA_LIVE_CACHE"


def _mock_settings() -> Settings:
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
    )


class _Auth:
    async def token(self) -> str:
        return "token-value"

    def invalidate(self) -> None:
        return None


class _MockIiko:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request.url.path)
        body = json.loads(request.content) if request.content else None
        if request.url.path == "/api/1/organizations":
            return httpx.Response(
                200,
                json={"organizations": [{"id": ORG, "name": "Мой ресторан"}]},
            )
        if request.url.path == "/api/2/menu":
            return httpx.Response(
                200,
                json={
                    "correlationId": "corr-menus",
                    "externalMenus": [{"id": MARKET, "name": "Маркет"}],
                    "priceCategories": [],
                },
            )
        if request.url.path == "/api/1/terminal_groups":
            return httpx.Response(
                200,
                json={
                    "correlationId": "corr-groups",
                    "terminalGroups": [
                        {
                            "organizationId": ORG,
                            "items": [{"id": GROUP, "name": "Гиро"}],
                        }
                    ],
                    "terminalGroupsInSleep": [],
                },
            )
        if request.url.path == "/api/menu/v3/by_id":
            menu_id = None if body is None else body.get("externalMenuId")
            if menu_id == MARKET:
                return httpx.Response(200, json={"id": MARKET, "name": "Маркет"})
            return httpx.Response(500, json={"errorDescription": "unexpected menu"})
        if request.url.path == "/api/1/stop_lists":
            return httpx.Response(
                200,
                json={"correlationId": "corr-stops", "terminalGroupStopLists": []},
            )
        return httpx.Response(
            500,
            json={"errorDescription": f"unexpected {request.url.path}"},
        )


def _guest_app(settings: Settings, auth: object, cache: object) -> FastAPI:
    application = FastAPI()
    application.add_api_route(_ROUTE, get_market_menu, methods=["GET"])
    application.add_exception_handler(IikoError, iiko_error_handler)
    application.state.settings = settings
    application.state.auth = auth
    application.state.http_client = None
    application.state.iiko_cache = cache
    return application


class MockedMarketMenuCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_second_market_menu_does_not_call_iiko_while_cache_is_fresh(self) -> None:
        iiko = _MockIiko()
        application = _guest_app(_mock_settings(), _Auth(), create_iiko_cache())
        transport = httpx.MockTransport(iiko)
        async with httpx.AsyncClient(transport=transport) as iiko_client:
            application.state.http_client = iiko_client
            asgi = httpx.ASGITransport(app=application)
            async with httpx.AsyncClient(transport=asgi, base_url="http://test") as api:
                first = await api.get(_ROUTE)
                self.assertEqual(first.status_code, 200, first.text)
                calls_after_first = list(iiko.calls)
                self.assertTrue(calls_after_first)
                self.assertIn("/api/menu/v3/by_id", calls_after_first)
                self.assertIn("/api/1/stop_lists", calls_after_first)

                second = await api.get(_ROUTE)
                self.assertEqual(second.status_code, 200, second.text)
                self.assertEqual(second.json(), first.json())
                self.assertEqual(iiko.calls, calls_after_first)


@unittest.skipUnless(
    os.environ.get(_LIVE_FLAG) == "1",
    f"{_LIVE_FLAG}=1 is not set",
)
class LiveMarketMenuCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_second_market_menu_does_not_call_live_iiko_while_cache_is_fresh(
        self,
    ) -> None:
        settings = get_settings()
        paths: list[str] = []

        async def count_request(request: httpx.Request) -> None:
            paths.append(request.url.path)

        cache = create_iiko_cache()
        application = _guest_app(settings, None, cache)
        async with httpx.AsyncClient(
            base_url=settings.IIKO_BASE_URL,
            timeout=_TIMEOUT_SECONDS,
            event_hooks={"request": [count_request]},
        ) as iiko_client:
            application.state.http_client = iiko_client
            application.state.auth = IikoAuth(iiko_client, settings)
            asgi = httpx.ASGITransport(app=application)
            async with httpx.AsyncClient(transport=asgi, base_url="http://test") as api:
                first = await api.get(_ROUTE)
                self.assertEqual(first.status_code, 200, first.text)
                calls_after_first = list(paths)
                self.assertTrue(
                    calls_after_first,
                    "first GET /market/menu made no iiko HTTP call",
                )

                second = await api.get(_ROUTE)
                self.assertEqual(second.status_code, 200, second.text)
                self.assertEqual(second.json(), first.json())
                self.assertEqual(
                    paths,
                    calls_after_first,
                    "second GET /market/menu called iiko while the cache was fresh: "
                    f"{paths[len(calls_after_first):]}",
                )


if __name__ == "__main__":
    unittest.main()
