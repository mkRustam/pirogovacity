"""Stop-list parsing and menu flags, without calling iiko."""

import json
import unittest

import httpx

from app.config import Settings
from app.iiko.cache import KEY_STOP_LIST, create_iiko_cache
from app.iiko.catalog import (
    _select_terminal_group,
    _stop_items,
    fetch_all_menus,
    fetch_menus,
    fetch_service_menu,
    fetch_services,
    fetch_stop_list,
)
from app.iiko.errors import IikoError
from app.menu import to_guest_menu
from app.stop_list import StopQuery, check_stop, check_stops, to_stop_list

ORG = "15576554-4ecb-4a45-928a-31af7dc91b74"
GROUP = "f86c3665-aa92-b42c-01a2-3b6028f2006a"
WHOLE_A = "e42b9a1b-5fa5-4aba-b36e-1db79889def9"
SIZED = "16b1b677-1b11-4e49-a5b9-bdf4a1a1ca20"
SIZE = "65733e53-946a-48b4-9bbf-81ca7e3d0c09"
OTHER_SIZE = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
WHOLE_B = "52f83f50-f3e5-4216-8ea5-6251ed37fd65"
OPEN = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
LIMITED = "cccccccc-cccc-cccc-cccc-cccccccccccc"

LIVE_STOP_LIST = {
    "correlationId": "01a283d8-f0d4-7d8c-a9a7-b433310a264e",
    "terminalGroupStopLists": [
        {
            "organizationId": ORG,
            "items": [
                {
                    "terminalGroupId": GROUP,
                    "items": [
                        {
                            "balance": 0.0,
                            "productId": WHOLE_A,
                            "sku": "00003",
                            "dateAdd": "2026-12-17 10:52:02.811",
                        },
                        {
                            "balance": 0.0,
                            "productId": SIZED,
                            "sizeId": SIZE,
                            "sku": "00005",
                            "dateAdd": "2026-12-17 10:52:12.854",
                        },
                        {
                            "balance": 0.0,
                            "productId": WHOLE_B,
                            "sku": "00006",
                            "dateAdd": "2026-12-17 10:52:16.068",
                        },
                    ],
                }
            ],
        }
    ],
}


def _settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "IIKO_BASE_URL": "https://api-ru.iiko.services",
        "IIKO_APP_ID": "app-id-value",
        "IIKO_CLIENT_SECRET": "client-secret-value",
        "IIKO_API_KEY": "api-key-value",
        "IIKO_ORGANIZATION_ID": None,
        "IIKO_PRICE_CATEGORY_ID": None,
        "IIKO_TERMINAL_GROUP_ID": None,
    }
    values.update(overrides)
    return Settings.model_construct(**values)


def _menu_payload() -> dict:
    return {
        "id": "menu-1",
        "name": "Меню",
        "itemsGroups": [
            {
                "id": "group-1",
                "name": "Блюда",
                "items": [
                    {
                        "name": "Целиком",
                        "productId": WHOLE_A,
                        "sizePrices": [
                            {"sizeId": "size-a", "price": 100},
                            {"sizeId": "size-b", "price": 200},
                        ],
                    },
                    {
                        "name": "Один размер",
                        "productId": SIZED,
                        "sizePrices": [
                            {"sizeId": SIZE, "price": 100},
                            {"sizeId": OTHER_SIZE, "price": 120},
                        ],
                    },
                    {
                        "name": "Второй целиком",
                        "productId": WHOLE_B,
                        "sizePrices": [{"sizeId": "size-c", "price": 50}],
                    },
                    {
                        "name": "В продаже",
                        "productId": OPEN,
                        "sizePrices": [{"sizeId": "size-d", "price": 10}],
                    },
                    {
                        "name": "С остатком",
                        "productId": LIMITED,
                        "sizePrices": [{"sizeId": "size-e", "price": 10}],
                    },
                ],
            }
        ],
    }


