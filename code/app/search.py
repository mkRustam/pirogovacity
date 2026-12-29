"""Search guest dishes in raw MenuV3 payloads.

Matching uses MenuV3 fields that the guest ``Dish`` mapping drops: product
``sku``, ``barcodes``, ``outerEanCode``, item ``tags``, and item ``labels``.
Guest dish shape and the stop-list overlay come from ``to_guest_menu``.
This module does not call iiko and does not expose an HTTP route.
"""

from pydantic import BaseModel, ConfigDict

from app.menu import DishSize, to_guest_menu


class SearchHit(BaseModel):
    """One guest dish plus the menu and category it was found in."""

    model_config = ConfigDict(extra="ignore")

    product_id: str | None = None
    name: str
    description: str | None = None
    measure_unit: str | None = None
    sizes: list[DishSize]
    stopped: bool = False
    service_id: str
    service_name: str
    category_id: str
    category_name: str


def normalize_query(q: str | None) -> str:
    """Trim ``q``. ``None`` and whitespace-only values become an empty string."""
    if q is None:
        return ""
    if not isinstance(q, str):
        raise ValueError("q must be a string")
    return q.strip()


def query_is_blank(q: str | None) -> bool:
    """True when ``q`` is missing or empty after trimming."""
    return normalize_query(q) == ""


def search_dishes(
    menus: list[dict] | tuple[dict, ...] | dict[str, dict] | dict,
    stop_items: list[dict] | None = None,
    q: str | None = "",
    service_id: str | None = None,
) -> list[SearchHit]:
    """Return guest hits from raw MenuV3 payloads.

    ``menus`` is one MenuV3 dict, a list of those dicts, or a mapping of
    menu id to payload. ``stop_items`` are the same rows ``to_guest_menu``
    accepts. ``q`` is trimmed and matched case-insensitively as a substring
    of name, description, ``productId``, product ``sku``, size ``sku``,
    barcodes, ``outerEanCode``, tags, labels, category name, and menu name.

    Hidden groups, items, and sizes are skipped. Stopped dishes stay in the
    result with ``stopped`` true. One dish in two categories yields two
    hits. ``service_id`` keeps only the menu whose ``id`` matches, including
    Market ``104222`` when that payload is present. A blank query or no
    match returns an empty list.
    """
    needle = normalize_query(q)
    if not needle:
        return []
    folded = needle.casefold()
    wanted = _optional_service_id(service_id)
    hits: list[SearchHit] = []
    for payload in _menu_payloads(menus):
        hits.extend(_search_menu(payload, stop_items, folded, wanted))
    return hits


def _optional_service_id(service_id: str | None) -> str | None:
    if service_id is None:
        return None
    if not isinstance(service_id, str):
        raise ValueError("service_id must be a string")
    stripped = service_id.strip()
    if not stripped:
        return None
    return stripped


def _menu_payloads(
    menus: list[dict] | tuple[dict, ...] | dict[str, dict] | dict,
) -> list[dict]:
    if isinstance(menus, dict):
        if _looks_like_menu(menus):
            return [menus]
        payloads: list[dict] = []
        for payload in menus.values():
            if not isinstance(payload, dict):
                raise ValueError("menu payload must be an object")
            payloads.append(payload)
        return payloads
    if isinstance(menus, (list, tuple)):
        payloads = []
        for payload in menus:
            if not isinstance(payload, dict):
                raise ValueError("menu payload must be an object")
            payloads.append(payload)
        return payloads
    raise ValueError("menus must be a MenuV3 object, a list, or a mapping")


def _looks_like_menu(payload: dict) -> bool:
    return isinstance(payload.get("id"), str) and isinstance(payload.get("name"), str)


def _search_menu(
    payload: dict,
    stop_items: list[dict] | None,
    needle: str,
    service_id: str | None,
) -> list[SearchHit]:
    guest = to_guest_menu(payload, stop_items)
    if service_id is not None and guest.id != service_id:
        return []
    products = _products_by_id(payload.get("products"))
    raw_groups = _visible_groups(payload.get("itemsGroups"))
    hits: list[SearchHit] = []
    for group, category in zip(raw_groups, guest.categories, strict=True):
        raw_items = _visible_entries(group.get("items"), "items")
        for item, dish in zip(raw_items, category.items, strict=True):
            if not _item_matches(item, products, group, guest.name, needle):
                continue
            hits.append(
                SearchHit(
                    product_id=dish.product_id,
                    name=dish.name,
                    description=dish.description,
                    measure_unit=dish.measure_unit,
                    sizes=dish.sizes,
                    stopped=dish.stopped,
                    service_id=guest.id,
                    service_name=guest.name,
                    category_id=category.id,
                    category_name=category.name,
                )
            )
    return hits


def _item_matches(
    item: dict,
    products: dict[str, dict],
    group: dict,
    menu_name: str,
    needle: str,
) -> bool:
    product_id = item.get("productId")
    product = products.get(product_id) if isinstance(product_id, str) else None
    fields = [
        item.get("name"),
        item.get("description"),
        product_id,
        group.get("name"),
        menu_name,
    ]
    if product is not None:
        fields.append(product.get("sku"))
        fields.append(product.get("outerEanCode"))
        fields.extend(_barcodes(product.get("barcodes")))
    fields.extend(_visible_size_skus(item.get("sizePrices")))
    fields.extend(_string_list(item.get("tags")))
    fields.extend(_string_list(item.get("labels")))
    return any(_contains(value, needle) for value in fields)


def _contains(value: object, needle: str) -> bool:
    return isinstance(value, str) and needle in value.casefold()


def _barcodes(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    found: list[str] = []
    for entry in value:
        if isinstance(entry, dict):
            barcode = entry.get("barcode")
            if isinstance(barcode, str):
                found.append(barcode)
    return found


def _visible_size_skus(value: object) -> list[str]:
    found: list[str] = []
    for entry in _visible_entries(value, "sizePrices"):
        sku = entry.get("sku")
        if isinstance(sku, str):
            found.append(sku)
    return found


def _string_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [entry for entry in value if isinstance(entry, str)]


def _products_by_id(value: object) -> dict[str, dict]:
    products: dict[str, dict] = {}
    if not isinstance(value, list):
        return products
    for product in value:
        if not isinstance(product, dict):
            continue
        product_id = product.get("id")
        if isinstance(product_id, str) and product_id:
            products[product_id] = product
    return products


def _visible_groups(value: object) -> list[dict]:
    return [group for group in _visible_entries(value, "itemsGroups")]


def _visible_entries(value: object, field: str) -> list[dict]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"{field} must be a list")
    entries: list[dict] = []
    for entry in value:
        if not isinstance(entry, dict):
            raise ValueError(f"{field} entries must be objects")
        if entry.get("isHidden") is True:
            continue
        entries.append(entry)
    return entries
