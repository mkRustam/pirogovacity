"""Place routes with iiko replaced by an in-memory transport."""

import ast
import json
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI
from pydantic import ValidationError

from app.config import Settings
from app.iiko.cache import IikoCache, create_iiko_cache
from app.iiko.errors import IikoError
from app.main import iiko_error_handler
from app.place import router
from app.place.hours import choose_interval
from app.place.hours import is_open
from app.place.hours import slots
from app.place.schemas import DeliveryCheck
from app.place.service import load_delivery
from app.place.service import load_pickup_points
from app.place.service import load_place
from app.place.service import menu_price

ORG = "15576554-4ecb-4a45-928a-31af7dc91b74"
GROUP = "f86c3665-aa92-b42c-01a2-3b6028f2006a"
OTHER_GROUP = "cccccccc-cccc-cccc-cccc-cccccccccccc"
PRODUCT = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
OTHER_PRODUCT = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
MOSCOW = ZoneInfo("Europe/Moscow")
THURSDAY = datetime(2026, 12, 17, 15, 0, tzinfo=MOSCOW)
_PLACE = Path(__file__).resolve().parents[1] / "app" / "place"


def _settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "IIKO_BASE_URL": "https://api-ru.iiko.services",
        "IIKO_APP_ID": "app-id-value",
        "IIKO_CLIENT_SECRET": "client-secret-value",
        "IIKO_API_KEY": "api-key-value",
        "IIKO_ORGANIZATION_ID": None,
        "IIKO_PRICE_CATEGORY_ID": None,
        "IIKO_TERMINAL_GROUP_ID": None,
        "DATABASE_URL": "postgresql+asyncpg://test:test@localhost:5432/test",
        "JWT_SECRET": "test-secret",
        "SMSRU_API_ID": "",
    }
    values.update(overrides)
    return Settings.model_construct(**values)


class _Auth:
    def __init__(self, token: str = "token-value") -> None:
        self.token_value = token
        self.invalidated = 0

    async def token(self) -> str:
        return self.token_value

    def invalidate(self) -> None:
        self.invalidated += 1
        self.token_value = "token-new"


class _Iiko:
    def __init__(self, responses: dict[str, dict], unauthorized: str | None = None) -> None:
        self.responses = responses
        self.unauthorized = unauthorized
        self.calls: list[tuple[str, dict | None]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.url.path, body))
        if self.unauthorized is not None and request.headers.get("authorization") == f"Bearer {self.unauthorized}":
            return httpx.Response(
                401,
                json={"errorDescription": "unauthorized", "correlationId": "corr-401"},
            )
        payload = self.responses.get(request.url.path)
        if payload is None:
            return httpx.Response(500, json={"errorDescription": f"unexpected {request.url.path}"})
        return httpx.Response(200, json=payload)


def _organization(address_format: str = "Legacy") -> dict:
    return {
        "correlationId": "corr-org",
        "organizations": [
            {
                "responseType": "Extended",
                "id": ORG,
                "name": "Пирогова City",
                "restaurantAddress": "Махачкала, ул. Пример, 1",
                "addressFormatType": address_format,
                "latitude": 42.98,
                "longitude": 47.50,
            }
        ],
    }


def _restrictions(**overrides: object) -> dict:
    block: dict[str, object] = {
        "organizationId": ORG,
        "useSameWorkTimeInterval": True,
        "defaultFrom": 600,
        "defaultTo": 1380,
        "useSameRestrictionsOnAllWeek": True,
        "defaultDeliveryServiceProductId": PRODUCT,
        "restrictions": [],
    }
    block.update(overrides)
    return {"correlationId": "corr-restrictions", "deliveryRestrictions": [block]}


def _allowed_ok(product: str | None = PRODUCT, duration: int = 45) -> dict:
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
                "deliveryDurationInMinutes": duration,
                "zone": "Центр",
                "deliveryServiceProductId": product,
            }
        ],
        "rejectedItems": [],
    }


def _rejected(code: str) -> dict:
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
                "rejectCode": code,
                "rejectHint": "no",
            }
        ],
    }


def _menu(price: object = 150, product_id: str = PRODUCT) -> dict[str, dict]:
    return {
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
        "/api/menu/v3/by_id": {
            "id": "menu-1",
            "name": "Меню",
            "itemsGroups": [
                {
                    "id": "group-1",
                    "name": "Сервис",
                    "isHidden": True,
                    "items": [
                        {
                            "name": "Доставка",
                            "productId": product_id,
                            "isHidden": True,
                            "sizePrices": [{"price": price, "isDefault": True}],
                        }
                    ],
                }
            ],
        },
        "/api/1/stop_lists": {"correlationId": "corr-stops", "terminalGroupStopLists": []},
    }


