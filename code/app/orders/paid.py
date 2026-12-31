"""Online payment confirmed: recheck the cart, then create in iiko or refund.

The iiko paths are in the local snapshot
``docs/development/server/iiko/openapi/iiko-cloud-api.yaml``:

- Menu and stop-list after payment come from ``fetch_menus``. There is no
  separate live stop-list request on this path.
- ``POST /api/1/payment_types`` — ``paymentTypeKind`` of the configured type.
- ``POST /api/1/deliveries/create`` — ``payments`` is optional on create.
  A paid online order sends ``paymentTypeKind``, ``sum``, ``paymentTypeId``,
  and ``isProcessedExternally: true``. ``sum`` is the saved dishes total
  plus delivery, the same amount as the YooKassa payment. Empty delivery
  counts as zero. Items stay dishes only.

YooKassa ``GET /payments/{payment_id}`` is the source of payment status.
A succeeded payment that cannot be sold is refunded with ``POST /refunds``.
"""

from __future__ import annotations

import logging
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.iiko.auth import IikoAuth
from app.iiko.cache import KEY_ORGANIZATIONS, TTL_DICTIONARY_SECONDS, IikoCache
from app.iiko.catalog import _select_organization, fetch_menus
from app.iiko.errors import IikoError
from app.iiko.transport import correlation_id, post
from app.me.addresses import AddressIn
from app.models import Order, OrderItem, Payment, SubmitState, User
from app.orders.create import (
    CreateOrder,
    OrderLineIn,
    _create_request,
    _money,
    _price_lines,
)
from app.place.hours import as_moscow
from app.place.schemas import DeliveryCheck
from app.place.service import load_delivery
from app.stop_list import StopQuery, check_stops
from app.yookassa import (
    YooKassaError,
    get_payment,
    metadata_order_id,
    payment_amount,
    payment_status,
    refund_payment,
)

_LOG = logging.getLogger(__name__)
_CREATE = "/api/1/deliveries/create"
_ORGANIZATIONS = "/api/1/organizations"
_ORGANIZATIONS_BODY: dict[str, object] = {"returnAdditionalInfo": True}
_PAYMENT_TYPES = "/api/1/payment_types"
_CANCELLED = "Отменён"
_CENTS = Decimal("0.01")


class _SavedAddress:
    """Address copy stored on the order."""

    def __init__(self, order: Order) -> None:
        self.street = order.street or ""
        self.house = order.house or ""
        self.apartment = order.apartment or ""
        self.entrance = order.entrance or ""
        self.floor = order.floor or ""
        self.intercom = order.intercom or ""
        self.latitude = order.latitude if order.latitude is not None else 0.0
        self.longitude = order.longitude if order.longitude is not None else 0.0
        self.title = order.title or ""


async def confirm_from_payment_id(
    session: AsyncSession,
    *,
    settings: Settings,
    iiko_client: httpx.AsyncClient,
    yookassa_client: httpx.AsyncClient,
    auth: IikoAuth,
    payment_id: str,
    cache: IikoCache | None = None,
) -> None:
    """GET the payment, then fulfill, refund, or cancel from that status."""
    payload = await get_payment(yookassa_client, settings, payment_id)
    status = payment_status(payload)
    order = await _order_for_payment(session, payment_id, payload)
    if order is None:
        return
    if status == "succeeded":
        await fulfill_paid_order(
            session,
            order,
            settings=settings,
            iiko_client=iiko_client,
            yookassa_client=yookassa_client,
            auth=auth,
            cache=cache,
        )
        return
    if status == "canceled" and _awaiting_payment(order):
        _cancel_unpaid(order)
        await session.commit()


async def fulfill_paid_order(
    session: AsyncSession,
    order: Order,
    *,
    settings: Settings,
    iiko_client: httpx.AsyncClient,
    yookassa_client: httpx.AsyncClient,
    auth: IikoAuth,
    cache: IikoCache | None = None,
) -> None:
    """After ``succeeded``: recheck, then create in iiko or refund.

    A late webhook after the timer already created the order does nothing.
    A succeeded payment on an order cancelled because the timer GET showed
    no payment is refunded and is not created in iiko.
    """
    refresh = getattr(session, "refresh", None)
    if refresh is not None:
        await refresh(order)
    if order.payment != Payment.ONLINE:
        return
    if order.correlation_id:
        return
    if order.submit_state == SubmitState.ACCEPTED:
        return
    if order.submit_state == SubmitState.CANCELLED or order.guest_status == _CANCELLED:
        await refund_paid_order(
            session,
            order,
            settings=settings,
            yookassa_client=yookassa_client,
        )
        return
    if order.submit_state != SubmitState.PENDING:
        return

    try:
        available = await _still_available(
            session,
            order,
            settings,
            iiko_client,
            auth,
            cache,
        )
    except IikoError:
        _LOG.exception("online recheck failed for order %s", order.id)
        return
    if not available:
        await refund_paid_order(
            session,
            order,
            settings=settings,
            yookassa_client=yookassa_client,
        )
        return
    try:
        correlation = await _create_paid(
            session,
            order,
            settings,
            iiko_client,
            auth,
            cache,
        )
    except IikoError:
        _LOG.exception("online deliveries/create failed for order %s", order.id)
        await refund_paid_order(
            session,
            order,
            settings=settings,
            yookassa_client=yookassa_client,
        )
        return
    order.correlation_id = correlation
    order.submit_state = SubmitState.PENDING
    await session.commit()


