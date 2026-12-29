"""Local MenuV3 search, without calling iiko."""

import ast
import unittest
from pathlib import Path

from app.menu import to_guest_menu
from app.search import SearchHit, normalize_query, query_is_blank, search_dishes

GYRO = "103037"
COFFEE = "104128"
MARKET = "104222"

GYRO_DISH = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
COFFEE_DISH = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
MARKET_DISH = "cccccccc-cccc-cccc-cccc-cccccccccccc"
SHARED_DISH = "dddddddd-dddd-dddd-dddd-dddddddddddd"
HIDDEN_DISH = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"
STOPPED_DISH = "ffffffff-ffff-ffff-ffff-ffffffffffff"
OPEN_DISH = "11111111-1111-1111-1111-111111111111"

_SEARCH_PY = Path(__file__).resolve().parents[1] / "app" / "search.py"


def _size(sku: str, price: float = 100, *, hidden: bool = False, size_id: str | None = None) -> dict:
    entry: dict = {"sku": sku, "price": price, "isDefault": True}
    if size_id is not None:
        entry["sizeId"] = size_id
    if hidden:
        entry["isHidden"] = True
    return entry


def _item(
    name: str,
    product_id: str,
    *,
    description: str | None = None,
    sku: str = "size-sku",
    tags: list[str] | None = None,
    labels: list[str] | None = None,
    hidden: bool = False,
    hidden_size_sku: str | None = None,
) -> dict:
    sizes = [_size(sku, size_id="size-1")]
    if hidden_size_sku is not None:
        sizes.append(_size(hidden_size_sku, hidden=True, size_id="size-hidden"))
    item: dict = {
        "name": name,
        "productId": product_id,
        "sizePrices": sizes,
    }
    if description is not None:
        item["description"] = description
    if tags is not None:
        item["tags"] = tags
    if labels is not None:
        item["labels"] = labels
    if hidden:
        item["isHidden"] = True
    return item


def _product(
    product_id: str,
    sku: str,
    *,
    barcode: str | None = None,
    outer_ean: str | None = None,
    measure_unit: str = "порц",
) -> dict:
    product: dict = {"id": product_id, "sku": sku, "measureUnit": measure_unit}
    if barcode is not None:
        product["barcodes"] = [{"barcode": barcode}]
    if outer_ean is not None:
        product["outerEanCode"] = outer_ean
    return product


def _menu(
    menu_id: str,
    name: str,
    groups: list[dict],
    products: list[dict],
) -> dict:
    return {
        "id": menu_id,
        "name": name,
        "itemsGroups": groups,
        "products": products,
    }


def _gyro_menu() -> dict:
    return _menu(
        GYRO,
        "Гиро",
        [
            {
                "id": "group-gyro",
                "name": "Гиро",
                "items": [
                    _item(
                        "Классический гиро",
                        GYRO_DISH,
                        description="Курица и соус",
                        sku="GYRO-SIZE",
                        tags=["spicy"],
                        labels=["hit"],
                    )
                ],
            }
        ],
        [
            _product(
                GYRO_DISH,
                "GYRO-SKU",
                barcode="4601234567890",
                outer_ean="4600000000001",
            )
        ],
    )


def _coffee_menu() -> dict:
    return _menu(
        COFFEE,
        "Кофейня",
        [
            {
                "id": "group-coffee",
                "name": "Напитки",
                "items": [_item("Капучино", COFFEE_DISH, sku="CAP-SIZE")],
            }
        ],
        [_product(COFFEE_DISH, "CAP-SKU")],
    )


def _market_menu() -> dict:
    return _menu(
        MARKET,
        "Маркет",
        [
            {
                "id": "group-market",
                "name": "Молочка",
                "items": [_item("Сырники творожные", MARKET_DISH, sku="MKT-SIZE")],
            }
        ],
        [_product(MARKET_DISH, "MKT-SKU", barcode="4609999999999")],
    )


def _shared_menu() -> dict:
    dish = _item("Общий соус", SHARED_DISH, sku="SAUCE-SIZE")
    return _menu(
        GYRO,
        "Гиро",
        [
            {"id": "group-a", "name": "Соусы", "items": [dish]},
            {"id": "group-b", "name": "Добавки", "items": [dict(dish)]},
        ],
        [_product(SHARED_DISH, "SAUCE-SKU")],
    )


