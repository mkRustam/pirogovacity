"""Guest orders that are still open, and one guest order.

``GET /me/orders/active`` lists this guest's local unfinished orders,
including unpaid online rows that have not been cancelled. Failed and
cancelled rows stay out of that list. ``GET /me/orders/{order_id}``
reads one order.

Paths are in the local iikoCloud OpenAPI snapshot
``docs/development/server/iiko/openapi/iiko-cloud-api.yaml``:

- ``POST /api/1/organizations`` — requested with ``returnAdditionalInfo``
  true. ``organizationId`` is chosen with ``_select_organization``. It is
  not stored on the order. When a cache is attached, that payload is reused.
- ``POST /api/1/commands/status`` — ``GetCommandStatusRequest`` requires
  ``organizationId`` and ``correlationId``. ``state`` is ``InProgress``,
  ``Success``, or ``Error``.
- ``POST /api/1/deliveries/by_id`` — ``OrdersByIdRequest`` is sent with
  ``organizationId`` and ``orderIds``. The kitchen status is
  ``orders[].order.status`` when ``creationStatus`` is ``Success``.

While ``submit_state`` is ``pending`` and ``correlation_id`` is set, this
GET calls ``POST /api/1/commands/status`` once. ``Success`` stores
``accepted`` and the guest status «Принят», or «Оплачен» for an online
order. ``Error`` stores ``failed`` for pay-on-receipt. An online order
whose creation failed is refunded and cancelled. ``InProgress`` leaves
the row pending, so the next GET asks again. If iiko answers ``410``,
the ``correlationId`` is no longer stored: the same GET reads
``POST /api/1/deliveries/by_id`` and does not call ``commands/status``
again. ``creationStatus`` ``Success`` accepts the order and stores the
kitchen label. ``Error`` or ``Cancelled`` fails pay-on-receipt, or
refunds and cancels an online order. ``InProgress`` or a missing order
leaves the row pending. An accepted order reads
``POST /api/1/deliveries/by_id`` and stores ``iiko_status`` and the
label from ``guest_status``. Online orders keep «Оплачен» while the
kitchen status is still ``Unconfirmed``, ``WaitCooking``, or
``ReadyForCooking``. A failed or cancelled row is not sent to iiko again.
An online row without ``correlation_id`` is read locally.

``app.main._load_iiko`` is imported inside the handler. This module does
not call delivery history, ``deliveries/create``, loyalty, or
``add_payments``.
"""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.deps import get_current_user, get_session
from app.iiko.cache import (
    KEY_ORGANIZATIONS,
    STATE_ATTR,
    TTL_DICTIONARY_SECONDS,
    IikoCache,
)
from app.iiko.catalog import _select_organization
from app.iiko.errors import IikoError
from app.iiko.transport import post
from app.models import Order, OrderItem, Payment, SubmitState, User
from app.orders.status import CANCELLED, DONE, guest_status
from app.place.hours import as_moscow

router = APIRouter(prefix="/me/orders", tags=["orders"])

_ORGANIZATIONS = "/api/1/organizations"
_ORGANIZATIONS_BODY: dict[str, object] = {"returnAdditionalInfo": True}
_COMMAND = "/api/1/commands/status"
_BY_ID = "/api/1/deliveries/by_id"
_ACCEPTED = "Принят"
_PAID = "Оплачен"
_EARLY_KITCHEN = frozenset({"Unconfirmed", "WaitCooking", "ReadyForCooking"})
_MISSING = "order not found"
_CENTS = Decimal("0.01")
_COMMAND_STATES = frozenset({"InProgress", "Success", "Error"})
_CREATION_WITHOUT_STATUS = frozenset({"InProgress", "Error", "Cancelled"})
_CREATION_FAILED = frozenset({"Error", "Cancelled"})


class OrderLineView(BaseModel):
    """One saved line: the dish, how many, the price, and the photo at checkout."""

    service_id: str
    product_id: str
    size_id: str | None
    name: str
    quantity: int
    unit_price: str
    image_url: str | None


class OrderAddressView(BaseModel):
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


