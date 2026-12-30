"""Guest services and per-service menu routes."""

import json
import unittest

import httpx
from fastapi import FastAPI

from app.config import Settings
from app.iiko.cache import IikoCache, create_iiko_cache
from app.iiko.errors import IikoError
from app.main import get_market_menu, get_service_menu, get_services, iiko_error_handler

ORG = "15576554-4ecb-4a45-928a-31af7dc91b74"
GROUP = "f86c3665-aa92-b42c-01a2-3b6028f2006a"
GYRO = "103037"
COFFEE = "104128"
MARKET = "104222"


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
        JWT_SECRET="test-jwt-secret-with-32-bytes-ok",
        SMSRU_API_ID="",
    )


class _Auth:
    async def token(self) -> str:
        return "token-value"

    def invalidate(self) -> None:
        return None


class _Iiko:
    def __init__(self, menus: list[dict[str, str]] | None = None) -> None:
        self.calls: list[tuple[str, dict | None]] = []
        self.menus = menus or [
            {"id": GYRO, "name": "Гиро"},
            {"id": COFFEE, "name": "Кофейня"},
            {"id": MARKET, "name": "Маркет"},
        ]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.url.path, body))
        if request.url.path == "/api/1/organizations":
            return httpx.Response(200, json={"organizations": [{"id": ORG, "name": "Мой ресторан"}]})
        if request.url.path == "/api/2/menu":
            return httpx.Response(
                200,
                json={
                    "correlationId": "corr-menus",
                    "externalMenus": self.menus,
                    "priceCategories": [],
                },
            )
        if request.url.path == "/api/1/terminal_groups":
            return httpx.Response(
                200,
                json={
                    "correlationId": "corr-groups",
                    "terminalGroups": [
                        {"organizationId": ORG, "items": [{"id": GROUP, "name": "Основная группа"}]}
                    ],
                    "terminalGroupsInSleep": [],
                },
            )
        if request.url.path == "/api/menu/v3/by_id":
            menu_id = None if body is None else body.get("externalMenuId")
            if menu_id == GYRO:
                return httpx.Response(
                    200,
                    json={
                        "id": GYRO,
                        "name": "Гиро",
                        "itemsGroups": [
                            {
                                "id": "group-gyro",
                                "name": "Гиро",
                                "items": [
                                    {
                                        "name": "Классический гиро",
                                        "productId": "dish-1",
                                        "sizePrices": [{"price": 350, "isDefault": True}],
                                    }
                                ],
                            }
                        ],
                    },
                )
            if menu_id == MARKET:
                return httpx.Response(200, json={"id": MARKET, "name": "Маркет"})
            return httpx.Response(500, json={"errorDescription": "unexpected menu"})
        if request.url.path == "/api/1/stop_lists":
            return httpx.Response(
                200,
                json={"correlationId": "corr-stops", "terminalGroupStopLists": []},
            )
        return httpx.Response(500, json={"errorDescription": f"unexpected {request.url.path}"})

    def paths(self) -> list[str]:
        return [path for path, _body in self.calls]


class _Api:
    def __init__(
        self,
        menus: list[dict[str, str]] | None = None,
        cache: IikoCache | None = None,
    ) -> None:
        self.iiko = _Iiko(menus)
        self.cache = create_iiko_cache() if cache is None else cache
        application = FastAPI()
        application.add_api_route("/services", get_services, methods=["GET"])
        application.add_api_route("/services/{service_id}/menu", get_service_menu, methods=["GET"])
        application.add_api_route("/market/menu", get_market_menu, methods=["GET"])
        application.add_exception_handler(IikoError, iiko_error_handler)
        application.state.settings = _settings()
        application.state.auth = _Auth()
        application.state.http_client = None
        application.state.iiko_cache = self.cache
        self.application = application

    async def get(self, path: str) -> httpx.Response:
        transport = httpx.MockTransport(self.iiko)
        async with httpx.AsyncClient(transport=transport) as iiko_client:
            self.application.state.http_client = iiko_client
            asgi = httpx.ASGITransport(app=self.application)
            async with httpx.AsyncClient(transport=asgi, base_url="http://test") as api:
                return await api.get(path)


class ServiceRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_services_returns_id_and_name_without_loading_menus(self) -> None:
        api = _Api()
        response = await api.get("/services")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(),
            {
                "items": [
                    {"id": GYRO, "name": "Гиро"},
                    {"id": COFFEE, "name": "Кофейня"},
                ]
            },
        )
        self.assertEqual(api.iiko.paths(), ["/api/2/menu"])

    async def test_service_menu_returns_guest_menu(self) -> None:
        api = _Api()
        response = await api.get(f"/services/{GYRO}/menu")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["id"], GYRO)
        self.assertEqual(body["name"], "Гиро")
        self.assertEqual(body["categories"][0]["name"], "Гиро")
        self.assertIsNone(body["categories"][0]["image_url"])
        self.assertEqual(body["categories"][0]["items"][0]["name"], "Классический гиро")
        self.assertIn("/api/menu/v3/by_id", api.iiko.paths())
        self.assertIn("/api/1/stop_lists", api.iiko.paths())

    async def test_unknown_service_is_404(self) -> None:
        api = _Api()
        response = await api.get("/services/missing/menu")
        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(response.json()["detail"], "service not found")
        self.assertNotIn("/api/menu/v3/by_id", api.iiko.paths())

    async def test_market_menu_without_groups_is_empty(self) -> None:
        api = _Api()
        response = await api.get(f"/services/{MARKET}/menu")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"id": MARKET, "name": "Маркет", "categories": []})

    async def test_market_route_returns_market_menu(self) -> None:
        api = _Api()
        response = await api.get("/market/menu")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"id": MARKET, "name": "Маркет", "categories": []})
        self.assertIn("/api/menu/v3/by_id", api.iiko.paths())
        self.assertIn("/api/1/stop_lists", api.iiko.paths())

    async def test_market_route_is_404_when_market_menu_is_missing(self) -> None:
        api = _Api(menus=[{"id": GYRO, "name": "Гиро"}, {"id": COFFEE, "name": "Кофейня"}])
        response = await api.get("/market/menu")
        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(response.json()["detail"], "market menu not found")
        self.assertNotIn("/api/menu/v3/by_id", api.iiko.paths())

    async def test_old_menu_route_is_absent(self) -> None:
        api = _Api()
        response = await api.get("/menu")
        self.assertEqual(response.status_code, 404)

    async def test_organizations_are_requested_with_additional_info(self) -> None:
        api = _Api()
        response = await api.get(f"/services/{GYRO}/menu")
        self.assertEqual(response.status_code, 200, response.text)
        org_bodies = [body for path, body in api.iiko.calls if path == "/api/1/organizations"]
        self.assertEqual(org_bodies, [{"returnAdditionalInfo": True}])

    async def test_second_services_call_with_cache_does_not_hit_iiko(self) -> None:
        api = _Api(cache=create_iiko_cache())
        first = await api.get("/services")
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(api.iiko.paths(), ["/api/2/menu"])
        second = await api.get("/services")
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json(), first.json())
        self.assertEqual(api.iiko.paths(), ["/api/2/menu"])

    async def test_second_menu_call_with_cache_does_not_hit_iiko(self) -> None:
        api = _Api(cache=create_iiko_cache())
        first = await api.get(f"/services/{GYRO}/menu")
        self.assertEqual(first.status_code, 200, first.text)
        paths_after_first = list(api.iiko.paths())
        self.assertIn("/api/menu/v3/by_id", paths_after_first)
        self.assertIn("/api/1/stop_lists", paths_after_first)
        second = await api.get(f"/services/{GYRO}/menu")
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json(), first.json())
        self.assertEqual(api.iiko.paths(), paths_after_first)

    async def test_second_market_call_with_cache_does_not_hit_iiko(self) -> None:
        api = _Api(cache=create_iiko_cache())
        first = await api.get("/market/menu")
        self.assertEqual(first.status_code, 200, first.text)
        paths_after_first = list(api.iiko.paths())
        second = await api.get("/market/menu")
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json(), first.json())
        self.assertEqual(api.iiko.paths(), paths_after_first)


if __name__ == "__main__":
    unittest.main()
