"""Load the place, pickup points, a delivery quote, and checkout payment methods.

Paths are in the local iikoCloud OpenAPI snapshot
``docs/development/server/iiko/openapi/iiko-cloud-api.yaml``:

- ``POST /api/1/organizations``
- ``POST /api/1/delivery_restrictions``
- ``POST /api/1/delivery_restrictions/allowed``

Hours stay on ``POST /api/1/delivery_restrictions``. That operation is not
deprecated and does not point at ``/api/business_hours_and_mapping``. Its
interval fields are minutes from the beginning of the day.

The menu price of ``deliveryServiceProductId`` is read from every external
menu. No price leaves ``delivery_fee`` null. The zone result is still returned.

``POST /api/1/delivery_restrictions/allowed`` receives the guest pin as
``orderLocation``. The street address is not part of this call.
"""

import asyncio
from dataclasses import dataclass
from typing import Any

import httpx

from app.config import Settings
from app.iiko.cache import KEY_DELIVERY_RESTRICTIONS
from app.iiko.cache import KEY_ORGANIZATIONS
from app.iiko.cache import TTL_DICTIONARY_SECONDS
from app.iiko.cache import IikoCache
from app.iiko.catalog import _select_organization
from app.iiko.catalog import fetch_all_menus
from app.iiko.errors import IikoError
from app.iiko.transport import correlation_id
from app.iiko.transport import post
from app.place.hours import choose_interval
from app.place.hours import is_open
from app.place.hours import moscow_now
from app.place.hours import slots
from app.place.schemas import DeliveryCheck
from app.place.schemas import DeliveryQuote
from app.place.schemas import PaymentTypeView
from app.place.schemas import PaymentTypesView
from app.place.schemas import PickupPointView
from app.place.schemas import PickupPointsView
from app.place.schemas import PlaceHours
from app.place.schemas import PlaceView
from app.yookassa import online_ready

_ORGANIZATIONS = "/api/1/organizations"
_RESTRICTIONS = "/api/1/delivery_restrictions"
_ALLOWED = "/api/1/delivery_restrictions/allowed"
_OUT_OF_ZONE = "OutOfTerminalZone"
_ON_RECEIPT = "on_receipt"
_ONLINE = "online"


async def load_place(
    client: httpx.AsyncClient,
    token: str,
    settings: Settings,
    cache: IikoCache | None = None,
) -> PlaceView:
    """Name, address, coordinates, open flag, hours, and slots of the selected organization."""
    body = await _load_organizations(client, token, settings, cache)
    organization = _organization_record(body, token, settings)
    organization_id = _record_id(organization, body, token, settings)
    restrictions = await _load_restrictions(
        client,
        token,
        settings,
        organization_id,
        cache,
    )
    block = _restrictions_block(restrictions, organization_id, token, settings)
    moment = moscow_now()
    try:
        interval = None
        if block is not None:
            interval = choose_interval(
                block,
                moment,
                _configured(settings.IIKO_TERMINAL_GROUP_ID),
            )
    except ValueError:
        raise _invalid(_RESTRICTIONS, restrictions, token, settings) from None
    place_hours = None
    if interval is not None:
        place_hours = PlaceHours(from_minutes=interval[0], to_minutes=interval[1])
    return PlaceView(
        name=_optional_str(organization.get("name"), _ORGANIZATIONS, body, token, settings),
        address=_optional_str(
            organization.get("restaurantAddress"),
            _ORGANIZATIONS,
            body,
            token,
            settings,
        ),
        address_format_type=_optional_str(
            organization.get("addressFormatType"),
            _ORGANIZATIONS,
            body,
            token,
            settings,
        ),
        latitude=_optional_float(
            organization.get("latitude"),
            _ORGANIZATIONS,
            body,
            token,
            settings,
        ),
        longitude=_optional_float(
            organization.get("longitude"),
            _ORGANIZATIONS,
            body,
            token,
            settings,
        ),
        open=is_open(interval, moment),
        hours=place_hours,
        slots=slots(interval, moment),
    )


