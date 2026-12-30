"""Map an iiko MenuV3 dict to the guest menu.

The source shape is ``NomenclatureV3.MenuV3`` from ``POST /api/menu/v3/by_id``
in the local OpenAPI snapshot. Unknown keys are ignored. This module does
not call iiko.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict

MeasureUnit = Literal["GRAM", "KILOGRAM", "MILLILITER", "LITER"]


class Nutrition(BaseModel):
    """Proteins, fats, carbs, and energy of one size."""

    model_config = ConfigDict(extra="ignore")

    proteins: float | None = None
    fats: float | None = None
    carbs: float | None = None
    energy: float | None = None


class DishSize(BaseModel):
    """One visible size of a dish, in the order iiko sent it."""

    model_config = ConfigDict(extra="ignore")

    size_id: str | None = None
    name: str | None = None
    sku: str | None = None
    is_default: bool = False
    price: float | None = None
    weight: float | None = None
    measure_unit: MeasureUnit | None = None
    image_url: str | None = None
    nutrition: Nutrition | None = None
    stopped: bool = False


class Dish(BaseModel):
    """One visible menu item and every size iiko returned for it."""

    model_config = ConfigDict(extra="ignore")

    product_id: str | None = None
    name: str
    description: str | None = None
    measure_unit: str | None = None
    sizes: list[DishSize]
    stopped: bool = False


class Category(BaseModel):
    """One visible item group, in payload order."""

    model_config = ConfigDict(extra="ignore")

    id: str
    name: str
    image_url: str | None = None
    items: list[Dish]


class GuestMenu(BaseModel):
    """Guest menu built from a MenuV3 payload."""

    model_config = ConfigDict(extra="ignore")

    id: str
    name: str
    categories: list[Category]


class ServiceItem(BaseModel):
    """One service tile: the external menu id and its list name."""

    model_config = ConfigDict(extra="ignore")

    id: str
    name: str


class ServiceList(BaseModel):
    """External menus available as guest services."""

    model_config = ConfigDict(extra="ignore")

    items: list[ServiceItem]


def to_guest_menu(payload: dict, stop_items: list[dict] | None = None) -> GuestMenu:
    """Build a guest menu from a MenuV3 dict and stop-list rows.

    ``id`` and ``name`` must be present strings. Groups, items, and sizes
    with ``isHidden`` true are skipped. Every remaining size is returned.
    A category ``image_url`` is ``itemsGroups[].buttonImageUrl``.
    ``isDefault`` is false when absent. The dish ``measure_unit`` is the
    nomenclature unit from ``products[].measureUnit`` (for example ``порц``).
    A size ``measure_unit`` is ``measureUnitType`` when iiko sends one of
    ``GRAM``, ``KILOGRAM``, ``MILLILITER``, or ``LITER``.

    Each stop-list row has ``productId``, ``balance``, and an optional
    ``sizeId``. ``balance`` above zero leaves the position on sale. A missing
    or blank ``sizeId`` with ``balance`` at or below zero stops the product
    and every size. A ``sizeId`` stops only that size. The dish is stopped
    when the product itself is stopped or every visible size is stopped.
    """
    if not isinstance(payload, dict):
        raise ValueError("menu payload must be an object")
    menu_id = _required_menu_str(payload, "id")
    menu_name = _required_menu_str(payload, "name")
    products = _products_by_id(payload.get("products"))
    stops = _index_stops([] if stop_items is None else stop_items)
    categories = [
        _category(group, products, stops)
        for group in _object_list(payload.get("itemsGroups"), "itemsGroups")
        if not _is_hidden(group)
    ]
    return GuestMenu(id=menu_id, name=menu_name, categories=categories)


def _required_menu_str(payload: dict, key: str) -> str:
    if key not in payload or payload[key] is None:
        raise ValueError(f"menu {key} is missing")
    value = payload[key]
    if not isinstance(value, str):
        raise ValueError(f"menu {key} must be a string")
    return value


def _is_hidden(entry: dict) -> bool:
    return entry.get("isHidden") is True


def _object_list(value: object, field: str) -> list[dict]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"{field} must be a list")
    entries: list[dict] = []
    for entry in value:
        if not isinstance(entry, dict):
            raise ValueError(f"{field} entries must be objects")
        entries.append(entry)
    return entries


def _products_by_id(value: object) -> dict[str, dict]:
    products: dict[str, dict] = {}
    for product in _object_list(value, "products"):
        product_id = product.get("id")
        if isinstance(product_id, str) and product_id:
            products[product_id] = product
    return products


def _category(
    group: dict,
    products: dict[str, dict],
    stops: tuple[set[str], set[tuple[str, str]]],
) -> Category:
    group_id = group.get("id")
    group_name = group.get("name")
    if not isinstance(group_id, str) or not isinstance(group_name, str):
        raise ValueError("category id and name must be strings")
    items = [
        _dish(item, products, stops)
        for item in _object_list(group.get("items"), "items")
        if not _is_hidden(item)
    ]
    return Category(
        id=group_id,
        name=group_name,
        image_url=_optional_str(group.get("buttonImageUrl"), "buttonImageUrl"),
        items=items,
    )


def _dish(
    item: dict,
    products: dict[str, dict],
    stops: tuple[set[str], set[tuple[str, str]]],
) -> Dish:
    name = item.get("name")
    if not isinstance(name, str):
        raise ValueError("item name is required")
    product_id = _optional_str(item.get("productId"), "productId")
    description = _optional_str(item.get("description"), "description")
    product = products.get(product_id) if product_id is not None else None
    measure_unit = None
    if product is not None:
        measure_unit = _optional_str(product.get("measureUnit"), "measureUnit")
    product_stops, size_stops = stops
    sizes = [
        _size(
            entry,
            _size_stopped(product_id, entry.get("sizeId"), product_stops, size_stops),
        )
        for entry in _object_list(item.get("sizePrices"), "sizePrices")
        if not _is_hidden(entry)
    ]
    product_stopped = product_id is not None and product_id in product_stops
    every_size_stopped = bool(sizes) and all(size.stopped for size in sizes)
    return Dish(
        product_id=product_id,
        name=name,
        description=description,
        measure_unit=measure_unit,
        sizes=sizes,
        stopped=product_stopped or every_size_stopped,
    )


def _size(entry: dict, stopped: bool) -> DishSize:
    return DishSize(
        size_id=_optional_str(entry.get("sizeId"), "sizeId"),
        name=_blank_as_none(_optional_str(entry.get("sizeName"), "sizeName")),
        sku=_optional_str(entry.get("sku"), "sku"),
        is_default=entry.get("isDefault") is True,
        price=_optional_float(entry.get("price"), "price"),
        weight=_optional_float(entry.get("weight"), "weight"),
        measure_unit=_measure_unit(entry.get("measureUnitType")),
        image_url=_optional_str(entry.get("buttonImageUrl"), "buttonImageUrl"),
        nutrition=_nutrition(entry.get("nutritions")),
        stopped=stopped,
    )


def _index_stops(stop_items: list[dict]) -> tuple[set[str], set[tuple[str, str]]]:
    """Split rows into whole-product stops and size stops.

    ``balance`` above zero is still on sale. A missing or blank ``sizeId``
    stops the product. Any other ``sizeId`` stops that size only.
    """
    products: set[str] = set()
    sizes: set[tuple[str, str]] = set()
    for item in stop_items:
        if not isinstance(item, dict):
            raise ValueError("stop item must be an object")
        product_id = item.get("productId")
        if not isinstance(product_id, str) or not product_id:
            raise ValueError("stop item productId is required")
        if "balance" not in item or item.get("balance") is None:
            raise ValueError("stop item balance is required")
        balance = item.get("balance")
        if isinstance(balance, bool) or not isinstance(balance, (int, float)):
            raise ValueError("stop item balance must be a number")
        if balance > 0:
            continue
        size_id = item.get("sizeId")
        if size_id is None or (isinstance(size_id, str) and not size_id.strip()):
            products.add(product_id)
            continue
        if not isinstance(size_id, str):
            raise ValueError("stop item sizeId must be a string")
        sizes.add((product_id, size_id))
    return products, sizes


def _size_stopped(
    product_id: str | None,
    size_id: object,
    products: set[str],
    sizes: set[tuple[str, str]],
) -> bool:
    if product_id is None:
        return False
    if product_id in products:
        return True
    if not isinstance(size_id, str) or not size_id:
        return False
    return (product_id, size_id) in sizes


def _blank_as_none(value: str | None) -> str | None:
    if value is None or not value.strip():
        return None
    return value


def _measure_unit(value: object) -> MeasureUnit | None:
    if value == "GRAM":
        return "GRAM"
    if value == "KILOGRAM":
        return "KILOGRAM"
    if value == "MILLILITER":
        return "MILLILITER"
    if value == "LITER":
        return "LITER"
    return None


def _optional_str(value: object, field: str) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    raise ValueError(f"{field} must be a string")


def _optional_float(value: object, field: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a number")
    return float(value)


def _nutrition(value: object) -> Nutrition | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("nutritions must be an object")
    return Nutrition(
        proteins=_optional_float(value.get("proteins"), "proteins"),
        fats=_optional_float(value.get("fats"), "fats"),
        carbs=_optional_float(value.get("carbs"), "carbs"),
        energy=_optional_float(value.get("energy"), "energy"),
    )