def _hidden_menu() -> dict:
    return _menu(
        GYRO,
        "Гиро",
        [
            {
                "id": "group-hidden",
                "name": "Скрытая",
                "isHidden": True,
                "items": [_item("Скрытый гиро", HIDDEN_DISH, sku="HID-SIZE")],
            },
            {
                "id": "group-open",
                "name": "Открытая",
                "items": [
                    _item("Скрытая позиция", HIDDEN_DISH, hidden=True, sku="HID-ITEM"),
                    _item(
                        "Видимый гиро",
                        GYRO_DISH,
                        sku="VIS-SIZE",
                        hidden_size_sku="HIDDEN-SIZE-SKU",
                    ),
                ],
            },
        ],
        [_product(GYRO_DISH, "VIS-SKU"), _product(HIDDEN_DISH, "HID-SKU")],
    )


def _stop_menu() -> dict:
    return _menu(
        GYRO,
        "Гиро",
        [
            {
                "id": "group-stop",
                "name": "Блюда",
                "items": [
                    _item("Стоп блюдо", STOPPED_DISH, sku="STOP-SIZE"),
                    _item("Открытое блюдо", OPEN_DISH, sku="OPEN-SIZE"),
                ],
            }
        ],
        [_product(STOPPED_DISH, "STOP-SKU"), _product(OPEN_DISH, "OPEN-SKU")],
    )


class QueryHelperTests(unittest.TestCase):
    def test_normalize_query_trims_and_treats_missing_as_empty(self) -> None:
        self.assertEqual(normalize_query("  гиро  "), "гиро")
        self.assertEqual(normalize_query("   "), "")
        self.assertEqual(normalize_query(None), "")
        self.assertTrue(query_is_blank("  "))
        self.assertFalse(query_is_blank("гиро"))

    def test_blank_query_returns_empty_list(self) -> None:
        self.assertEqual(search_dishes([_gyro_menu()], [], "   "), [])
        self.assertEqual(search_dishes([_gyro_menu()], [], None), [])


