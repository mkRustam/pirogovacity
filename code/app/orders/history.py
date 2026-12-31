"""Guest order history. Included at ``GET /me/orders``.

The archive read is ``POST /api/1/deliveries/history/by_delivery_date_and_phone``
from ``docs/development/server/iiko/openapi/iiko-cloud-api.yaml``.
``OrdersHistoryByDeliveryDateAndPhoneRequest`` requires ``phone``,
``organizationIds``, and ``rowsCount``. Order details are stored for 90 days,
and ``rowsCount`` is at most 200.

``organizationIds`` comes from the organizations payload:
``POST /api/1/organizations`` with ``returnAdditionalInfo`` true, then
``_select_organization``. When a cache is attached, that payload is reused.
The phone is the current guest's phone. Each row's label starts from
``guest_status``. A local
online order keeps «Оплачен» while iiko is still ``Unconfirmed``,
``WaitCooking``, or ``ReadyForCooking``. A cancelled online order that
never reached iiko is added from the local database. A local
``submit_state=failed`` order is added the same way and labelled
«Отменён». There is no repeat
endpoint: the client builds a cart and calls ``POST /me/orders``.

``app.main._load_iiko`` is imported inside the handler. ``app.main`` imports
this router, so that import must not run when this module loads.
"""

from datetime import datetime, timedelta
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.deps import get_current_user, get_session
from app.iiko.cache import (
    KEY_ORGANIZATIONS,
    STATE_ATTR,
    TTL_DICTIONARY_SECONDS,
    IikoCache,
)
from app.iiko.errors import IikoError
from app.models import Order, OrderItem, Payment, SubmitState, User
from app.orders.status import guest_status, online_guest_status
from app.place.hours import MOSCOW, as_moscow, moscow_now

router = APIRouter(prefix="/me/orders", tags=["orders"])

_HISTORY = "/api/1/deliveries/history/by_delivery_date_and_phone"
_ORGANIZATIONS = "/api/1/organizations"
_ORGANIZATIONS_BODY: dict[str, object] = {"returnAdditionalInfo": True}
_ARCHIVE_DAYS = 90
_ROW_LIMIT = 200
_PAY_WINDOW = timedelta(minutes=15)
_CANCELLED = "Отменён"
_STAMP = "%Y-%m-%d %H:%M:%S.%f"
_FULFILLMENT = {
    "DeliveryByClient": "pickup",
    "DeliveryByCourier": "delivery",
}
_NETWORK_ERROR_PREFIX = "iiko network error calling "


class HistoryLine(BaseModel):
    """One dish on a past order."""

    product_id: str
    size_id: str | None = None
    name: str
    quantity: int
    price: float
    service_id: str | None = None
    image_url: str | None = None


class HistoryAddress(BaseModel):
    """Address copied onto a delivery order."""

    title: str | None
    street: str | None
    house: str | None
    apartment: str | None
    entrance: str | None
    floor: str | None
    intercom: str | None
    latitude: float | None
    longitude: float | None


class HistoryOrder(BaseModel):
    """One archived order for the history card."""

    id: UUID
    status: str
    fulfillment: str
    sum: float
    created_at: str
    items: list[HistoryLine]
    number: int | None = None
    address: HistoryAddress | None = None


class OrderHistory(BaseModel):
    """At most 200 orders from the last 90 days."""

    orders: list[HistoryOrder]


def _stamp(moment: datetime) -> str:
    """``yyyy-MM-dd HH:mm:ss.fff`` in Europe/Moscow, the terminal clock."""
    local = as_moscow(moment)
    millis = local.microsecond // 1000
    return local.strftime("%Y-%m-%d %H:%M:%S.") + f"{millis:03d}"


def _history_request(phone: str, organization_id: str, moment: datetime) -> dict[str, Any]:
    """Body of the history call. The window is 90 days and not longer."""
    end = as_moscow(moment)
    start = end - timedelta(days=_ARCHIVE_DAYS)
    return {
        "phone": phone,
        "organizationIds": [organization_id],
        "rowsCount": _ROW_LIMIT,
        "deliveryDateFrom": _stamp(start),
        "deliveryDateTo": _stamp(end),
    }


def _invalid(body: dict[str, Any], token: str, settings: Any) -> IikoError:
    from app.iiko.transport import correlation_id

    return IikoError(
        f"iiko response from {_HISTORY} is invalid",
        status=502,
        correlation_id=correlation_id(body, token, settings),
    )