async def refund_paid_order(
    session: AsyncSession,
    order: Order,
    *,
    settings: Settings,
    yookassa_client: httpx.AsyncClient,
) -> None:
    """Full refund, then «Отменён». A recorded refund is not sent again."""
    if order.refunded:
        _cancel_unpaid(order)
        await session.commit()
        return
    payment_id = order.yookassa_payment_id
    if not payment_id:
        _cancel_unpaid(order)
        await session.commit()
        return
    try:
        await refund_payment(
            yookassa_client,
            settings,
            payment_id=payment_id,
            amount=payment_amount(order.dishes_total, order.delivery_fee),
            order_id=order.id,
        )
    except YooKassaError:
        _LOG.exception("yookassa refund failed for order %s", order.id)
        return
    order.refunded = True
    _cancel_unpaid(order)
    await session.commit()


async def refund_if_iiko_failed(
    session: AsyncSession,
    order: Order,
    *,
    settings: Settings,
    yookassa_client: httpx.AsyncClient,
) -> None:
    """Paid online order whose iiko creation failed: refund and cancel."""
    if order.payment != Payment.ONLINE:
        return
    await refund_paid_order(
        session,
        order,
        settings=settings,
        yookassa_client=yookassa_client,
    )


async def _load_organizations(
    client: httpx.AsyncClient,
    token: str,
    settings: Settings,
    cache: IikoCache | None,
) -> dict[str, Any]:
    """Raw organizations payload. Cached when ``cache`` is set."""

    async def loader() -> dict[str, Any]:
        return await post(client, token, settings, _ORGANIZATIONS, _ORGANIZATIONS_BODY)

    if cache is None:
        return await loader()
    return await cache.get_or_load(KEY_ORGANIZATIONS, TTL_DICTIONARY_SECONDS, loader)


async def _organization_id(
    client: httpx.AsyncClient,
    token: str,
    settings: Settings,
    cache: IikoCache | None = None,
) -> str:
    organizations = await _load_organizations(client, token, settings, cache)
    return _select_organization(organizations, token, settings)


def _awaiting_payment(order: Order) -> bool:
    return (
        order.payment == Payment.ONLINE
        and order.submit_state == SubmitState.PENDING
        and not order.correlation_id
    )


def _cancel_unpaid(order: Order) -> None:
    order.submit_state = SubmitState.CANCELLED
    order.guest_status = _CANCELLED


async def _order_for_payment(
    session: AsyncSession,
    payment_id: str,
    payload: dict[str, Any],
) -> Order | None:
    found = await session.scalar(select(Order).where(Order.yookassa_payment_id == payment_id))
    if found is not None:
        return found
    order_id = metadata_order_id(payload)
    if order_id is None:
        return None
    return await session.get(Order, order_id)


async def _still_available(
    session: AsyncSession,
    order: Order,
    settings: Settings,
    client: httpx.AsyncClient,
    auth: IikoAuth,
    cache: IikoCache | None = None,
) -> bool:
    items = await _items(session, order.id)

    async def load(iiko_client: httpx.AsyncClient, token: str, iiko_settings: Settings) -> bool:
        source = await fetch_menus(
            iiko_client,
            token,
            iiko_settings,
            [item.service_id for item in items],
            cache=cache,
        )
        queries = [StopQuery(product_id=item.product_id, size_id=item.size_id) for item in items]
        if queries and any(match.stopped for match in check_stops(queries, source.stop_items).items):
            return False
        lines = [
            OrderLineIn(
                service_id=item.service_id,
                product_id=item.product_id,
                size_id=item.size_id,
                quantity=item.quantity,
            )
            for item in items
        ]
        priced = _price_lines(source.menus, source.known_ids, lines)
        if not isinstance(priced, tuple):
            return False
        current_dishes = sum((line.unit_price * line.quantity for line in priced), Decimal("0.00"))
        if current_dishes.quantize(_CENTS) != order.dishes_total.quantize(_CENTS):
            return False
        saved = {(item.service_id, item.product_id, item.size_id): item.unit_price for item in items}
        for line in priced:
            previous = saved.get((line.service_id, line.product_id, line.size_id))
            if previous is None or previous.quantize(_CENTS) != line.unit_price.quantize(_CENTS):
                return False
        if order.fulfillment != "delivery":
            return True
        if order.latitude is None or order.longitude is None:
            return False
        quote = await load_delivery(
            iiko_client,
            token,
            iiko_settings,
            DeliveryCheck(
                latitude=order.latitude,
                longitude=order.longitude,
                dishes_total=float(order.dishes_total),
                time=_checkout_time(order.complete_before),
            ),
            cache=cache,
        )
        if not quote.in_zone:
            return False
        current_fee = None if quote.delivery_fee is None else _money(quote.delivery_fee)
        saved_fee = order.delivery_fee
        if current_fee is None and saved_fee is None:
            return True
        if current_fee is None or saved_fee is None:
            return False
        return current_fee.quantize(_CENTS) == saved_fee.quantize(_CENTS)

    from app.main import _load_iiko

    return await _load_iiko(auth, client, settings, load, "order request failed")