async def load_pickup_points(
    client: httpx.AsyncClient,
    token: str,
    settings: Settings,
    cache: IikoCache | None = None,
) -> PickupPointsView:
    """Every iiko organization as a pickup point.

    The address is ``restaurantAddress``. Coordinates are the organization
    ``latitude`` and ``longitude``. Terminal group address is not used.
    The list is returned even when iiko has one organization.
    """
    body = await _load_organizations(client, token, settings, cache)
    organizations = body.get("organizations")
    if organizations is None:
        organizations = []
    if not isinstance(organizations, list):
        raise _invalid(_ORGANIZATIONS, body, token, settings)
    points: list[PickupPointView] = []
    for item in organizations:
        if not isinstance(item, dict):
            raise _invalid(_ORGANIZATIONS, body, token, settings)
        organization_id = item.get("id")
        if not isinstance(organization_id, str) or not organization_id:
            raise _invalid(_ORGANIZATIONS, body, token, settings)
        points.append(
            PickupPointView(
                id=organization_id,
                name=_optional_str(item.get("name"), _ORGANIZATIONS, body, token, settings),
                address=_optional_str(
                    item.get("restaurantAddress"),
                    _ORGANIZATIONS,
                    body,
                    token,
                    settings,
                ),
                address_format_type=_optional_str(
                    item.get("addressFormatType"),
                    _ORGANIZATIONS,
                    body,
                    token,
                    settings,
                ),
                latitude=_optional_float(
                    item.get("latitude"),
                    _ORGANIZATIONS,
                    body,
                    token,
                    settings,
                ),
                longitude=_optional_float(
                    item.get("longitude"),
                    _ORGANIZATIONS,
                    body,
                    token,
                    settings,
                ),
            )
        )
    return PickupPointsView(points=points)


async def load_delivery(
    client: httpx.AsyncClient,
    token: str,
    settings: Settings,
    check: DeliveryCheck,
    cache: IikoCache | None = None,
) -> DeliveryQuote:
    """Check courier delivery and the price of the delivery dish."""
    body = await _load_organizations(client, token, settings, cache)
    organization = _organization_record(body, token, settings)
    organization_id = _record_id(organization, body, token, settings)
    restrictions, allowed = await asyncio.gather(
        _load_restrictions(client, token, settings, organization_id, cache),
        post(
            client,
            token,
            settings,
            _ALLOWED,
            _allowed_body(organization_id, check),
        ),
    )
    block = _restrictions_block(restrictions, organization_id, token, settings)
    parsed = _parse_allowed(allowed, token, settings, _configured(settings.IIKO_TERMINAL_GROUP_ID))
    product_id = parsed.product_id
    if product_id is None and block is not None:
        try:
            product_id = _restriction_product_id(block)
        except ValueError:
            raise _invalid(_RESTRICTIONS, restrictions, token, settings) from None
    fee = None
    if product_id is not None:
        menus = await fetch_all_menus(client, token, settings, cache)
        fee = _first_menu_price(menus, product_id)
    return DeliveryQuote(
        in_zone=parsed.in_zone,
        reject_code=parsed.reject_code,
        duration_minutes=parsed.duration_minutes,
        delivery_fee=fee,
    )


async def _load_organizations(
    client: httpx.AsyncClient,
    token: str,
    settings: Settings,
    cache: IikoCache | None,
) -> dict[str, Any]:
    """Organization list. Cached when ``cache`` is set; otherwise a live iiko POST."""

    async def loader() -> dict[str, Any]:
        return await post(
            client,
            token,
            settings,
            _ORGANIZATIONS,
            {"returnAdditionalInfo": True},
        )

    if cache is None:
        return await loader()
    return await cache.get_or_load(KEY_ORGANIZATIONS, TTL_DICTIONARY_SECONDS, loader)


async def _load_restrictions(
    client: httpx.AsyncClient,
    token: str,
    settings: Settings,
    organization_id: str,
    cache: IikoCache | None,
) -> dict[str, Any]:
    """Delivery restrictions. Cached when ``cache`` is set; otherwise a live iiko POST."""

    async def loader() -> dict[str, Any]:
        return await post(
            client,
            token,
            settings,
            _RESTRICTIONS,
            {"organizationIds": [organization_id]},
        )

    if cache is None:
        return await loader()
    return await cache.get_or_load(
        KEY_DELIVERY_RESTRICTIONS,
        TTL_DICTIONARY_SECONDS,
        loader,
    )