class StopListParseTests(unittest.TestCase):
    def test_live_fragment_keeps_balance_and_optional_size(self) -> None:
        items = _stop_items(LIVE_STOP_LIST, ORG, GROUP, "token-value", _settings())

        self.assertEqual(
            items,
            [
                {"productId": WHOLE_A, "balance": 0.0},
                {"productId": SIZED, "balance": 0.0, "sizeId": SIZE},
                {"productId": WHOLE_B, "balance": 0.0},
            ],
        )

    def test_empty_list_is_not_an_error(self) -> None:
        items = _stop_items(
            {"correlationId": "c", "terminalGroupStopLists": []},
            ORG,
            GROUP,
            "token-value",
            _settings(),
        )

        self.assertEqual(items, [])

    def test_other_organization_and_group_are_skipped(self) -> None:
        body = {
            "correlationId": "c",
            "terminalGroupStopLists": [
                {
                    "organizationId": "other-org",
                    "items": [
                        {
                            "terminalGroupId": GROUP,
                            "items": [{"balance": 0, "productId": WHOLE_A}],
                        }
                    ],
                },
                {
                    "organizationId": ORG,
                    "items": [
                        {
                            "terminalGroupId": "other-group",
                            "items": [{"balance": 0, "productId": WHOLE_B}],
                        }
                    ],
                },
            ],
        }

        self.assertEqual(_stop_items(body, ORG, GROUP, "token-value", _settings()), [])

    def test_missing_balance_is_rejected(self) -> None:
        body = {
            "correlationId": "corr-1",
            "terminalGroupStopLists": [
                {
                    "organizationId": ORG,
                    "items": [
                        {
                            "terminalGroupId": GROUP,
                            "items": [{"productId": WHOLE_A}],
                        }
                    ],
                }
            ],
        }

        with self.assertRaises(IikoError) as raised:
            _stop_items(body, ORG, GROUP, "token-value", _settings())

        self.assertEqual(raised.exception.status, 502)
        self.assertEqual(raised.exception.correlation_id, "corr-1")


class TerminalGroupSelectionTests(unittest.TestCase):
    def test_single_active_group_is_selected_and_sleeping_group_is_ignored(self) -> None:
        body = {
            "correlationId": "c",
            "terminalGroups": [
                {
                    "organizationId": ORG,
                    "items": [{"id": GROUP, "name": "Основная группа"}],
                }
            ],
            "terminalGroupsInSleep": [
                {
                    "organizationId": ORG,
                    "items": [{"id": "sleeping", "name": "Спит"}],
                }
            ],
        }

        selected = _select_terminal_group(body, ORG, "token-value", _settings())

        self.assertEqual(selected, GROUP)

    def test_several_groups_require_the_setting(self) -> None:
        body = {
            "correlationId": "c",
            "terminalGroups": [
                {
                    "organizationId": ORG,
                    "items": [
                        {"id": GROUP, "name": "Основная группа"},
                        {"id": "second", "name": "Вторая"},
                    ],
                }
            ],
        }

        with self.assertRaises(IikoError) as raised:
            _select_terminal_group(body, ORG, "token-value", _settings())

        self.assertEqual(raised.exception.status, 409)
        self.assertIn("IIKO_TERMINAL_GROUP_ID", raised.exception.message)

    def test_configured_group_missing_from_the_list_is_not_found(self) -> None:
        body = {
            "correlationId": "c",
            "terminalGroups": [
                {
                    "organizationId": ORG,
                    "items": [{"id": GROUP, "name": "Основная группа"}],
                }
            ],
        }
        settings = _settings(IIKO_TERMINAL_GROUP_ID="missing-group")

        with self.assertRaises(IikoError) as raised:
            _select_terminal_group(body, ORG, "token-value", settings)

        self.assertEqual(raised.exception.status, 404)


class MenuFlagTests(unittest.TestCase):
    def test_live_rows_mark_whole_products_and_one_size(self) -> None:
        items = _stop_items(LIVE_STOP_LIST, ORG, GROUP, "token-value", _settings())
        items.append({"productId": LIMITED, "balance": 5, "sizeId": "size-e"})
        menu = to_guest_menu(_menu_payload(), items)
        dishes = {dish.product_id: dish for dish in menu.categories[0].items}

        whole = dishes[WHOLE_A]
        self.assertTrue(whole.stopped)
        self.assertTrue(all(size.stopped for size in whole.sizes))

        sized = dishes[SIZED]
        self.assertFalse(sized.stopped)
        stopped_sizes = {size.size_id for size in sized.sizes if size.stopped}
        self.assertEqual(stopped_sizes, {SIZE})

        self.assertTrue(dishes[WHOLE_B].stopped)
        self.assertTrue(dishes[WHOLE_B].sizes[0].stopped)
        self.assertFalse(dishes[OPEN].stopped)
        self.assertFalse(dishes[OPEN].sizes[0].stopped)
        self.assertFalse(dishes[LIMITED].stopped)
        self.assertFalse(dishes[LIMITED].sizes[0].stopped)

    def test_empty_stop_list_leaves_every_flag_false(self) -> None:
        menu = to_guest_menu(_menu_payload(), [])

        for dish in menu.categories[0].items:
            self.assertFalse(dish.stopped)
            self.assertTrue(all(size.stopped is False for size in dish.sizes))

    def test_stopped_is_present_in_the_guest_json(self) -> None:
        menu = to_guest_menu(_menu_payload(), [])
        body = menu.model_dump()
        dish = body["categories"][0]["items"][0]

        self.assertIn("stopped", dish)
        self.assertIn("stopped", dish["sizes"][0])