async def _create_paid(
    session: AsyncSession,
    order: Order,
    settings: Settings,
    client: httpx.AsyncClient,
    auth: IikoAuth,
    cache: IikoCache | None = None,
) -> str:
    user = await session.get(User, order.user_id)
    if user is None:
        raise IikoError("order guest is missing", status=502)
    items = await _items(session, order.id)
    type_id = str(getattr(settings, "IIKO_ONLINE_PAYMENT_TYPE_ID", "") or "").strip()
    if not type_id:
        raise IikoError("online payment type is not configured", status=502)

    async def load(iiko_client: httpx.AsyncClient, token: str, iiko_settings: Settings) -> str:
        organization_id = await _organization_id(iiko_client, token, iiko_settings, cache)
        kind = await _payment_kind(iiko_client, token, iiko_settings, organization_id, type_id)
        body = _paid_create_body(organization_id, order, user, items, kind, type_id)
        created = await post(iiko_client, token, iiko_settings, _CREATE, body)
        found = correlation_id(created, token, iiko_settings)
        if found is None:
            raise IikoError(f"iiko response from {_CREATE} is invalid", status=502)
        return found

    from app.main import _load_iiko

    return await _load_iiko(auth, client, settings, load, "order request failed")


async def _payment_kind(
    client: httpx.AsyncClient,
    token: str,
    settings: Settings,
    organization_id: str,
    type_id: str,
) -> str:
    body = await post(
        client,
        token,
        settings,
        _PAYMENT_TYPES,
        {"organizationIds": [organization_id]},
    )
    rows = body.get("paymentTypes")
    if not isinstance(rows, list):
        raise IikoError(f"iiko response from {_PAYMENT_TYPES} is invalid", status=502)
    for row in rows:
        if not isinstance(row, dict) or row.get("id") != type_id:
            continue
        kind = row.get("paymentTypeKind")
        if isinstance(kind, str) and kind.strip():
            return kind
        break
    raise IikoError("online payment type is missing", status=502)


def _paid_create_body(
    organization_id: str,
    order: Order,
    user: User,
    items: list[OrderItem],
    kind: str,
    type_id: str,
) -> dict[str, object]:
    lines = tuple(
        _PaidLine(item)
        for item in items
    )
    address = _SavedAddress(order) if order.fulfillment == "delivery" else None
    checkout = CreateOrder(
        payment="online",
        fulfillment=order.fulfillment,
        address=None
        if address is None
        else AddressIn(
            title=address.title,
            street=address.street,
            house=address.house,
            apartment=address.apartment,
            entrance=address.entrance,
            floor=address.floor,
            intercom=address.intercom,
            latitude=address.latitude,
            longitude=address.longitude,
        ),
        items=[
            OrderLineIn(
                service_id=item.service_id,
                product_id=item.product_id,
                size_id=item.size_id,
                quantity=item.quantity,
            )
            for item in items
        ],
        comment=order.comment,
        time=_checkout_time(order.complete_before),
    )
    request = _create_request(
        organization_id,
        order.id,
        user,
        checkout,
        checkout.address,
        lines,  # type: ignore[arg-type]
    )
    order_body = request["order"]
    assert isinstance(order_body, dict)
    amount = payment_amount(order.dishes_total, order.delivery_fee)
    order_body["payments"] = [
        {
            "paymentTypeKind": kind,
            "sum": float(amount),
            "paymentTypeId": type_id,
            "isProcessedExternally": True,
        }
    ]
    return request


class _PaidLine:
    def __init__(self, item: OrderItem) -> None:
        self.service_id = item.service_id
        self.product_id = item.product_id
        self.size_id = item.size_id
        self.name = item.name
        self.quantity = item.quantity
        self.unit_price = item.unit_price
        self.price = float(item.unit_price)


def _checkout_time(complete_before: datetime | None) -> str:
    if complete_before is None:
        return "asap"
    local = as_moscow(complete_before)
    return local.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


async def _items(session: AsyncSession, order_id: UUID) -> list[OrderItem]:
    found = await session.scalars(
        select(OrderItem).where(OrderItem.order_id == order_id).order_by(OrderItem.id)
    )
    return list(found.all())