def checkout_payment_types(settings: Settings) -> PaymentTypesView:
    """Guest checkout methods. ``on_receipt`` is always offered.

    ``online`` is included only when YooKassa checkout can start. The
    guest still sends ``on_receipt`` or ``online`` in ``POST /me/orders``.
    iiko payment type ids are not returned.
    """
    methods = [PaymentTypeView(payment=_ON_RECEIPT)]
    if online_ready(settings):
        methods.append(PaymentTypeView(payment=_ONLINE))
    return PaymentTypesView(payment_types=methods)


def _first_menu_price(menus: list[dict[str, Any]], product_id: str) -> float | None:
    """Price of ``product_id`` in the first menu that contains it."""
    for menu in menus:
        price = menu_price(menu, product_id)
        if price is not None:
            return price
    return None


def menu_price(menu: dict[str, Any], product_id: str) -> float | None:
    """Price of ``product_id`` in a MenuV3 document.

    The default size wins when its price is a number. Otherwise the first
    numeric size price is used. A missing dish or a missing price is None.
    Hidden items are included: the delivery dish may be hidden from guests.
    """
    groups = menu.get("itemsGroups")
    if not isinstance(groups, list):
        return None
    for group in groups:
        if not isinstance(group, dict):
            continue
        items = group.get("items")
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict) or item.get("productId") != product_id:
                continue
            return _size_price(item.get("sizePrices"))
    return None


@dataclass(frozen=True)
class _Allowed:
    in_zone: bool
    reject_code: str | None
    duration_minutes: int | None
    product_id: str | None


def _allowed_body(organization_id: str, check: DeliveryCheck) -> dict[str, Any]:
    body: dict[str, Any] = {
        "organizationIds": [organization_id],
        "isCourierDelivery": True,
        "orderLocation": {
            "latitude": check.latitude,
            "longitude": check.longitude,
        },
    }
    if check.dishes_total is not None:
        body["deliverySum"] = check.dishes_total
    if check.time is not None and check.time != "asap":
        body["deliveryDate"] = check.time
    return body


def _parse_allowed(
    body: dict[str, Any],
    token: str,
    settings: Settings,
    terminal_group_id: str | None,
) -> _Allowed:
    is_allowed = body.get("isAllowed")
    if not isinstance(is_allowed, bool):
        raise _invalid(_ALLOWED, body, token, settings)
    allowed_items = _item_list(body.get("allowedItems"), body, token, settings)
    rejected_items = _item_list(body.get("rejectedItems"), body, token, settings)
    codes = [_reject_code(item, body, token, settings) for item in rejected_items]
    chosen = _choose_allowed(allowed_items, terminal_group_id, body, token, settings)
    duration = None
    product_id = None
    if chosen is not None:
        duration = _duration(chosen, body, token, settings)
        product_id = _product_id(chosen.get("deliveryServiceProductId"), body, token, settings)
    if is_allowed:
        reject_code = None
        in_zone = True
    else:
        other = [code for code in codes if code != _OUT_OF_ZONE]
        reject_code = other[0] if other else (codes[0] if codes else None)
        in_zone = bool(other)
    return _Allowed(
        in_zone=in_zone,
        reject_code=reject_code,
        duration_minutes=duration,
        product_id=product_id,
    )


def _choose_allowed(
    items: list[dict[str, Any]],
    terminal_group_id: str | None,
    body: dict[str, Any],
    token: str,
    settings: Settings,
) -> dict[str, Any] | None:
    parsed: list[dict[str, Any]] = []
    for item in items:
        group = item.get("terminalGroupId")
        if not isinstance(group, str) or not group:
            raise _invalid(_ALLOWED, body, token, settings)
        parsed.append(item)
    if terminal_group_id is not None:
        for item in parsed:
            if item.get("terminalGroupId") == terminal_group_id:
                return item
    if not parsed:
        return None
    return parsed[0]


def _reject_code(
    item: dict[str, Any],
    body: dict[str, Any],
    token: str,
    settings: Settings,
) -> str:
    code = item.get("rejectCode")
    if not isinstance(code, str) or not code:
        raise _invalid(_ALLOWED, body, token, settings)
    return code


def _duration(
    item: dict[str, Any],
    body: dict[str, Any],
    token: str,
    settings: Settings,
) -> int:
    value = item.get("deliveryDurationInMinutes")
    if isinstance(value, bool) or not isinstance(value, int):
        raise _invalid(_ALLOWED, body, token, settings)
    return value