class ActiveOrderView(BaseModel):
    """Guest status, fulfillment, address, time, payment, lines, and the amount."""

    id: UUID
    guest_status: str | None
    fulfillment: str
    submit_state: str
    address: OrderAddressView | None
    time: str
    payment: str
    items: list[OrderLineView]
    dishes_total: str
    delivery_fee: str | None
    total: str


class CurrentOrderView(ActiveOrderView):
    """One unfinished order for the profile list."""

    created_at: str
    confirmation_url: str | None
    payment_expires_at: datetime | None


class CurrentOrderList(BaseModel):
    """This guest's unfinished local orders, newest first."""

    orders: list[CurrentOrderView]


def _money(value: Decimal) -> str:
    return format(value.quantize(_CENTS), "f")


def _time(complete_before: datetime | None) -> str:
    if complete_before is None:
        return "asap"
    local = as_moscow(complete_before)
    return local.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def _stamp(moment: datetime) -> str:
    """``yyyy-MM-dd HH:mm:ss.fff`` in Europe/Moscow, the terminal clock."""
    local = as_moscow(moment)
    millis = local.microsecond // 1000
    return local.strftime("%Y-%m-%d %H:%M:%S.") + f"{millis:03d}"


def _unfinished(order: Order) -> bool:
    """True when the order is not completed, cancelled, or failed."""
    if order.submit_state in (SubmitState.CANCELLED, SubmitState.FAILED):
        return False
    return order.guest_status not in (DONE, CANCELLED)