class FetchMenuRequestTests(unittest.IsolatedAsyncioTestCase):
    async def test_stop_list_is_requested_for_the_selected_group(self) -> None:
        calls: list[tuple[str, dict | None]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content) if request.content else None
            calls.append((request.url.path, body))
            if request.url.path == "/api/1/organizations":
                return httpx.Response(200, json={"organizations": [{"id": ORG, "name": "Мой ресторан"}]})
            if request.url.path == "/api/2/menu":
                return httpx.Response(
                    200,
                    json={"externalMenus": [{"id": "menu-ext", "name": "Внешнее"}], "priceCategories": []},
                )
            if request.url.path == "/api/1/terminal_groups":
                return httpx.Response(
                    200,
                    json={
                        "correlationId": "c",
                        "terminalGroups": [
                            {"organizationId": ORG, "items": [{"id": GROUP, "name": "Основная группа"}]}
                        ],
                        "terminalGroupsInSleep": [],
                    },
                )
            if request.url.path == "/api/menu/v3/by_id":
                return httpx.Response(200, json={"id": "menu-1", "name": "Меню"})
            if request.url.path == "/api/1/stop_lists":
                return httpx.Response(200, json=LIVE_STOP_LIST)
            raise AssertionError(request.url.path)

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            source = await fetch_service_menu(client, "token-value", _settings(), "menu-ext")

        assert source is not None
        self.assertEqual(source.menu["id"], "menu-1")
        self.assertEqual(len(source.stop_items), 3)
        self.assertIn(("/api/1/stop_lists", {
            "organizationIds": [ORG],
            "terminalGroupsIds": [GROUP],
            "returnSize": True,
        }), calls)
        self.assertIn(("/api/1/terminal_groups", {"organizationIds": [ORG]}), calls)
        self.assertIn(("/api/1/organizations", {"returnAdditionalInfo": True}), calls)


class StopListEndpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.rows = _stop_items(LIVE_STOP_LIST, ORG, GROUP, "token-value", _settings())
        self.rows.append({"productId": LIMITED, "balance": 5, "sizeId": "size-e"})

    def test_list_keeps_every_row_and_marks_zero_balance(self) -> None:
        listed = to_stop_list(self.rows)

        self.assertEqual(
            [(item.product_id, item.size_id, item.balance, item.stopped) for item in listed.items],
            [
                (WHOLE_A, None, 0.0, True),
                (SIZED, SIZE, 0.0, True),
                (WHOLE_B, None, 0.0, True),
                (LIMITED, "size-e", 5.0, False),
            ],
        )

    def test_one_dish_uses_product_row_and_matching_size(self) -> None:
        whole = check_stop(StopQuery(product_id=WHOLE_A), self.rows)
        self.assertTrue(whole.in_stop_list)
        self.assertTrue(whole.stopped)

        sized_without_size = check_stop(StopQuery(product_id=SIZED), self.rows)
        self.assertFalse(sized_without_size.in_stop_list)
        self.assertFalse(sized_without_size.stopped)

        sized = check_stop(StopQuery(product_id=SIZED, size_id=SIZE), self.rows)
        self.assertTrue(sized.in_stop_list)
        self.assertTrue(sized.stopped)

        other = check_stop(StopQuery(product_id=SIZED, size_id=OTHER_SIZE), self.rows)
        self.assertFalse(other.in_stop_list)

        covered = check_stop(StopQuery(product_id=WHOLE_A, size_id=OTHER_SIZE), self.rows)
        self.assertTrue(covered.in_stop_list)
        self.assertTrue(covered.stopped)

        limited = check_stop(StopQuery(product_id=LIMITED, size_id="size-e"), self.rows)
        self.assertTrue(limited.in_stop_list)
        self.assertFalse(limited.stopped)

        missing = check_stop(StopQuery(product_id=OPEN), self.rows)
        self.assertFalse(missing.in_stop_list)
        self.assertFalse(missing.stopped)

    def test_several_dishes_keep_request_order(self) -> None:
        result = check_stops(
            [
                StopQuery(product_id=OPEN),
                StopQuery(product_id=SIZED, size_id=SIZE),
                StopQuery(product_id=WHOLE_B, size_id="  "),
            ],
            self.rows,
        )

        self.assertEqual(
            [(item.product_id, item.size_id, item.in_stop_list, item.stopped) for item in result.items],
            [
                (OPEN, None, False, False),
                (SIZED, SIZE, True, True),
                (WHOLE_B, None, True, True),
            ],
        )