def _bodies(iiko: _Iiko, path: str) -> list[dict | None]:
    return [body for called, body in iiko.calls if called == path]


class _Api:
    def __init__(self, iiko: _Iiko, auth: _Auth | None = None, **settings: object) -> None:
        self.iiko = iiko
        self.auth = auth or _Auth()
        self.settings = _settings(**settings)
        application = FastAPI()
        application.include_router(router)
        application.add_exception_handler(IikoError, iiko_error_handler)
        application.state.settings = self.settings
        application.state.http_client = None
        application.state.auth = self.auth
        application.state.iiko_cache = create_iiko_cache()
        self.application = application

    async def request(self, method: str, path: str, json_body: dict | None = None) -> httpx.Response:
        transport = httpx.MockTransport(self.iiko)
        async with httpx.AsyncClient(transport=transport) as iiko_client:
            self.application.state.http_client = iiko_client
            asgi = httpx.ASGITransport(app=self.application)
            async with httpx.AsyncClient(transport=asgi, base_url="http://test") as api:
                return await api.request(method, path, json=json_body)


class HoursTests(unittest.TestCase):
    def test_shared_interval_is_open_until_the_end_minute(self) -> None:
        block = {
            "useSameWorkTimeInterval": True,
            "defaultFrom": 600,
            "defaultTo": 1380,
        }
        self.assertEqual(choose_interval(block, THURSDAY), (600, 1380))
        self.assertTrue(is_open((600, 1380), THURSDAY.replace(hour=10, minute=0)))
        self.assertTrue(is_open((600, 1380), THURSDAY.replace(hour=22, minute=59)))
        self.assertFalse(is_open((600, 1380), THURSDAY.replace(hour=9, minute=59)))
        self.assertFalse(is_open((600, 1380), THURSDAY.replace(hour=23, minute=0)))

    def test_slots_step_thirty_minutes_and_stop_before_the_end(self) -> None:
        opening = slots((600, 1380), THURSDAY)

        self.assertEqual(len(opening), 26)
        self.assertEqual(opening[0], "2026-12-17 10:00:00.000")
        self.assertEqual(opening[1], "2026-12-17 10:30:00.000")
        self.assertEqual(opening[-1], "2026-12-17 22:30:00.000")

    def test_thursday_bit_is_eight_and_monday_does_not_match(self) -> None:
        thursday = {
            "useSameWorkTimeInterval": False,
            "defaultFrom": None,
            "defaultTo": None,
            "useSameRestrictionsOnAllWeek": False,
            "restrictions": [{"from": 660, "to": 1200, "weekMap": 8}],
        }
        monday = {
            "useSameWorkTimeInterval": False,
            "defaultFrom": None,
            "defaultTo": None,
            "useSameRestrictionsOnAllWeek": False,
            "restrictions": [{"from": 660, "to": 1200, "weekMap": 1}],
        }

        self.assertEqual(choose_interval(thursday, THURSDAY), (660, 1200))
        self.assertIsNone(choose_interval(monday, THURSDAY))

    def test_moscow_date_selects_the_weekday(self) -> None:
        """21:30 UTC on Thursday is 00:30 Friday in Moscow."""
        moment = datetime(2026, 12, 17, 21, 30, tzinfo=ZoneInfo("UTC"))
        block = {
            "useSameWorkTimeInterval": False,
            "defaultFrom": None,
            "defaultTo": None,
            "useSameRestrictionsOnAllWeek": False,
            "restrictions": [{"from": 600, "to": 1380, "weekMap": 8}],
        }

        self.assertIsNone(choose_interval(block, moment))
        self.assertFalse(is_open((600, 1380), moment))

    def test_another_weekday_does_not_reuse_defaults(self) -> None:
        block = {
            "useSameWorkTimeInterval": False,
            "defaultFrom": 600,
            "defaultTo": 1380,
            "useSameRestrictionsOnAllWeek": False,
            "restrictions": [{"from": 660, "to": 1200, "weekMap": 1}],
        }
        empty = {
            "useSameWorkTimeInterval": False,
            "defaultFrom": 600,
            "defaultTo": 1380,
            "restrictions": [],
        }

        self.assertIsNone(choose_interval(block, THURSDAY))
        self.assertEqual(choose_interval(empty, THURSDAY), (600, 1380))

    def test_same_week_ignores_the_bit_and_shared_interval_wins(self) -> None:
        same_week = {
            "useSameWorkTimeInterval": False,
            "defaultFrom": None,
            "defaultTo": None,
            "useSameRestrictionsOnAllWeek": True,
            "restrictions": [{"from": 600, "to": 1200, "weekMap": 1}],
        }
        shared = {
            "useSameWorkTimeInterval": True,
            "defaultFrom": 600,
            "defaultTo": 1380,
            "restrictions": [{"from": 0, "to": 60, "weekMap": 127}],
        }

        self.assertEqual(choose_interval(same_week, THURSDAY), (600, 1200))
        self.assertEqual(choose_interval(shared, THURSDAY), (600, 1380))

    def test_current_interval_wins_over_an_earlier_one(self) -> None:
        block = {
            "useSameWorkTimeInterval": False,
            "defaultFrom": None,
            "defaultTo": None,
            "useSameRestrictionsOnAllWeek": True,
            "restrictions": [
                {"from": 600, "to": 840},
                {"from": 1080, "to": 1320},
            ],
        }

        self.assertEqual(choose_interval(block, THURSDAY.replace(hour=19)), (1080, 1320))
        self.assertEqual(choose_interval(block, THURSDAY.replace(hour=15)), (600, 840))

    def test_other_terminal_group_is_skipped(self) -> None:
        block = {
            "useSameWorkTimeInterval": False,
            "defaultFrom": None,
            "defaultTo": None,
            "useSameRestrictionsOnAllWeek": True,
            "restrictions": [
                {"from": 0, "to": 60, "terminalGroupId": OTHER_GROUP},
                {"from": 600, "to": 1380, "terminalGroupId": GROUP},
            ],
        }

        self.assertEqual(choose_interval(block, THURSDAY, GROUP), (600, 1380))

    def test_overnight_interval_is_open_after_midnight(self) -> None:
        moment = THURSDAY.replace(hour=1, minute=0)
        self.assertTrue(is_open((1320, 120), moment))
        self.assertFalse(is_open((1320, 120), THURSDAY.replace(hour=3)))
        self.assertEqual(slots((1320, 120), moment)[0], "2026-12-17 22:00:00.000")
        self.assertIn("2026-12-17 00:00:00.000", slots((1320, 120), moment))
        self.assertNotIn("2026-12-17 02:00:00.000", slots((1320, 120), moment))