def _text(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    return value


def _optional_text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _coord(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _street_name(value: object) -> str | None:
    if isinstance(value, str):
        return _optional_text(value)
    if isinstance(value, dict):
        return _optional_text(value.get("name"))
    return None


def _local_address(order: Order) -> HistoryAddress | None:
    if order.fulfillment != "delivery":
        return None
    return HistoryAddress(
        title=order.title,
        street=order.street,
        house=order.house,
        apartment=order.apartment,
        entrance=order.entrance,
        floor=order.floor,
        intercom=order.intercom,
        latitude=order.latitude,
        longitude=order.longitude,
    )


def _iiko_address(
    order: dict[str, Any],
    fulfillment: str,
    body: dict[str, Any],
    token: str,
    settings: Any,
) -> HistoryAddress | None:
    """Delivery address from iiko. Pickup has no guest address on the order."""
    if fulfillment != "delivery":
        return None
    point = order.get("deliveryPoint")
    if point is None:
        return None
    if not isinstance(point, dict):
        raise _invalid(body, token, settings)
    street = house = apartment = entrance = floor = intercom = None
    latitude = longitude = None
    raw_address = point.get("address")
    if raw_address is not None:
        if not isinstance(raw_address, dict):
            raise _invalid(body, token, settings)
        street = _street_name(raw_address.get("street"))
        if street is None:
            street = _optional_text(raw_address.get("line1"))
        house = _optional_text(raw_address.get("house"))
        apartment = _optional_text(raw_address.get("flat"))
        entrance = _optional_text(raw_address.get("entrance"))
        floor = _optional_text(raw_address.get("floor"))
        intercom = _optional_text(raw_address.get("doorphone"))
    raw_coords = point.get("coordinates")
    if raw_coords is not None:
        if not isinstance(raw_coords, dict):
            raise _invalid(body, token, settings)
        latitude = _coord(raw_coords.get("latitude"))
        longitude = _coord(raw_coords.get("longitude"))
    return HistoryAddress(
        title=None,
        street=street,
        house=house,
        apartment=apartment,
        entrance=entrance,
        floor=floor,
        intercom=intercom,
        latitude=latitude,
        longitude=longitude,
    )


def _number(value: object) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _product_line(
    item: dict[str, Any],
    body: dict[str, Any],
    token: str,
    settings: Any,
) -> HistoryLine:
    product = item.get("product")
    if not isinstance(product, dict):
        raise _invalid(body, token, settings)
    product_id = _text(product.get("id"))
    name = product.get("name")
    price = _number(item.get("price"))
    amount = _number(item.get("amount"))
    if product_id is None or not isinstance(name, str) or price is None or amount is None:
        raise _invalid(body, token, settings)
    if amount <= 0 or not float(amount).is_integer():
        raise _invalid(body, token, settings)
    size_id = None
    size = item.get("size")
    if size is not None:
        if not isinstance(size, dict):
            raise _invalid(body, token, settings)
        size_id = _text(size.get("id"))
        if size_id is None:
            raise _invalid(body, token, settings)
    return HistoryLine(
        product_id=product_id,
        size_id=size_id,
        name=name,
        quantity=int(amount),
        price=float(price),
    )


def _lines(
    items: object,
    body: dict[str, Any],
    token: str,
    settings: Any,
) -> list[HistoryLine]:
    """Product lines only. A deleted line or a service line is not a dish."""
    if not isinstance(items, list):
        raise _invalid(body, token, settings)
    lines: list[HistoryLine] = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("type"), str):
            raise _invalid(body, token, settings)
        if item.get("deleted") is not None or item.get("type") != "Product":
            continue
        lines.append(_product_line(item, body, token, settings))
    return lines


def _fulfillment(order: dict[str, Any], body: dict[str, Any], token: str, settings: Any) -> str:
    order_type = order.get("orderType")
    if not isinstance(order_type, dict):
        raise _invalid(body, token, settings)
    fulfillment = _FULFILLMENT.get(order_type.get("orderServiceType"))
    if fulfillment is None:
        raise _invalid(body, token, settings)
    return fulfillment


def _one_order(
    info: object,
    body: dict[str, Any],
    token: str,
    settings: Any,
) -> tuple[HistoryOrder, str] | None:
    """Map one ``OrderInfo``. An order that is not filled in yet is omitted."""
    if not isinstance(info, dict):
        raise _invalid(body, token, settings)
    order = info.get("order")
    if order is None:
        return None
    if not isinstance(order, dict):
        raise _invalid(body, token, settings)
    raw_id = info.get("id")
    try:
        order_id = UUID(str(raw_id))
    except (TypeError, ValueError):
        raise _invalid(body, token, settings) from None
    status = order.get("status")
    total = _number(order.get("sum"))
    created_at = _text(order.get("whenCreated"))
    number = order.get("number")
    if (
        not isinstance(status, str)
        or total is None
        or created_at is None
        or isinstance(number, bool)
        or not isinstance(number, int)
    ):
        raise _invalid(body, token, settings)
    fulfillment = _fulfillment(order, body, token, settings)
    try:
        label = guest_status(status, fulfillment)
    except ValueError:
        raise _invalid(body, token, settings) from None
    return (
        HistoryOrder(
            id=order_id,
            status=label,
            fulfillment=fulfillment,
            sum=float(total),
            created_at=created_at,
            items=_lines(order.get("items"), body, token, settings),
            number=number,
            address=_iiko_address(order, fulfillment, body, token, settings),
        ),
        status,
    )


def _orders(body: dict[str, Any], token: str, settings: Any) -> list[tuple[HistoryOrder, str]]:
    """Flatten ``ordersByOrganizations``. The 200-row cap is applied after the merge."""
    groups = body.get("ordersByOrganizations")
    revision = body.get("maxRevision")
    if (
        not isinstance(groups, list)
        or not _text(body.get("correlationId"))
        or isinstance(revision, bool)
        or not isinstance(revision, int)
    ):
        raise _invalid(body, token, settings)
    rows: list[tuple[HistoryOrder, str]] = []
    for group in groups:
        if not isinstance(group, dict) or not isinstance(group.get("orders"), list):
            raise _invalid(body, token, settings)
        for info in group["orders"]:
            mapped = _one_order(info, body, token, settings)
            if mapped is None:
                continue
            rows.append(mapped)
    return rows


def _with_local_lines(lines: list[HistoryLine], items: list[OrderItem]) -> list[HistoryLine]:
    """Copy ``service_id`` and ``image_url`` from the checkout snapshot."""
    saved = {(item.product_id, item.size_id): item for item in items}
    filled: list[HistoryLine] = []
    for line in lines:
        local = saved.get((line.product_id, line.size_id))
        if local is None:
            filled.append(line)
            continue
        filled.append(
            line.model_copy(update={"service_id": local.service_id, "image_url": local.image_url})
        )
    return filled


async def _with_local(
    session: AsyncSession,
    user_id: UUID,
    row: HistoryOrder,
    iiko_status: str,
) -> HistoryOrder:
    """Fill local photo, menu, and address. Keep «Оплачен» while iiko is early."""
    local = await session.get(Order, row.id)
    if local is None or local.user_id != user_id:
        return row
    items = await _local_order_items(session, row.id)
    update: dict[str, Any] = {
        "address": _local_address(local),
        "items": _with_local_lines(row.items, items),
    }
    if local.payment == Payment.ONLINE:
        update["status"] = online_guest_status(iiko_status, row.fulfillment)
    return row.model_copy(update=update)


def _created_moment(stamp: str) -> datetime:
    """Parse a history ``created_at`` stamp as Europe/Moscow."""
    return datetime.strptime(stamp, _STAMP).replace(tzinfo=MOSCOW)


def _empty_correlation(value: str | None) -> bool:
    return value is None or value == ""


def _unpaid_inside_window(order: Order, moment: datetime) -> bool:
    """True when the guest can still pay. Such a row stays out of history."""
    if order.guest_status == _CANCELLED:
        return False
    created = as_moscow(order.created_at)
    return created > as_moscow(moment) - _PAY_WINDOW


def _in_archive_window(created_at: datetime, moment: datetime) -> bool:
    created = as_moscow(created_at)
    end = as_moscow(moment)
    start = end - timedelta(days=_ARCHIVE_DAYS)
    return start <= created <= end


def _local_sum(order: Order) -> float:
    extra = order.delivery_fee if order.delivery_fee is not None else 0
    return float(order.dishes_total + extra)


async def _local_order_items(session: AsyncSession, order_id: UUID) -> list[OrderItem]:
    found = await session.scalars(
        select(OrderItem).where(OrderItem.order_id == order_id).order_by(OrderItem.id)
    )
    return list(found.all())


async def _local_items(session: AsyncSession, order_id: UUID) -> list[HistoryLine]:
    return [
        HistoryLine(
            product_id=item.product_id,
            size_id=item.size_id,
            name=item.name,
            quantity=item.quantity,
            price=float(item.unit_price),
            service_id=item.service_id,
            image_url=item.image_url,
        )
        for item in await _local_order_items(session, order_id)
    ]


async def _local_cancelled(
    session: AsyncSession,
    user_id: UUID,
    moment: datetime,
    seen: set[UUID],
) -> list[HistoryOrder]:
    """Cancelled online orders iiko never stored, and local failed creates."""
    found = await session.scalars(
        select(Order).where(
            Order.user_id == user_id,
            or_(
                and_(
                    Order.payment == Payment.ONLINE,
                    Order.guest_status == _CANCELLED,
                    or_(Order.correlation_id.is_(None), Order.correlation_id == ""),
                ),
                Order.submit_state == SubmitState.FAILED,
            ),
        )
    )
    rows: list[HistoryOrder] = []
    for order in found.all():
        if order.id in seen:
            continue
        if order.user_id != user_id:
            continue
        failed = order.submit_state == SubmitState.FAILED
        cancelled_online = (
            order.payment == Payment.ONLINE
            and order.guest_status == _CANCELLED
            and _empty_correlation(order.correlation_id)
        )
        if not failed and not cancelled_online:
            continue
        if not failed and _unpaid_inside_window(order, moment):
            continue
        if not _in_archive_window(order.created_at, moment):
            continue
        rows.append(
            HistoryOrder(
                id=order.id,
                status=_CANCELLED,
                fulfillment=order.fulfillment,
                sum=_local_sum(order),
                created_at=_stamp(order.created_at),
                items=await _local_items(session, order.id),
                number=None,
                address=_local_address(order),
            )
        )
        seen.add(order.id)
    return rows


def _newest_first(rows: list[HistoryOrder]) -> list[HistoryOrder]:
    """Newest ``created_at`` first. Equal stamps keep the earlier row first."""
    indexed = list(enumerate(rows))
    indexed.sort(key=lambda pair: (_created_moment(pair[1].created_at), -pair[0]), reverse=True)
    return [row for _index, row in indexed[:_ROW_LIMIT]]


def _app_cache(request: Request) -> IikoCache | None:
    cache = getattr(request.app.state, STATE_ATTR, None)
    if isinstance(cache, IikoCache):
        return cache
    return None


def _is_network_error(exc: IikoError) -> bool:
    return exc.status == 502 and exc.message.startswith(_NETWORK_ERROR_PREFIX)


async def _post_read(
    client: Any,
    token: str,
    settings: Any,
    path: str,
    body: dict[str, Any] | None,
) -> dict[str, Any]:
    """POST a history read. One network failure is retried once."""
    from app.iiko.transport import post

    try:
        return await post(client, token, settings, path, body)
    except IikoError as exc:
        if not _is_network_error(exc):
            raise
        return await post(client, token, settings, path, body)


async def _load_organizations(
    client: Any,
    token: str,
    settings: Any,
    cache: IikoCache | None,
) -> dict[str, Any]:
    """Raw organizations payload. Cached when ``cache`` is set."""

    async def loader() -> dict[str, Any]:
        return await _post_read(
            client, token, settings, _ORGANIZATIONS, _ORGANIZATIONS_BODY
        )

    if cache is None:
        return await loader()
    return await cache.get_or_load(KEY_ORGANIZATIONS, TTL_DICTIONARY_SECONDS, loader)


async def _history(
    client: Any,
    token: str,
    settings: Any,
    phone: str,
    session: AsyncSession,
    user_id: UUID,
    cache: IikoCache | None = None,
) -> OrderHistory:
    """Resolve the place, then read this phone's archive and local cancels."""
    from app.iiko.catalog import _select_organization

    moment = moscow_now()
    organizations = await _load_organizations(client, token, settings, cache)
    organization_id = _select_organization(organizations, token, settings)
    payload = await _post_read(
        client,
        token,
        settings,
        _HISTORY,
        _history_request(phone, organization_id, moment),
    )
    orders: list[HistoryOrder] = []
    seen: set[UUID] = set()
    for row, iiko_status in _orders(payload, token, settings):
        orders.append(await _with_local(session, user_id, row, iiko_status))
        seen.add(row.id)
    orders.extend(await _local_cancelled(session, user_id, moment, seen))
    return OrderHistory(orders=_newest_first(orders))


@router.get("", response_model=OrderHistory)
async def list_orders(
    request: Request,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> OrderHistory:
    """This guest's orders for the last 90 days, at most 200."""
    import httpx

    from app.config import Settings
    from app.iiko.auth import IikoAuth
    from app.main import _load_iiko

    settings: Settings = request.app.state.settings
    client: httpx.AsyncClient = request.app.state.http_client
    auth: IikoAuth = request.app.state.auth
    cache = _app_cache(request)

    async def load(iiko_client: httpx.AsyncClient, token: str, iiko_settings: Settings) -> OrderHistory:
        return await _history(
            iiko_client,
            token,
            iiko_settings,
            user.phone,
            session,
            user.id,
            cache,
        )

    return await _load_iiko(auth, client, settings, load, "order history request failed")