def _product_id(
    value: object,
    body: dict[str, Any],
    token: str,
    settings: Settings,
) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise _invalid(_ALLOWED, body, token, settings)
    if not value:
        return None
    return value


def _restriction_product_id(block: dict[str, Any]) -> str | None:
    default = block.get("defaultDeliveryServiceProductId")
    if default is not None and not isinstance(default, str):
        raise ValueError("defaultDeliveryServiceProductId")
    default_id = default if isinstance(default, str) and default else None
    if _flag_product(block) and default_id is not None:
        return default_id
    items = block.get("restrictions")
    if items is None:
        items = []
    if not isinstance(items, list):
        raise ValueError("restrictions")
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("restriction")
        value = item.get("deliveryServiceProductId")
        if isinstance(value, str) and value:
            return value
        if value is not None and not isinstance(value, str):
            raise ValueError("deliveryServiceProductId")
    return default_id


def _flag_product(block: dict[str, Any]) -> bool:
    value = block.get("useSameDeliveryServiceProduct")
    if value is None:
        return False
    if not isinstance(value, bool):
        raise ValueError("useSameDeliveryServiceProduct")
    return value


def _size_price(size_prices: object) -> float | None:
    if not isinstance(size_prices, list):
        return None
    fallback: float | None = None
    for size in size_prices:
        if not isinstance(size, dict):
            continue
        price = size.get("price")
        if isinstance(price, bool) or not isinstance(price, (int, float)):
            continue
        if size.get("isDefault") is True:
            return float(price)
        if fallback is None:
            fallback = float(price)
    return fallback


def _item_list(
    value: object,
    body: dict[str, Any],
    token: str,
    settings: Settings,
) -> list[dict[str, Any]]:
    if value is None:
        raise _invalid(_ALLOWED, body, token, settings)
    if not isinstance(value, list):
        raise _invalid(_ALLOWED, body, token, settings)
    items: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            raise _invalid(_ALLOWED, body, token, settings)
        items.append(item)
    return items


def _organization_record(
    body: dict[str, Any],
    token: str,
    settings: Settings,
) -> dict[str, Any]:
    organization_id = _select_organization(body, token, settings)
    organizations = body.get("organizations")
    if not isinstance(organizations, list):
        raise _invalid(_ORGANIZATIONS, body, token, settings)
    for item in organizations:
        if isinstance(item, dict) and item.get("id") == organization_id:
            return item
    raise IikoError(
        "iiko organization details are missing",
        status=502,
        correlation_id=correlation_id(body, token, settings),
    )


def _record_id(
    organization: dict[str, Any],
    body: dict[str, Any],
    token: str,
    settings: Settings,
) -> str:
    organization_id = organization.get("id")
    if not isinstance(organization_id, str) or not organization_id:
        raise _invalid(_ORGANIZATIONS, body, token, settings)
    return organization_id


def _restrictions_block(
    body: dict[str, Any],
    organization_id: str,
    token: str,
    settings: Settings,
) -> dict[str, Any] | None:
    rows = body.get("deliveryRestrictions")
    if rows is None:
        rows = []
    if not isinstance(rows, list):
        raise _invalid(_RESTRICTIONS, body, token, settings)
    matched: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            raise _invalid(_RESTRICTIONS, body, token, settings)
        row_organization = row.get("organizationId")
        if not isinstance(row_organization, str) or not row_organization:
            raise _invalid(_RESTRICTIONS, body, token, settings)
        if row_organization == organization_id:
            matched.append(row)
    if len(matched) > 1:
        raise _invalid(_RESTRICTIONS, body, token, settings)
    if not matched:
        return None
    return matched[0]


def _optional_str(
    value: object,
    path: str,
    body: dict[str, Any],
    token: str,
    settings: Settings,
) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise _invalid(path, body, token, settings)
    return value


def _optional_float(
    value: object,
    path: str,
    body: dict[str, Any],
    token: str,
    settings: Settings,
) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _invalid(path, body, token, settings)
    return float(value)


def _configured(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    return stripped


def _invalid(
    path: str,
    body: dict[str, Any],
    token: str,
    settings: Settings,
) -> IikoError:
    return IikoError(
        f"iiko response from {path} is invalid",
        status=502,
        correlation_id=correlation_id(body, token, settings),
    )