def _pin(**extra: object) -> dict[str, object]:
    body: dict[str, object] = {"latitude": 42.98, "longitude": 47.50}
    body.update(extra)
    return body


class AddressTests(unittest.TestCase):
    def test_request_keeps_the_pin_and_rejects_a_bad_time(self) -> None:
        check = DeliveryCheck(latitude=42.98, longitude=47.5, time="asap")

        self.assertEqual(check.latitude, 42.98)
        self.assertEqual(check.longitude, 47.5)
        with self.assertRaises(ValidationError):
            DeliveryCheck(latitude=91, longitude=0)
        with self.assertRaises(ValidationError):
            DeliveryCheck(latitude=0, longitude=181)
        with self.assertRaises(ValidationError):
            DeliveryCheck(latitude=42.98, longitude=47.50, time="18:00")
        with self.assertRaises(ValidationError):
            DeliveryCheck(latitude=42.98, longitude=47.50, street="улица")


class MenuPriceTests(unittest.TestCase):
    def test_default_size_price_wins_including_zero_and_hidden(self) -> None:
        menu = {
            "itemsGroups": [
                {
                    "isHidden": True,
                    "items": [
                        {
                            "productId": PRODUCT,
                            "isHidden": True,
                            "sizePrices": [
                                {"price": 10, "isDefault": False},
                                {"price": 0, "isDefault": True},
                            ],
                        }
                    ],
                }
            ]
        }

        self.assertEqual(menu_price(menu, PRODUCT), 0.0)
        self.assertIsNone(menu_price(menu, OTHER_PRODUCT))
        self.assertIsNone(menu_price({"itemsGroups": []}, PRODUCT))


class PlaceRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_place_returns_hours_and_slots_from_delivery_restrictions(self) -> None:
        iiko = _Iiko(
            {
                "/api/1/organizations": _organization(),
                "/api/1/delivery_restrictions": _restrictions(),
            }
        )
        api = _Api(iiko)
        with patch("app.place.service.moscow_now", return_value=THURSDAY):
            response = await api.request("GET", "/place")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["name"], "Пирогова City")
        self.assertEqual(body["address"], "Махачкала, ул. Пример, 1")
        self.assertEqual(body["address_format_type"], "Legacy")
        self.assertEqual(body["latitude"], 42.98)
        self.assertEqual(body["longitude"], 47.50)
        self.assertTrue(body["open"])
        self.assertEqual(body["hours"], {"from_minutes": 600, "to_minutes": 1380})
        self.assertEqual(body["slots"][0], "2026-12-17 10:00:00.000")
        self.assertEqual(body["slots"][-1], "2026-12-17 22:30:00.000")
        self.assertEqual(len(body["slots"]), 26)
        self.assertEqual(
            _bodies(iiko, "/api/1/organizations"),
            [{"returnAdditionalInfo": True}],
        )
        self.assertEqual(
            _bodies(iiko, "/api/1/delivery_restrictions"),
            [{"organizationIds": [ORG]}],
        )
        self.assertFalse(any("business_hours" in path for path, _ in iiko.calls))

    async def test_place_returns_zero_coordinates_from_iiko(self) -> None:
        organization = _organization()
        organization["organizations"][0]["latitude"] = 0.0
        organization["organizations"][0]["longitude"] = 0.0
        iiko = _Iiko(
            {
                "/api/1/organizations": organization,
                "/api/1/delivery_restrictions": _restrictions(),
            }
        )
        with patch("app.place.service.moscow_now", return_value=THURSDAY):
            response = await _Api(iiko).request("GET", "/place")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["latitude"], 0.0)
        self.assertEqual(body["longitude"], 0.0)

    async def test_place_coordinates_are_null_when_iiko_omits_them(self) -> None:
        organization = _organization()
        del organization["organizations"][0]["latitude"]
        del organization["organizations"][0]["longitude"]
        iiko = _Iiko(
            {
                "/api/1/organizations": organization,
                "/api/1/delivery_restrictions": _restrictions(),
            }
        )
        with patch("app.place.service.moscow_now", return_value=THURSDAY):
            response = await _Api(iiko).request("GET", "/place")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertIsNone(body["latitude"])
        self.assertIsNone(body["longitude"])

    async def test_invalid_place_coordinates_are_502(self) -> None:
        organization = _organization()
        organization["organizations"][0]["latitude"] = "42.98"
        iiko = _Iiko(
            {
                "/api/1/organizations": organization,
                "/api/1/delivery_restrictions": _restrictions(),
            }
        )
        response = await _Api(iiko).request("GET", "/place")

        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["correlation_id"], "corr-org")
        self.assertIn("/api/1/organizations", response.json()["message"])

    async def test_place_is_closed_at_the_end_minute(self) -> None:
        iiko = _Iiko(
            {
                "/api/1/organizations": _organization(),
                "/api/1/delivery_restrictions": _restrictions(),
            }
        )
        closed = THURSDAY.replace(hour=23, minute=0)
        with patch("app.place.service.moscow_now", return_value=closed):
            response = await _Api(iiko).request("GET", "/place")

        body = response.json()
        self.assertFalse(body["open"])
        self.assertEqual(body["hours"], {"from_minutes": 600, "to_minutes": 1380})
        self.assertEqual(len(body["slots"]), 26)

    async def test_weekday_interval_comes_from_week_map(self) -> None:
        iiko = _Iiko(
            {
                "/api/1/organizations": _organization(),
                "/api/1/delivery_restrictions": _restrictions(
                    useSameWorkTimeInterval=False,
                    defaultFrom=None,
                    defaultTo=None,
                    useSameRestrictionsOnAllWeek=False,
                    restrictions=[{"from": 660, "to": 1200, "weekMap": 8}],
                ),
            }
        )
        with patch("app.place.service.moscow_now", return_value=THURSDAY):
            response = await _Api(iiko).request("GET", "/place")

        self.assertEqual(response.json()["hours"], {"from_minutes": 660, "to_minutes": 1200})
        self.assertTrue(response.json()["open"])

    async def test_missing_restrictions_leave_the_place_closed(self) -> None:
        iiko = _Iiko(
            {
                "/api/1/organizations": _organization(),
                "/api/1/delivery_restrictions": {
                    "correlationId": "corr-restrictions",
                    "deliveryRestrictions": [],
                },
            }
        )
        with patch("app.place.service.moscow_now", return_value=THURSDAY):
            response = await _Api(iiko).request("GET", "/place")

        body = response.json()
        self.assertEqual(body["name"], "Пирогова City")
        self.assertFalse(body["open"])
        self.assertIsNone(body["hours"])
        self.assertEqual(body["slots"], [])

    async def test_invalid_restrictions_are_502(self) -> None:
        iiko = _Iiko(
            {
                "/api/1/organizations": _organization(),
                "/api/1/delivery_restrictions": {
                    "correlationId": "corr-bad",
                    "deliveryRestrictions": "nope",
                },
            }
        )
        response = await _Api(iiko).request("GET", "/place")

        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["correlation_id"], "corr-bad")
        self.assertIn("/api/1/delivery_restrictions", response.json()["message"])

    async def test_rejected_token_is_retried_once(self) -> None:
        auth = _Auth("token-old")
        iiko = _Iiko(
            {
                "/api/1/organizations": _organization(),
                "/api/1/delivery_restrictions": _restrictions(),
            },
            unauthorized="token-old",
        )
        with patch("app.place.service.moscow_now", return_value=THURSDAY):
            response = await _Api(iiko, auth).request("GET", "/place")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(auth.invalidated, 1)
        self.assertGreaterEqual(len(_bodies(iiko, "/api/1/organizations")), 2)

    async def test_network_error_is_502(self) -> None:
        def handler(_request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("down")

        application = FastAPI()
        application.include_router(router)
        application.add_exception_handler(IikoError, iiko_error_handler)
        application.state.settings = _settings()
        application.state.auth = _Auth()
        application.state.iiko_cache = create_iiko_cache()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as iiko_client:
            application.state.http_client = iiko_client
            asgi = httpx.ASGITransport(app=application)
            async with httpx.AsyncClient(transport=asgi, base_url="http://test") as api:
                response = await api.get("/place")

        self.assertEqual(response.status_code, 502)
        self.assertIn("network", response.json()["message"])

    async def test_delivery_sends_the_pin_and_the_menu_price(self) -> None:
        iiko = _Iiko(
            {
                "/api/1/organizations": _organization("Legacy"),
                "/api/1/delivery_restrictions": _restrictions(
                    defaultDeliveryServiceProductId=OTHER_PRODUCT,
                ),
                "/api/1/delivery_restrictions/allowed": _allowed_ok(),
                **_menu(150, PRODUCT),
            }
        )
        response = await _Api(iiko).request(
            "POST",
            "/place/delivery",
            _pin(dishes_total=990, time="asap"),
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "in_zone": True,
                "reject_code": None,
                "duration_minutes": 45,
                "delivery_fee": 150.0,
            },
        )
        allowed = _bodies(iiko, "/api/1/delivery_restrictions/allowed")
        self.assertEqual(len(allowed), 1)
        self.assertEqual(
            allowed[0],
            {
                "organizationIds": [ORG],
                "isCourierDelivery": True,
                "orderLocation": {"latitude": 42.98, "longitude": 47.50},
                "deliverySum": 990.0,
            },
        )
        self.assertNotIn("deliveryAddress", allowed[0])
        self.assertNotIn("deliveryDate", allowed[0])
        self.assertNotIn("organizationId", allowed[0])
        self.assertIn("/api/menu/v3/by_id", {path for path, _ in iiko.calls})

    async def test_slot_is_sent_with_the_same_pin(self) -> None:
        iiko = _Iiko(
            {
                "/api/1/organizations": _organization("City"),
                "/api/1/delivery_restrictions": _restrictions(defaultDeliveryServiceProductId=None),
                "/api/1/delivery_restrictions/allowed": _allowed_ok(product=None),
            }
        )
        response = await _Api(iiko).request(
            "POST",
            "/place/delivery",
            _pin(dishes_total=0, time="2026-12-17 18:00:00.000"),
        )

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["delivery_fee"])
        allowed = _bodies(iiko, "/api/1/delivery_restrictions/allowed")[0]
        self.assertEqual(
            allowed["orderLocation"],
            {"latitude": 42.98, "longitude": 47.50},
        )
        self.assertNotIn("deliveryAddress", allowed)
        self.assertEqual(allowed["deliveryDate"], "2026-12-17 18:00:00.000")
        self.assertEqual(allowed["deliverySum"], 0.0)
        self.assertNotIn("/api/menu/v3/by_id", {path for path, _ in iiko.calls})

    async def test_missing_price_keeps_the_zone(self) -> None:
        iiko = _Iiko(
            {
                "/api/1/organizations": _organization(),
                "/api/1/delivery_restrictions": _restrictions(),
                "/api/1/delivery_restrictions/allowed": _allowed_ok(),
                **_menu(None, PRODUCT),
            }
        )
        response = await _Api(iiko).request(
            "POST",
            "/place/delivery",
            _pin(dishes_total=100),
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["in_zone"])
        self.assertIsNone(response.json()["delivery_fee"])

    async def test_out_of_zone_still_returns_the_fee(self) -> None:
        iiko = _Iiko(
            {
                "/api/1/organizations": _organization(),
                "/api/1/delivery_restrictions": _restrictions(),
                "/api/1/delivery_restrictions/allowed": _rejected("OutOfTerminalZone"),
                **_menu(80, PRODUCT),
            }
        )
        response = await _Api(iiko).request(
            "POST",
            "/place/delivery",
            _pin(),
        )

        self.assertEqual(
            response.json(),
            {
                "in_zone": False,
                "reject_code": "OutOfTerminalZone",
                "duration_minutes": None,
                "delivery_fee": 80.0,
            },
        )

    async def test_reject_codes_from_the_snapshot(self) -> None:
        codes = {
            "Undefined": True,
            "SumIsLessThenMinimum": True,
            "DayOfWeekIsUnacceptable": True,
            "DeliveryTimeIsUnacceptable": True,
            "OutOfTerminalZone": False,
        }
        for code, in_zone in codes.items():
            iiko = _Iiko(
                {
                    "/api/1/organizations": _organization(),
                    "/api/1/delivery_restrictions": _restrictions(defaultDeliveryServiceProductId=None),
                    "/api/1/delivery_restrictions/allowed": _rejected(code),
                }
            )
            response = await _Api(iiko).request(
                "POST",
                "/place/delivery",
                _pin(),
            )
            self.assertEqual(response.status_code, 200, code)
            self.assertEqual(response.json()["reject_code"], code)
            self.assertEqual(response.json()["in_zone"], in_zone, code)
            self.assertIsNone(response.json()["duration_minutes"])
            self.assertIsNone(response.json()["delivery_fee"])

    async def test_address_format_does_not_change_the_pin(self) -> None:
        iiko = _Iiko(
            {
                "/api/1/organizations": _organization("International"),
                "/api/1/delivery_restrictions": _restrictions(defaultDeliveryServiceProductId=None),
                "/api/1/delivery_restrictions/allowed": _allowed_ok(product=None),
            }
        )
        response = await _Api(iiko).request("POST", "/place/delivery", _pin())

        self.assertEqual(response.status_code, 200)
        allowed = _bodies(iiko, "/api/1/delivery_restrictions/allowed")[0]
        self.assertEqual(allowed["orderLocation"], {"latitude": 42.98, "longitude": 47.50})
        self.assertNotIn("deliveryAddress", allowed)

    async def test_missing_pin_is_422_before_iiko(self) -> None:
        iiko = _Iiko({})
        response = await _Api(iiko).request(
            "POST",
            "/place/delivery",
            {"longitude": 47.50},
        )

        self.assertEqual(response.status_code, 422)
        self.assertEqual(iiko.calls, [])

    async def test_pickup_points_return_a_list_from_organization_address(self) -> None:
        iiko = _Iiko({"/api/1/organizations": _organization()})
        response = await _Api(iiko).request("GET", "/place/pickup-points")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "points": [
                    {
                        "id": ORG,
                        "name": "Пирогова City",
                        "address": "Махачкала, ул. Пример, 1",
                        "address_format_type": "Legacy",
                        "latitude": 42.98,
                        "longitude": 47.50,
                    }
                ]
            },
        )
        self.assertEqual(
            _bodies(iiko, "/api/1/organizations"),
            [{"returnAdditionalInfo": True}],
        )
        self.assertFalse(any(path == "/api/1/terminal_groups" for path, _ in iiko.calls))

    async def test_pickup_points_keep_every_organization(self) -> None:
        other = "26687665-5fdc-4b56-a39b-42bf8ed02c85"
        iiko = _Iiko(
            {
                "/api/1/organizations": {
                    "correlationId": "corr-org",
                    "organizations": [
                        {
                            "id": ORG,
                            "name": "Пирогова City",
                            "restaurantAddress": "Махачкала, ул. Пример, 1",
                            "addressFormatType": "Legacy",
                        },
                        {
                            "id": other,
                            "name": "Вторая точка",
                            "restaurantAddress": "Махачкала, ул. Другая, 2",
                            "addressFormatType": "Legacy",
                        },
                    ],
                }
            }
        )
        response = await _Api(iiko).request("GET", "/place/pickup-points")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [row["id"] for row in response.json()["points"]],
            [ORG, other],
        )
        self.assertEqual(response.json()["points"][1]["address"], "Махачкала, ул. Другая, 2")
        self.assertIsNone(response.json()["points"][1]["latitude"])
        self.assertIsNone(response.json()["points"][1]["longitude"])

    async def test_pickup_points_return_zero_coordinates_from_iiko(self) -> None:
        organization = _organization()
        organization["organizations"][0]["latitude"] = 0.0
        organization["organizations"][0]["longitude"] = 0.0
        iiko = _Iiko({"/api/1/organizations": organization})
        response = await _Api(iiko).request("GET", "/place/pickup-points")

        self.assertEqual(response.status_code, 200)
        point = response.json()["points"][0]
        self.assertEqual(point["latitude"], 0.0)
        self.assertEqual(point["longitude"], 0.0)

    async def test_pickup_points_coordinates_are_null_when_iiko_omits_them(self) -> None:
        organization = _organization()
        del organization["organizations"][0]["latitude"]
        del organization["organizations"][0]["longitude"]
        iiko = _Iiko({"/api/1/organizations": organization})
        response = await _Api(iiko).request("GET", "/place/pickup-points")

        self.assertEqual(response.status_code, 200)
        point = response.json()["points"][0]
        self.assertIsNone(point["latitude"])
        self.assertIsNone(point["longitude"])

    async def test_invalid_pickup_point_coordinates_are_502(self) -> None:
        organization = _organization()
        organization["organizations"][0]["latitude"] = "42.98"
        iiko = _Iiko({"/api/1/organizations": organization})
        response = await _Api(iiko).request("GET", "/place/pickup-points")

        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["correlation_id"], "corr-org")
        self.assertIn("/api/1/organizations", response.json()["message"])

    async def test_payment_types_are_checkout_methods(self) -> None:
        iiko = _Iiko({})
        closed = await _Api(iiko).request("GET", "/place/payment-types")

        self.assertEqual(closed.status_code, 200)
        self.assertEqual(closed.json(), {"payment_types": [{"payment": "on_receipt"}]})
        self.assertEqual(iiko.calls, [])

        opened = await _Api(
            iiko,
            YOOKASSA_SHOP_ID="shop-id",
            YOOKASSA_SECRET_KEY="secret-key-value",
            YOOKASSA_RETURN_URL="https://example.test/return",
            IIKO_ONLINE_PAYMENT_TYPE_ID="online-type",
        ).request("GET", "/place/payment-types")
        self.assertEqual(opened.status_code, 200)
        self.assertEqual(
            opened.json(),
            {"payment_types": [{"payment": "on_receipt"}, {"payment": "online"}]},
        )
        self.assertEqual(iiko.calls, [])