class FetchStopListRequestTests(unittest.IsolatedAsyncioTestCase):
    async def test_stop_list_request_does_not_load_the_menu(self) -> None:
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.path)
            if request.url.path == "/api/1/organizations":
                return httpx.Response(200, json={"organizations": [{"id": ORG, "name": "Мой ресторан"}]})
            if request.url.path == "/api/1/terminal_groups":
                return httpx.Response(
                    200,
                    json={
                        "correlationId": "c",
                        "terminalGroups": [
                            {"organizationId": ORG, "items": [{"id": GROUP, "name": "Основная группа"}]}
                        ],
                        "terminalGroupsInSleep": [],
                    },
                )
            if request.url.path == "/api/1/stop_lists":
                return httpx.Response(200, json=LIVE_STOP_LIST)
            raise AssertionError(request.url.path)

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            rows = await fetch_stop_list(client, "token-value", _settings())

        self.assertEqual(len(rows), 3)
        self.assertEqual(
            calls,
            ["/api/1/organizations", "/api/1/terminal_groups", "/api/1/stop_lists"],
        )


def _catalog_handler(
    calls: list[tuple[str, dict | None]],
    stop_payload: dict | None = None,
    stop_payload_factory=None,
):
    payload = LIVE_STOP_LIST if stop_payload is None else stop_payload

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        calls.append((request.url.path, body))
        if request.url.path == "/api/1/organizations":
            return httpx.Response(200, json={"organizations": [{"id": ORG, "name": "Мой ресторан"}]})
        if request.url.path == "/api/2/menu":
            return httpx.Response(
                200,
                json={"externalMenus": [{"id": "menu-ext", "name": "Внешнее"}], "priceCategories": []},
            )
        if request.url.path == "/api/1/terminal_groups":
            return httpx.Response(
                200,
                json={
                    "correlationId": "c",
                    "terminalGroups": [
                        {"organizationId": ORG, "items": [{"id": GROUP, "name": "Основная группа"}]}
                    ],
                    "terminalGroupsInSleep": [],
                },
            )
        if request.url.path == "/api/menu/v3/by_id":
            return httpx.Response(200, json=_menu_payload())
        if request.url.path == "/api/1/stop_lists":
            current = stop_payload_factory() if stop_payload_factory is not None else payload
            return httpx.Response(200, json=current)
        raise AssertionError(request.url.path)

    return handler


class CatalogCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_second_cached_menu_call_does_not_hit_iiko(self) -> None:
        calls: list[tuple[str, dict | None]] = []
        cache = create_iiko_cache()
        transport = httpx.MockTransport(_catalog_handler(calls))
        async with httpx.AsyncClient(transport=transport) as client:
            first = await fetch_service_menu(client, "token-value", _settings(), "menu-ext", cache)
            paths_after_first = [path for path, _body in calls]
            second = await fetch_service_menu(client, "token-value", _settings(), "menu-ext", cache)

        assert first is not None
        assert second is not None
        self.assertEqual(first.menu["id"], "menu-1")
        self.assertEqual(second.stop_items, first.stop_items)
        self.assertEqual([path for path, _body in calls], paths_after_first)
        self.assertIn(("/api/1/organizations", {"returnAdditionalInfo": True}), calls)

    async def test_second_cached_stop_list_call_does_not_hit_iiko(self) -> None:
        calls: list[tuple[str, dict | None]] = []
        cache = create_iiko_cache()
        transport = httpx.MockTransport(_catalog_handler(calls))
        async with httpx.AsyncClient(transport=transport) as client:
            first = await fetch_stop_list(client, "token-value", _settings(), cache)
            paths_after_first = [path for path, _body in calls]
            second = await fetch_stop_list(client, "token-value", _settings(), cache)

        self.assertEqual(len(first), 3)
        self.assertEqual(second, first)
        self.assertEqual(
            paths_after_first,
            ["/api/1/organizations", "/api/1/terminal_groups", "/api/1/stop_lists"],
        )
        self.assertEqual([path for path, _body in calls], paths_after_first)
        self.assertEqual(calls[0], ("/api/1/organizations", {"returnAdditionalInfo": True}))

    async def test_second_cached_fetch_menus_and_all_menus_do_not_hit_iiko(self) -> None:
        calls: list[tuple[str, dict | None]] = []
        cache = create_iiko_cache()
        transport = httpx.MockTransport(_catalog_handler(calls))
        async with httpx.AsyncClient(transport=transport) as client:
            listed = await fetch_services(client, "token-value", _settings(), cache)
            menus = await fetch_menus(client, "token-value", _settings(), cache=cache)
            all_menus = await fetch_all_menus(client, "token-value", _settings(), cache)
            paths_after_first = [path for path, _body in calls]
            listed_again = await fetch_services(client, "token-value", _settings(), cache)
            menus_again = await fetch_menus(client, "token-value", _settings(), cache=cache)
            all_menus_again = await fetch_all_menus(client, "token-value", _settings(), cache)

        self.assertEqual([item.id for item in listed], ["menu-ext"])
        self.assertEqual(listed_again, listed)
        self.assertEqual(menus.known_ids, frozenset({"menu-ext"}))
        self.assertEqual(menus_again.menus, menus.menus)
        self.assertEqual(len(all_menus), 1)
        self.assertEqual(all_menus_again, all_menus)
        self.assertEqual([path for path, _body in calls], paths_after_first)

    async def test_stop_overlay_uses_current_stop_list_without_reloading_menu(self) -> None:
        calls: list[tuple[str, dict | None]] = []
        stop_payload = {"correlationId": "c", "terminalGroupStopLists": []}
        cache = create_iiko_cache()
        transport = httpx.MockTransport(
            _catalog_handler(calls, stop_payload_factory=lambda: stop_payload)
        )
        async with httpx.AsyncClient(transport=transport) as client:
            first = await fetch_service_menu(client, "token-value", _settings(), "menu-ext", cache)
            stop_payload.clear()
            stop_payload.update(LIVE_STOP_LIST)
            cache.invalidate(KEY_STOP_LIST)
            second = await fetch_service_menu(client, "token-value", _settings(), "menu-ext", cache)

        assert first is not None
        assert second is not None
        self.assertEqual(first.stop_items, [])
        self.assertEqual(len(second.stop_items), 3)
        self.assertEqual(second.menu, first.menu)
        menu_loads = [path for path, _body in calls if path == "/api/menu/v3/by_id"]
        stop_loads = [path for path, _body in calls if path == "/api/1/stop_lists"]
        self.assertEqual(len(menu_loads), 1)
        self.assertEqual(len(stop_loads), 2)
        dishes = {
            dish.product_id: dish
            for dish in to_guest_menu(second.menu, second.stop_items).categories[0].items
        }
        self.assertTrue(dishes[WHOLE_A].stopped)

    async def test_without_cache_second_call_still_hits_iiko(self) -> None:
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.path)
            if request.url.path == "/api/1/organizations":
                return httpx.Response(200, json={"organizations": [{"id": ORG, "name": "Мой ресторан"}]})
            if request.url.path == "/api/1/terminal_groups":
                return httpx.Response(
                    200,
                    json={
                        "correlationId": "c",
                        "terminalGroups": [
                            {"organizationId": ORG, "items": [{"id": GROUP, "name": "Основная группа"}]}
                        ],
                        "terminalGroupsInSleep": [],
                    },
                )
            if request.url.path == "/api/1/stop_lists":
                return httpx.Response(200, json=LIVE_STOP_LIST)
            raise AssertionError(request.url.path)

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            await fetch_stop_list(client, "token-value", _settings())
            await fetch_stop_list(client, "token-value", _settings())

        self.assertEqual(
            calls,
            [
                "/api/1/organizations",
                "/api/1/terminal_groups",
                "/api/1/stop_lists",
                "/api/1/organizations",
                "/api/1/terminal_groups",
                "/api/1/stop_lists",
            ],
        )


if __name__ == "__main__":
    unittest.main()
