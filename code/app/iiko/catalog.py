"""Fetch iiko external menus and the stop-list of one terminal group.

The bearer token is supplied by the caller. This module does not obtain one
and does not map the menu into a guest model. HTTP POST is
``app.iiko.transport.post``, which does not retry a rejected token.

Paths below are in the local iikoCloud OpenAPI snapshot
``docs/development/server/iiko/openapi/iiko-cloud-api.yaml``:

- ``POST /api/1/organizations``
- ``POST /api/2/menu`` (the operation has no request body)
- ``POST /api/1/terminal_groups``
- ``POST /api/menu/v3/by_id``
- ``POST /api/1/stop_lists``
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx

from app.config import Settings
from app.iiko.cache import (
    KEY_MENUS,
    KEY_ORGANIZATIONS,
    KEY_STOP_LIST,
    KEY_TERMINAL_GROUPS,
    TTL_DICTIONARY_SECONDS,
    TTL_MENU_SECONDS,
    TTL_STOP_LIST_SECONDS,
    IikoCache,
    menu_key,
)
from app.iiko.errors import IikoError
from app.iiko.transport import correlation_id as _correlation_id
from app.iiko.transport import post as _post
from app.iiko.transport import scrub as _scrub

_ORGANIZATIONS_PATH = "/api/1/organizations"
_MENUS_PATH = "/api/2/menu"
_TERMINAL_GROUPS_PATH = "/api/1/terminal_groups"
_MENU_BY_ID_PATH = "/api/menu/v3/by_id"
_STOP_LISTS_PATH = "/api/1/stop_lists"
_ORGANIZATIONS_BODY: dict[str, Any] = {"returnAdditionalInfo": True}

# iiko external menu that the guest app treats as Market, not as a service tile.
MARKET_MENU_ID = "104222"


@dataclass(frozen=True)
class ExternalMenu:
    """One external menu from ``POST /api/2/menu``."""

    id: str
    name: str


@dataclass(frozen=True)
class MenuSource:
    """Raw MenuV3 payload and stop-list rows for the selected terminal group."""

    menu: dict[str, Any]
    stop_items: list[dict[str, Any]]


@dataclass(frozen=True)
class MenusSource:
    """MenuV3 payloads keyed by external menu id, plus the shared stop-list."""

    menus: dict[str, dict[str, Any]]
    known_ids: frozenset[str]
    stop_items: list[dict[str, Any]]


def _configured_id(value: str | None) -> str | None:
    """Return a configured id, or None when the setting was left empty."""
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    return stripped


def _string_id(item: Any) -> str | None:
    if not isinstance(item, dict):
        return None
    item_id = item.get("id")
    if not isinstance(item_id, str) or not item_id:
        return None
    return item_id


def _id_and_name(item: Any) -> tuple[str, str | None]:
    if not isinstance(item, dict):
        return "", None
    raw_id = item.get("id")
    raw_name = item.get("name")
    item_id = raw_id if isinstance(raw_id, str) else ""
    name = raw_name if isinstance(raw_name, str) or raw_name is None else None
    return item_id, name


def _choice_message(
    subject: str,
    setting_name: str,
    items: list[Any],
    token: str,
    settings: Settings,
) -> str:
    parts: list[str] = []
    for item in items:
        item_id, name = _id_and_name(item)
        name_text = "null" if name is None else name.replace("\r", " ").replace("\n", " ")
        parts.append(f"id={item_id} name={name_text}")
    if not items:
        message = f"iiko returned no {subject}; set {setting_name}"
    else:
        listed = "; ".join(parts)
        message = f"iiko returned multiple {subject}; set {setting_name}: {listed}"
    return _scrub(message, token, settings)


def _invalid_response(path: str, body: dict[str, Any], token: str, settings: Settings) -> IikoError:
    return IikoError(
        f"iiko response from {path} is invalid",
        status=502,
        correlation_id=_correlation_id(body, token, settings),
    )


def _select_organization(body: dict[str, Any], token: str, settings: Settings) -> str:
    organizations = body.get("organizations")
    if organizations is None:
        organizations = []
    if not isinstance(organizations, list):
        raise _invalid_response(_ORGANIZATIONS_PATH, body, token, settings)

    correlation_id = _correlation_id(body, token, settings)
    configured = _configured_id(settings.IIKO_ORGANIZATION_ID)
    if configured is not None:
        # An empty or omitted list means the API did not enumerate organizations.
        # A non-empty list that does not contain the configured id is a miss.
        if organizations and all(_string_id(item) != configured for item in organizations):
            raise IikoError(
                _scrub(
                    f"Organization {configured} is not in the iiko organizations list",
                    token,
                    settings,
                ),
                status=404,
                correlation_id=correlation_id,
            )
        return configured

    if len(organizations) != 1:
        raise IikoError(
            _choice_message(
                "organizations",
                "IIKO_ORGANIZATION_ID",
                organizations,
                token,
                settings,
            ),
            status=409,
            correlation_id=correlation_id,
        )
    organization_id = _string_id(organizations[0])
    if organization_id is None:
        raise IikoError(
            "iiko organization is missing an id",
            status=502,
            correlation_id=correlation_id,
        )
    return organization_id


def _read_external_menus(
    body: dict[str, Any],
    token: str,
    settings: Settings,
) -> list[ExternalMenu]:
    """Return every external menu. A missing id or name is an invalid body."""
    menus = body.get("externalMenus")
    if menus is None:
        menus = []
    if not isinstance(menus, list):
        raise _invalid_response(_MENUS_PATH, body, token, settings)

    found: list[ExternalMenu] = []
    for item in menus:
        if not isinstance(item, dict):
            raise _invalid_response(_MENUS_PATH, body, token, settings)
        item_id = item.get("id")
        name = item.get("name")
        if not isinstance(item_id, str) or not item_id or not isinstance(name, str):
            raise _invalid_response(_MENUS_PATH, body, token, settings)
        found.append(ExternalMenu(id=item_id, name=name))
    return found


def _select_price_category(
    body: dict[str, Any],
    token: str,
    settings: Settings,
) -> str | None:
    """Choose ``priceCategoryId`` from the ``POST /api/2/menu`` payload.

    A configured id is sent as given. An empty category list omits the field.
    Exactly one category is selected. Several categories require
    ``IIKO_PRICE_CATEGORY_ID``.
    """
    categories = body.get("priceCategories")
    if categories is None:
        categories = []
    if not isinstance(categories, list):
        raise _invalid_response(_MENUS_PATH, body, token, settings)

    correlation_id = _correlation_id(body, token, settings)
    configured = _configured_id(settings.IIKO_PRICE_CATEGORY_ID)
    if configured is not None:
        return configured
    if len(categories) == 0:
        return None
    if len(categories) != 1:
        raise IikoError(
            _choice_message(
                "price categories",
                "IIKO_PRICE_CATEGORY_ID",
                categories,
                token,
                settings,
            ),
            status=409,
            correlation_id=correlation_id,
        )
    category_id = _string_id(categories[0])
    if category_id is None:
        raise IikoError(
            "iiko price category is missing an id",
            status=502,
            correlation_id=correlation_id,
        )
    return category_id


def _select_terminal_group(
    body: dict[str, Any],
    organization_id: str,
    token: str,
    settings: Settings,
) -> str:
    """Choose the terminal group whose stop-list applies to the menu.

    ``terminalGroupsInSleep`` is ignored. A configured
    ``IIKO_TERMINAL_GROUP_ID`` is used as given when the active list is empty
    or contains that id. Exactly one active group of the organization is
    selected. Several groups, or none, require ``IIKO_TERMINAL_GROUP_ID``.
    """
    groups = _active_terminal_groups(body, organization_id, token, settings)
    correlation_id = _correlation_id(body, token, settings)
    configured = _configured_id(settings.IIKO_TERMINAL_GROUP_ID)
    if configured is not None:
        if groups and all(_string_id(item) != configured for item in groups):
            raise IikoError(
                _scrub(
                    f"Terminal group {configured} is not in the iiko terminal groups list",
                    token,
                    settings,
                ),
                status=404,
                correlation_id=correlation_id,
            )
        return configured

    if len(groups) != 1:
        raise IikoError(
            _choice_message(
                "terminal groups",
                "IIKO_TERMINAL_GROUP_ID",
                groups,
                token,
                settings,
            ),
            status=409,
            correlation_id=correlation_id,
        )
    group_id = _string_id(groups[0])
    if group_id is None:
        raise IikoError(
            "iiko terminal group is missing an id",
            status=502,
            correlation_id=correlation_id,
        )
    return group_id


def _active_terminal_groups(
    body: dict[str, Any],
    organization_id: str,
    token: str,
    settings: Settings,
) -> list[dict[str, Any]]:
    wrappers = body.get("terminalGroups")
    if wrappers is None:
        wrappers = []
    if not isinstance(wrappers, list):
        raise _invalid_response(_TERMINAL_GROUPS_PATH, body, token, settings)

    groups: list[dict[str, Any]] = []
    for wrapper in wrappers:
        if not isinstance(wrapper, dict):
            raise _invalid_response(_TERMINAL_GROUPS_PATH, body, token, settings)
        wrapper_organization = wrapper.get("organizationId")
        if not isinstance(wrapper_organization, str) or not wrapper_organization:
            raise _invalid_response(_TERMINAL_GROUPS_PATH, body, token, settings)
        if wrapper_organization != organization_id:
            continue
        items = wrapper.get("items")
        if items is None:
            items = []
        if not isinstance(items, list):
            raise _invalid_response(_TERMINAL_GROUPS_PATH, body, token, settings)
        for item in items:
            if not isinstance(item, dict):
                raise _invalid_response(_TERMINAL_GROUPS_PATH, body, token, settings)
            groups.append(item)
    return groups


def _stop_items(
    body: dict[str, Any],
    organization_id: str,
    terminal_group_id: str,
    token: str,
    settings: Settings,
) -> list[dict[str, Any]]:
    """Flatten ``StopListItem`` rows for one organization and terminal group.

    The response shape is ``terminalGroupStopLists[].items[].items[]``.
    An empty list is a stop-list with no positions. Rows for another
    organization or terminal group are skipped. ``sku`` and ``dateAdd`` are
    dropped. A missing or blank ``sizeId`` is omitted.
    """
    wrappers = body.get("terminalGroupStopLists")
    if wrappers is None:
        wrappers = []
    if not isinstance(wrappers, list):
        raise _invalid_response(_STOP_LISTS_PATH, body, token, settings)

    items: list[dict[str, Any]] = []
    for wrapper in wrappers:
        if not isinstance(wrapper, dict):
            raise _invalid_response(_STOP_LISTS_PATH, body, token, settings)
        wrapper_organization = wrapper.get("organizationId")
        if not isinstance(wrapper_organization, str) or not wrapper_organization:
            raise _invalid_response(_STOP_LISTS_PATH, body, token, settings)
        if wrapper_organization != organization_id:
            continue
        groups = wrapper.get("items")
        if groups is None:
            groups = []
        if not isinstance(groups, list):
            raise _invalid_response(_STOP_LISTS_PATH, body, token, settings)
        for group in groups:
            if not isinstance(group, dict):
                raise _invalid_response(_STOP_LISTS_PATH, body, token, settings)
            group_id = group.get("terminalGroupId")
            if not isinstance(group_id, str) or not group_id:
                raise _invalid_response(_STOP_LISTS_PATH, body, token, settings)
            if group_id != terminal_group_id:
                continue
            raw_items = group.get("items")
            if raw_items is None:
                raw_items = []
            if not isinstance(raw_items, list):
                raise _invalid_response(_STOP_LISTS_PATH, body, token, settings)
            for raw in raw_items:
                items.append(_stop_item(raw, body, token, settings))
    return items


def _stop_item(
    raw: Any,
    body: dict[str, Any],
    token: str,
    settings: Settings,
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise _invalid_response(_STOP_LISTS_PATH, body, token, settings)
    product_id = raw.get("productId")
    if not isinstance(product_id, str) or not product_id:
        raise _invalid_response(_STOP_LISTS_PATH, body, token, settings)
    if "balance" not in raw or raw.get("balance") is None:
        raise _invalid_response(_STOP_LISTS_PATH, body, token, settings)
    balance = raw.get("balance")
    if isinstance(balance, bool) or not isinstance(balance, (int, float)):
        raise _invalid_response(_STOP_LISTS_PATH, body, token, settings)
    size_id = raw.get("sizeId")
    if isinstance(size_id, str) and not size_id.strip():
        size_id = None
    if size_id is not None and not isinstance(size_id, str):
        raise _invalid_response(_STOP_LISTS_PATH, body, token, settings)
    item: dict[str, Any] = {"productId": product_id, "balance": float(balance)}
    if size_id is not None:
        item["sizeId"] = size_id
    return item


def _menu_body(
    external_menu_id: str,
    organization_id: str,
    price_category_id: str | None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "externalMenuId": external_menu_id,
        "organizationId": organization_id,
    }
    if price_category_id is not None:
        body["priceCategoryId"] = price_category_id
    return body


async def _cached(
    cache: IikoCache | None,
    key: str,
    ttl: float,
    loader: Callable[[], Awaitable[dict[str, Any]]],
) -> dict[str, Any]:
    """Return a raw iiko payload, using ``cache`` when the caller passed one."""
    if cache is None:
        return await loader()
    return await cache.get_or_load(key, ttl, loader)


async def _load_organizations(
    client: httpx.AsyncClient,
    token: str,
    settings: Settings,
    cache: IikoCache | None,
) -> dict[str, Any]:
    return await _cached(
        cache,
        KEY_ORGANIZATIONS,
        TTL_DICTIONARY_SECONDS,
        lambda: _post(client, token, settings, _ORGANIZATIONS_PATH, _ORGANIZATIONS_BODY),
    )


async def _load_menus_list(
    client: httpx.AsyncClient,
    token: str,
    settings: Settings,
    cache: IikoCache | None,
) -> dict[str, Any]:
    return await _cached(
        cache,
        KEY_MENUS,
        TTL_DICTIONARY_SECONDS,
        lambda: _post(client, token, settings, _MENUS_PATH, None),
    )


async def _load_terminal_groups(
    client: httpx.AsyncClient,
    token: str,
    settings: Settings,
    cache: IikoCache | None,
    organization_id: str,
) -> dict[str, Any]:
    return await _cached(
        cache,
        KEY_TERMINAL_GROUPS,
        TTL_DICTIONARY_SECONDS,
        lambda: _post(
            client,
            token,
            settings,
            _TERMINAL_GROUPS_PATH,
            {"organizationIds": [organization_id]},
        ),
    )


async def _load_menu_payload(
    client: httpx.AsyncClient,
    token: str,
    settings: Settings,
    cache: IikoCache | None,
    menu_id: str,
    organization_id: str,
    price_category_id: str | None,
) -> dict[str, Any]:
    return await _cached(
        cache,
        menu_key(menu_id, organization_id, price_category_id),
        TTL_MENU_SECONDS,
        lambda: _post(
            client,
            token,
            settings,
            _MENU_BY_ID_PATH,
            _menu_body(menu_id, organization_id, price_category_id),
        ),
    )


async def _load_stop_list_payload(
    client: httpx.AsyncClient,
    token: str,
    settings: Settings,
    cache: IikoCache | None,
    organization_id: str,
    terminal_group_id: str,
) -> dict[str, Any]:
    return await _cached(
        cache,
        KEY_STOP_LIST,
        TTL_STOP_LIST_SECONDS,
        lambda: _post(
            client,
            token,
            settings,
            _STOP_LISTS_PATH,
            _stop_list_body(organization_id, terminal_group_id),
        ),
    )


async def _load_menu_context(
    client: httpx.AsyncClient,
    token: str,
    settings: Settings,
    cache: IikoCache | None = None,
) -> tuple[str, list[ExternalMenu], str | None, str]:
    """Organization, external menus, price category, and terminal group."""
    organizations = await _load_organizations(client, token, settings, cache)
    organization_id = _select_organization(organizations, token, settings)
    menus, terminal_groups = await asyncio.gather(
        _load_menus_list(client, token, settings, cache),
        _load_terminal_groups(client, token, settings, cache, organization_id),
    )
    listed = _read_external_menus(menus, token, settings)
    terminal_group_id = _select_terminal_group(
        terminal_groups,
        organization_id,
        token,
        settings,
    )
    price_category_id = _select_price_category(menus, token, settings)
    return organization_id, listed, price_category_id, terminal_group_id


async def fetch_services(
    client: httpx.AsyncClient,
    token: str,
    settings: Settings,
    cache: IikoCache | None = None,
) -> list[ExternalMenu]:
    """Return the external menus from ``POST /api/2/menu``.

    The request has no body. Full menus and the stop-list are not loaded.
    An empty list is a valid result. A non-200 response becomes ``IikoError``
    with that status. An invalid body becomes ``IikoError`` with status 502.
    A 401 is not retried. When ``cache`` is omitted, iiko is called as before.
    """
    body = await _load_menus_list(client, token, settings, cache)
    return _read_external_menus(body, token, settings)


async def fetch_service_menu(
    client: httpx.AsyncClient,
    token: str,
    settings: Settings,
    service_id: str,
    cache: IikoCache | None = None,
) -> MenuSource | None:
    """Return one MenuV3 object and the stop-list, or None when the id is unknown.

    ``POST /api/1/organizations`` is sent with ``returnAdditionalInfo`` true.
    ``POST /api/2/menu`` (no body) and ``POST /api/1/terminal_groups`` run
    together. Then ``POST /api/menu/v3/by_id`` and ``POST /api/1/stop_lists``
    run together. The menu body receives ``externalMenuId``, ``organizationId``,
    and ``priceCategoryId`` when a category is configured or when the menu list
    contains exactly one. Stop-list rows are parsed from the current raw
    stop-list payload. A non-200 response becomes ``IikoError`` with that
    status. A 401 is not retried. When ``cache`` is omitted, iiko is called
    as before.
    """
    organization_id, listed, price_category_id, terminal_group_id = await _load_menu_context(
        client,
        token,
        settings,
        cache,
    )
    if all(item.id != service_id for item in listed):
        return None
    menu, stop_items = await asyncio.gather(
        _load_menu_payload(
            client,
            token,
            settings,
            cache,
            service_id,
            organization_id,
            price_category_id,
        ),
        _read_stop_items(
            client,
            token,
            settings,
            organization_id,
            terminal_group_id,
            cache,
        ),
    )
    return MenuSource(menu=menu, stop_items=stop_items)


async def fetch_menus(
    client: httpx.AsyncClient,
    token: str,
    settings: Settings,
    service_ids: list[str] | None = None,
    cache: IikoCache | None = None,
) -> MenusSource:
    """Return MenuV3 documents and the shared stop-list.

    ``service_ids`` None loads every external menu. Otherwise only the ids
    that are in the iiko list are requested. Unknown ids are omitted from
    ``menus`` and stay out of ``known_ids``. Duplicate ids are loaded once.
    When ``cache`` is omitted, iiko is called as before.
    """
    organization_id, listed, price_category_id, terminal_group_id = await _load_menu_context(
        client,
        token,
        settings,
        cache,
    )
    known_ids = frozenset(item.id for item in listed)
    if service_ids is None:
        wanted = [item.id for item in listed]
    else:
        wanted = []
        seen: set[str] = set()
        for service_id in service_ids:
            if service_id in seen or service_id not in known_ids:
                continue
            seen.add(service_id)
            wanted.append(service_id)
    stop_task = _read_stop_items(
        client,
        token,
        settings,
        organization_id,
        terminal_group_id,
        cache,
    )
    if not wanted:
        stop_items = await stop_task
        return MenusSource(menus={}, known_ids=known_ids, stop_items=stop_items)
    loaded = await asyncio.gather(
        stop_task,
        *[
            _load_menu_payload(
                client,
                token,
                settings,
                cache,
                service_id,
                organization_id,
                price_category_id,
            )
            for service_id in wanted
        ],
    )
    stop_items = loaded[0]
    menus = {service_id: payload for service_id, payload in zip(wanted, loaded[1:], strict=True)}
    return MenusSource(menus=menus, known_ids=known_ids, stop_items=stop_items)


async def fetch_all_menus(
    client: httpx.AsyncClient,
    token: str,
    settings: Settings,
    cache: IikoCache | None = None,
) -> list[dict[str, Any]]:
    """Return every MenuV3 document, in the order of ``POST /api/2/menu``.

    The stop-list is not requested. Delivery pricing uses this list.
    When ``cache`` is omitted, iiko is called as before.
    """
    organizations = await _load_organizations(client, token, settings, cache)
    organization_id = _select_organization(organizations, token, settings)
    menus = await _load_menus_list(client, token, settings, cache)
    listed = _read_external_menus(menus, token, settings)
    price_category_id = _select_price_category(menus, token, settings)
    if not listed:
        return []
    loaded = await asyncio.gather(
        *[
            _load_menu_payload(
                client,
                token,
                settings,
                cache,
                item.id,
                organization_id,
                price_category_id,
            )
            for item in listed
        ]
    )
    return list(loaded)


def _stop_list_body(organization_id: str, terminal_group_id: str) -> dict[str, Any]:
    """Body of ``POST /api/1/stop_lists`` for one group, with sizes."""
    return {
        "organizationIds": [organization_id],
        "terminalGroupsIds": [terminal_group_id],
        "returnSize": True,
    }


async def _read_stop_items(
    client: httpx.AsyncClient,
    token: str,
    settings: Settings,
    organization_id: str,
    terminal_group_id: str,
    cache: IikoCache | None = None,
) -> list[dict[str, Any]]:
    body = await _load_stop_list_payload(
        client,
        token,
        settings,
        cache,
        organization_id,
        terminal_group_id,
    )
    return _stop_items(body, organization_id, terminal_group_id, token, settings)


async def fetch_stop_list(
    client: httpx.AsyncClient,
    token: str,
    settings: Settings,
    cache: IikoCache | None = None,
) -> list[dict[str, Any]]:
    """Return stop-list rows for the selected terminal group.

    Calls ``POST /api/1/organizations``, ``POST /api/1/terminal_groups``, and
    ``POST /api/1/stop_lists``. The menu is not requested. The stop-list body
    is the same one the menu loaders use: the selected organization, the
    selected terminal group, and ``returnSize`` true. Rows are parsed from
    the current raw stop-list payload. A non-200 response becomes
    ``IikoError`` with that status. An invalid body becomes ``IikoError``
    with status 502. A 401 is not retried. When ``cache`` is omitted, iiko
    is called as before.
    """
    organizations = await _load_organizations(client, token, settings, cache)
    organization_id = _select_organization(organizations, token, settings)
    terminal_groups = await _load_terminal_groups(
        client,
        token,
        settings,
        cache,
        organization_id,
    )
    terminal_group_id = _select_terminal_group(
        terminal_groups,
        organization_id,
        token,
        settings,
    )
    return await _read_stop_items(
        client,
        token,
        settings,
        organization_id,
        terminal_group_id,
        cache,
    )