def _address(order: Order) -> OrderAddressView | None:
    if order.fulfillment != "delivery":
        return None
    return OrderAddressView(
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


def _invalid(path: str) -> IikoError:
    return IikoError(f"iiko response from {path} is invalid", status=502)


def _guest_label(order: Order) -> str | None:
    """Guest label. A failed iiko create uses the cancelled label."""
    if order.submit_state == SubmitState.FAILED:
        return CANCELLED
    return order.guest_status


def _view(order: Order, items: list[OrderItem]) -> ActiveOrderView:
    fee = order.delivery_fee
    extra = fee if fee is not None else Decimal("0.00")
    return ActiveOrderView(
        id=order.id,
        guest_status=_guest_label(order),
        fulfillment=order.fulfillment,
        submit_state=order.submit_state,
        address=_address(order),
        time=_time(order.complete_before),
        payment=order.payment,
        items=[
            OrderLineView(
                service_id=item.service_id,
                product_id=item.product_id,
                size_id=item.size_id,
                name=item.name,
                quantity=item.quantity,
                unit_price=_money(item.unit_price),
                image_url=item.image_url,
            )
            for item in items
        ],
        dishes_total=_money(order.dishes_total),
        delivery_fee=None if fee is None else _money(fee),
        total=_money(order.dishes_total + extra),
    )


def _current_view(order: Order, items: list[OrderItem]) -> CurrentOrderView:
    base = _view(order, items)
    return CurrentOrderView(
        **base.model_dump(),
        created_at=_stamp(order.created_at),
        confirmation_url=order.yookassa_confirmation_url,
        payment_expires_at=order.payment_expires_at,
    )


async def _items(session: AsyncSession, order_id: UUID) -> list[OrderItem]:
    found = await session.scalars(
        select(OrderItem).where(OrderItem.order_id == order_id).order_by(OrderItem.id)
    )
    return list(found.all())


def _app_cache(request: Request) -> IikoCache | None:
    cache = getattr(request.app.state, STATE_ATTR, None)
    if isinstance(cache, IikoCache):
        return cache
    return None


async def _load_organizations(
    client: Any,
    token: str,
    settings: Any,
    cache: IikoCache | None,
) -> dict[str, Any]:
    """Raw organizations payload. Cached when ``cache`` is set."""

    async def loader() -> dict[str, Any]:
        return await post(client, token, settings, _ORGANIZATIONS, _ORGANIZATIONS_BODY)

    if cache is None:
        return await loader()
    return await cache.get_or_load(KEY_ORGANIZATIONS, TTL_DICTIONARY_SECONDS, loader)


async def _organization_id(
    client: Any,
    token: str,
    settings: Any,
    cache: IikoCache | None = None,
) -> str:
    """Id of the place organization. Same choice as payment types."""
    body = await _load_organizations(client, token, settings, cache)
    return _select_organization(body, token, settings)


async def _command_state(
    client: Any,
    token: str,
    settings: Any,
    correlation_id: str,
    cache: IikoCache | None = None,
) -> str:
    """``state`` of ``POST /api/1/commands/status`` for this order's command."""
    organization_id = await _organization_id(client, token, settings, cache)
    body = await post(
        client,
        token,
        settings,
        _COMMAND,
        {"organizationId": organization_id, "correlationId": correlation_id},
    )
    state = body.get("state")
    if not isinstance(state, str) or state not in _COMMAND_STATES:
        raise _invalid(_COMMAND)
    return state


async def _matched_delivery(
    client: Any,
    token: str,
    settings: Any,
    order_id: UUID,
    cache: IikoCache | None = None,
) -> dict[str, Any] | None:
    """One ``orders[]`` row from ``POST /api/1/deliveries/by_id``, or None."""
    organization_id = await _organization_id(client, token, settings, cache)
    body = await post(
        client,
        token,
        settings,
        _BY_ID,
        {"organizationId": organization_id, "orderIds": [str(order_id)]},
    )
    orders = body.get("orders")
    if not isinstance(orders, list):
        raise _invalid(_BY_ID)
    wanted = str(order_id)
    matched: dict[str, Any] | None = None
    for item in orders:
        if not isinstance(item, dict):
            raise _invalid(_BY_ID)
        if item.get("id") == wanted:
            matched = item
            break
    return matched


def _kitchen_from_matched(matched: dict[str, Any]) -> str:
    """Kitchen status of a delivery whose ``creationStatus`` is ``Success``."""
    order = matched.get("order")
    if not isinstance(order, dict):
        raise _invalid(_BY_ID)
    status = order.get("status")
    if not isinstance(status, str) or not status:
        raise _invalid(_BY_ID)
    return status


async def _kitchen_status(
    client: Any,
    token: str,
    settings: Any,
    order_id: UUID,
    cache: IikoCache | None = None,
) -> str | None:
    """Delivery status from ``POST /api/1/deliveries/by_id``, or None if it is not ready."""
    matched = await _matched_delivery(client, token, settings, order_id, cache)
    if matched is None:
        return None
    creation = matched.get("creationStatus")
    if creation in _CREATION_WITHOUT_STATUS:
        return None
    if creation != "Success":
        raise _invalid(_BY_ID)
    return _kitchen_from_matched(matched)


async def _iiko(request: Request, load_iiko: Any, load: Any) -> Any:
    return await load_iiko(
        request.app.state.auth,
        request.app.state.http_client,
        request.app.state.settings,
        load,
        "order request failed",
    )


def _has_correlation(order: Order) -> bool:
    value = order.correlation_id
    return isinstance(value, str) and bool(value.strip())


def _reads_locally(order: Order) -> bool:
    """Cancelled, failed, and unpaid online rows never go to iiko."""
    if order.submit_state in (SubmitState.CANCELLED, SubmitState.FAILED):
        return True
    return order.payment == Payment.ONLINE and not _has_correlation(order)


def _correlation(order: Order) -> str:
    value = order.correlation_id
    if not isinstance(value, str) or not value.strip():
        raise IikoError("order has no correlation id", status=502)
    return value


async def _fail_creation(request: Request, session: AsyncSession, order: Order) -> None:
    """Pay-on-receipt becomes failed. A paid online order is refunded and cancelled."""
    if order.payment == Payment.ONLINE:
        from app.orders.paid import refund_if_iiko_failed

        await refund_if_iiko_failed(
            session,
            order,
            settings=request.app.state.settings,
            yookassa_client=request.app.state.yookassa_client,
        )
        return
    order.submit_state = SubmitState.FAILED
    order.guest_status = CANCELLED
    await session.commit()


def _store_kitchen(order: Order, status: str) -> None:
    """Write the iiko kitchen status and the guest label."""
    try:
        label = guest_status(status, order.fulfillment)
    except ValueError:
        raise _invalid(_BY_ID) from None
    if order.payment == Payment.ONLINE and status in _EARLY_KITCHEN:
        label = _PAID
    order.iiko_status = status
    order.guest_status = label


async def _recover_expired_command(
    request: Request,
    session: AsyncSession,
    order: Order,
    load_iiko: Any,
) -> None:
    """``commands/status`` returned 410. Read the delivery by order id."""
    cache = _app_cache(request)

    async def load(client: Any, token: str, settings: Any) -> dict[str, Any] | None:
        return await _matched_delivery(client, token, settings, order.id, cache)

    matched = await _iiko(request, load_iiko, load)
    if matched is None:
        return
    creation = matched.get("creationStatus")
    if creation == "InProgress":
        return
    if creation in _CREATION_FAILED:
        await _fail_creation(request, session, order)
        return
    if creation != "Success":
        raise _invalid(_BY_ID)
    order.submit_state = SubmitState.ACCEPTED
    _store_kitchen(order, _kitchen_from_matched(matched))
    await session.commit()


async def _settle(request: Request, session: AsyncSession, order: Order, load_iiko: Any) -> None:
    """One command-status call. Success accepts the order. Error fails it.

    ``410`` means the correlation id is gone. The delivery is then read by id.
    """
    correlation_id = _correlation(order)
    cache = _app_cache(request)

    async def load(client: Any, token: str, settings: Any) -> str:
        return await _command_state(client, token, settings, correlation_id, cache)

    try:
        state = await _iiko(request, load_iiko, load)
    except IikoError as exc:
        if exc.status != 410:
            raise
        await _recover_expired_command(request, session, order, load_iiko)
        return
    if state == "InProgress":
        return
    if state == "Success":
        order.submit_state = SubmitState.ACCEPTED
        order.guest_status = _PAID if order.payment == Payment.ONLINE else _ACCEPTED
        await session.commit()
        return
    await _fail_creation(request, session, order)


async def _refresh(request: Request, session: AsyncSession, order: Order, load_iiko: Any) -> None:
    """Read the kitchen status and store the guest label."""

    cache = _app_cache(request)

    async def load(client: Any, token: str, settings: Any) -> str | None:
        return await _kitchen_status(client, token, settings, order.id, cache)

    status = await _iiko(request, load_iiko, load)
    if status is None:
        return
    _store_kitchen(order, status)
    await session.commit()


async def _sync_order(request: Request, session: AsyncSession, order: Order, load_iiko: Any) -> None:
    """Bring one local row up to date the same way ``GET /me/orders/{id}`` does."""
    if _reads_locally(order):
        return
    if order.submit_state == SubmitState.PENDING and _has_correlation(order):
        await _settle(request, session, order, load_iiko)
    elif order.submit_state == SubmitState.ACCEPTED:
        await _refresh(request, session, order, load_iiko)


@router.get("/active", response_model=CurrentOrderList)
async def list_active_orders(
    request: Request,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> CurrentOrderList:
    """This guest's unfinished local orders, including unpaid online rows.

    Each row is refreshed the same way as ``GET /me/orders/{order_id}``.
    If iiko rejects that refresh, the stored row is still returned.
    """
    found = await session.scalars(
        select(Order).where(Order.user_id == user.id).order_by(Order.created_at.desc())
    )
    rows = list(found.all())
    from app.main import _load_iiko

    views: list[CurrentOrderView] = []
    for order in rows:
        if order.user_id != user.id or not _unfinished(order):
            continue
        try:
            await _sync_order(request, session, order, _load_iiko)
        except IikoError:
            # Keep the stored row. A missing iiko command must not hide the list.
            pass
        if not _unfinished(order):
            continue
        views.append(_current_view(order, await _items(session, order.id)))
    return CurrentOrderList(orders=views)


@router.get("/{order_id}", response_model=ActiveOrderView)
async def get_order(
    order_id: UUID,
    request: Request,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> ActiveOrderView:
    """Status, fulfillment, address, time, payment, items, and total of this guest's order."""
    order = await session.get(Order, order_id)
    if order is None or order.user_id != user.id:
        raise HTTPException(status_code=404, detail=_MISSING)

    if _reads_locally(order):
        return _view(order, await _items(session, order.id))

    from app.main import _load_iiko

    await _sync_order(request, session, order, _load_iiko)
    return _view(order, await _items(session, order.id))