def _organization_bodies(iiko: _Iiko) -> list[dict | None]:
    return [
        body
        for body in _bodies(iiko, "/api/1/organizations")
        if body == {"returnAdditionalInfo": True}
    ]


class CachePlaceTests(unittest.IsolatedAsyncioTestCase):
    async def test_repeated_place_load_reuses_cached_organizations_and_restrictions(self) -> None:
        iiko = _Iiko(
            {
                "/api/1/organizations": _organization(),
                "/api/1/delivery_restrictions": _restrictions(),
            }
        )
        cache = IikoCache()
        settings = _settings()
        async with httpx.AsyncClient(transport=httpx.MockTransport(iiko)) as client:
            with patch("app.place.service.moscow_now", return_value=THURSDAY):
                first = await load_place(client, "token-value", settings, cache)
            closed = THURSDAY.replace(hour=23, minute=0)
            with patch("app.place.service.moscow_now", return_value=closed):
                second = await load_place(client, "token-value", settings, cache)

        self.assertTrue(first.open)
        self.assertFalse(second.open)
        self.assertEqual(first.hours, second.hours)
        self.assertEqual(len(first.slots), 26)
        self.assertEqual(len(second.slots), 26)
        self.assertEqual(_organization_bodies(iiko), [{"returnAdditionalInfo": True}])
        self.assertEqual(
            _bodies(iiko, "/api/1/delivery_restrictions"),
            [{"organizationIds": [ORG]}],
        )

    async def test_repeated_pickup_load_reuses_cached_organizations(self) -> None:
        iiko = _Iiko({"/api/1/organizations": _organization()})
        cache = IikoCache()
        settings = _settings()
        async with httpx.AsyncClient(transport=httpx.MockTransport(iiko)) as client:
            first = await load_pickup_points(client, "token-value", settings, cache)
            second = await load_pickup_points(client, "token-value", settings, cache)

        self.assertEqual(first.points[0].id, ORG)
        self.assertEqual(second.points[0].address, "Махачкала, ул. Пример, 1")
        self.assertEqual(_organization_bodies(iiko), [{"returnAdditionalInfo": True}])

    async def test_repeated_delivery_keeps_allowed_live(self) -> None:
        iiko = _Iiko(
            {
                "/api/1/organizations": _organization(),
                "/api/1/delivery_restrictions": _restrictions(
                    defaultDeliveryServiceProductId=None,
                ),
                "/api/1/delivery_restrictions/allowed": _allowed_ok(product=None),
            }
        )
        cache = IikoCache()
        settings = _settings()
        check = DeliveryCheck(latitude=42.98, longitude=47.50)
        async with httpx.AsyncClient(transport=httpx.MockTransport(iiko)) as client:
            first = await load_delivery(client, "token-value", settings, check, cache)
            second = await load_delivery(client, "token-value", settings, check, cache)

        self.assertTrue(first.in_zone)
        self.assertTrue(second.in_zone)
        self.assertEqual(_organization_bodies(iiko), [{"returnAdditionalInfo": True}])
        self.assertEqual(
            _bodies(iiko, "/api/1/delivery_restrictions"),
            [{"organizationIds": [ORG]}],
        )
        self.assertEqual(len(_bodies(iiko, "/api/1/delivery_restrictions/allowed")), 2)

    async def test_repeated_delivery_reuses_cached_menu_price(self) -> None:
        iiko = _Iiko(
            {
                "/api/1/organizations": _organization(),
                "/api/1/delivery_restrictions": _restrictions(),
                "/api/1/delivery_restrictions/allowed": _allowed_ok(),
                **_menu(150, PRODUCT),
            }
        )
        cache = IikoCache()
        settings = _settings()
        check = DeliveryCheck(latitude=42.98, longitude=47.50)
        async with httpx.AsyncClient(transport=httpx.MockTransport(iiko)) as client:
            first = await load_delivery(client, "token-value", settings, check, cache)
            second = await load_delivery(client, "token-value", settings, check, cache)

        self.assertEqual(first.delivery_fee, 150.0)
        self.assertEqual(second.delivery_fee, 150.0)
        self.assertEqual(_organization_bodies(iiko), [{"returnAdditionalInfo": True}])
        self.assertEqual(
            _bodies(iiko, "/api/1/delivery_restrictions"),
            [{"organizationIds": [ORG]}],
        )
        self.assertEqual(len(_bodies(iiko, "/api/1/delivery_restrictions/allowed")), 2)
        self.assertEqual(len(_bodies(iiko, "/api/menu/v3/by_id")), 1)

    async def test_missing_cache_keeps_live_iiko_calls(self) -> None:
        iiko = _Iiko(
            {
                "/api/1/organizations": _organization(),
                "/api/1/delivery_restrictions": _restrictions(),
            }
        )
        settings = _settings()
        async with httpx.AsyncClient(transport=httpx.MockTransport(iiko)) as client:
            with patch("app.place.service.moscow_now", return_value=THURSDAY):
                await load_place(client, "token-value", settings)
                await load_place(client, "token-value", settings)

        self.assertEqual(
            _organization_bodies(iiko),
            [{"returnAdditionalInfo": True}, {"returnAdditionalInfo": True}],
        )
        self.assertEqual(len(_bodies(iiko, "/api/1/delivery_restrictions")), 2)


class ModuleTests(unittest.TestCase):
    def test_main_is_imported_inside_handlers_only(self) -> None:
        for path in _PLACE.glob("*.py"):
            tree = ast.parse(path.read_text())
            for node in tree.body:
                module = getattr(node, "module", None)
                self.assertNotEqual(module, "app.main", path.name)

    def test_routes_are_mounted_on_the_place_router(self) -> None:
        paths = {getattr(route, "path", None) for route in router.routes}
        self.assertEqual(
            paths,
            {"/place", "/place/pickup-points", "/place/delivery", "/place/payment-types"},
        )