class SearchMatchTests(unittest.TestCase):
    def test_name_match_returns_guest_dish_shape(self) -> None:
        hits = search_dishes([_gyro_menu()], [], "гиро")

        self.assertEqual(len(hits), 1)
        hit = hits[0]
        self.assertIsInstance(hit, SearchHit)
        guest = to_guest_menu(_gyro_menu(), []).categories[0].items[0]
        dumped = hit.model_dump()
        self.assertEqual(dumped["product_id"], guest.product_id)
        self.assertEqual(dumped["name"], "Классический гиро")
        self.assertEqual(dumped["description"], "Курица и соус")
        self.assertEqual(dumped["measure_unit"], "порц")
        self.assertEqual(dumped["stopped"], False)
        self.assertEqual(dumped["sizes"][0]["sku"], "GYRO-SIZE")
        self.assertEqual(dumped["service_id"], GYRO)
        self.assertEqual(dumped["service_name"], "Гиро")
        self.assertEqual(dumped["category_id"], "group-gyro")
        self.assertEqual(dumped["category_name"], "Гиро")
        self.assertEqual(
            set(dumped),
            {
                "product_id",
                "name",
                "description",
                "measure_unit",
                "sizes",
                "stopped",
                "service_id",
                "service_name",
                "category_id",
                "category_name",
            },
        )

    def test_barcode_sku_and_tag_match_raw_fields(self) -> None:
        menus = [_gyro_menu()]
        barcode_hits = search_dishes(menus, [], "4601234567890")
        product_sku_hits = search_dishes(menus, [], "GYRO-SKU")
        size_sku_hits = search_dishes(menus, [], "GYRO-SIZE")
        tag_hits = search_dishes(menus, [], "spicy")
        label_hits = search_dishes(menus, [], "hit")
        ean_hits = search_dishes(menus, [], "4600000000001")
        product_id_hits = search_dishes(menus, [], GYRO_DISH)
        description_hits = search_dishes(menus, [], "соус")
        category_hits = search_dishes(menus, [], "Гиро")
        menu_hits = search_dishes([_coffee_menu()], [], "Кофейня")

        self.assertEqual([hit.product_id for hit in barcode_hits], [GYRO_DISH])
        self.assertEqual([hit.product_id for hit in product_sku_hits], [GYRO_DISH])
        self.assertEqual([hit.product_id for hit in size_sku_hits], [GYRO_DISH])
        self.assertEqual([hit.product_id for hit in tag_hits], [GYRO_DISH])
        self.assertEqual([hit.product_id for hit in label_hits], [GYRO_DISH])
        self.assertEqual([hit.product_id for hit in ean_hits], [GYRO_DISH])
        self.assertEqual([hit.product_id for hit in product_id_hits], [GYRO_DISH])
        self.assertEqual([hit.product_id for hit in description_hits], [GYRO_DISH])
        self.assertEqual([hit.product_id for hit in category_hits], [GYRO_DISH])
        self.assertEqual([hit.product_id for hit in menu_hits], [COFFEE_DISH])

    def test_match_is_case_insensitive(self) -> None:
        hits = search_dishes([_gyro_menu()], [], "КЛАССИЧЕСКИЙ")
        sku_hits = search_dishes([_gyro_menu()], [], "gyro-sku")
        tag_hits = search_dishes([_gyro_menu()], [], "SPICY")

        self.assertEqual([hit.name for hit in hits], ["Классический гиро"])
        self.assertEqual([hit.product_id for hit in sku_hits], [GYRO_DISH])
        self.assertEqual([hit.product_id for hit in tag_hits], [GYRO_DISH])

    def test_hidden_groups_items_and_sizes_are_skipped(self) -> None:
        hidden_name = search_dishes([_hidden_menu()], [], "Скрыт")
        hidden_size = search_dishes([_hidden_menu()], [], "HIDDEN-SIZE-SKU")
        visible = search_dishes([_hidden_menu()], [], "Видимый")

        self.assertEqual(hidden_name, [])
        self.assertEqual(hidden_size, [])
        self.assertEqual([hit.name for hit in visible], ["Видимый гиро"])
        self.assertEqual([size.sku for size in visible[0].sizes], ["VIS-SIZE"])

    def test_stopped_dish_stays_with_stopped_true(self) -> None:
        stops = [
            {"productId": STOPPED_DISH, "balance": 0},
            {"productId": OPEN_DISH, "balance": 4},
        ]
        hits = search_dishes([_stop_menu()], stops, "блюдо")
        by_id = {hit.product_id: hit for hit in hits}

        self.assertEqual(set(by_id), {STOPPED_DISH, OPEN_DISH})
        self.assertTrue(by_id[STOPPED_DISH].stopped)
        self.assertTrue(by_id[STOPPED_DISH].sizes[0].stopped)
        self.assertFalse(by_id[OPEN_DISH].stopped)
        self.assertFalse(by_id[OPEN_DISH].sizes[0].stopped)

        guest = to_guest_menu(_stop_menu(), stops)
        guest_flags = {dish.product_id: dish.stopped for dish in guest.categories[0].items}
        self.assertEqual(guest_flags[STOPPED_DISH], by_id[STOPPED_DISH].stopped)
        self.assertEqual(guest_flags[OPEN_DISH], by_id[OPEN_DISH].stopped)

    def test_one_dish_in_two_categories_yields_two_rows(self) -> None:
        hits = search_dishes([_shared_menu()], [], "соус")

        self.assertEqual(len(hits), 2)
        self.assertEqual([hit.product_id for hit in hits], [SHARED_DISH, SHARED_DISH])
        self.assertEqual([hit.category_id for hit in hits], ["group-a", "group-b"])
        self.assertEqual([hit.category_name for hit in hits], ["Соусы", "Добавки"])

    def test_service_id_filters_to_one_menu_including_market(self) -> None:
        menus = [_gyro_menu(), _coffee_menu(), _market_menu()]
        market = search_dishes(menus, [], "Сырники", service_id=MARKET)
        gyro = search_dishes(menus, [], "гиро", service_id=GYRO)
        coffee_miss = search_dishes(menus, [], "гиро", service_id=COFFEE)
        unfiltered = search_dishes(menus, [], "Сырники")

        self.assertEqual([hit.service_id for hit in market], [MARKET])
        self.assertEqual(market[0].service_name, "Маркет")
        self.assertEqual([hit.service_id for hit in gyro], [GYRO])
        self.assertEqual(coffee_miss, [])
        self.assertEqual([hit.service_id for hit in unfiltered], [MARKET])

    def test_unknown_query_returns_empty_list(self) -> None:
        self.assertEqual(search_dishes([_gyro_menu(), _market_menu()], [], "неттакого"), [])

    def test_mapping_of_menus_is_accepted(self) -> None:
        hits = search_dishes({GYRO: _gyro_menu(), MARKET: _market_menu()}, [], "Капучино")
        self.assertEqual(hits, [])
        market = search_dishes({MARKET: _market_menu()}, [], "творожные")
        self.assertEqual(market[0].service_id, MARKET)


class SearchIsolationTests(unittest.TestCase):
    def test_search_module_does_not_call_iiko(self) -> None:
        source = _SEARCH_PY.read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                imported.add(node.module.split(".")[0])
                imported.add(node.module)

        self.assertNotIn("httpx", imported)
        self.assertNotIn("app.iiko", imported)
        self.assertNotIn("app.iiko.catalog", imported)
        self.assertNotIn("/api/menu/v3/by_id", source)
        self.assertNotIn("fetch_service_menu", source)
        self.assertNotIn("fetch_menus", source)


if __name__ == "__main__":
    unittest.main()
