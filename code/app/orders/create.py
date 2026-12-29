"""Create a guest order. Included at ``POST /me/orders``.

The iiko call is ``POST /api/1/deliveries/create`` from the local snapshot
``docs/development/server/iiko/openapi/iiko-cloud-api.yaml``.
``CreateOrderRequest`` requires ``organizationId`` and ``order``. The order
requires ``phone`` and ``items``. ``payments`` is optional, so pay-on-receipt
does not send a payment and does not call ``POST /api/1/payment_types``.

Online checkout saves the order locally and creates a YooKassa payment
only when shop id, secret, return URL, and ``IIKO_ONLINE_PAYMENT_TYPE_ID``
are all set. It does not call ``deliveries/create``. The guest has 15
minutes to pay. Pay on receipt does not check those settings.

``POST /api/1/commands/status`` is not called. The saved row keeps
``submit_state = pending`` and an empty guest status. The idempotency key
is ``orders.id`` and ``order.id``.

``app.main._load_iiko`` is imported inside the handler. Place helpers are
imported inside ``_place``, which that handler calls. Neither import runs
when this module loads: ``app.main`` imports this router.
"""

import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.deps import get_current_user, get_session
from app.iiko.cache import (
    KEY_ORGANIZATIONS,
    STATE_ATTR,
    TTL_DICTIONARY_SECONDS,
    IikoCache,
)
from app.me.addresses import delivery_line1, iiko_address_error
from app.models import Address, Order, OrderItem, Payment, SubmitState, User

router = APIRouter(prefix="/me/orders", tags=["orders"])

_CREATE = "/api/1/deliveries/create"
_ORGANIZATIONS = "/api/1/organizations"
_ORGANIZATIONS_BODY: dict[str, object] = {"returnAdditionalInfo": True}
_SLOT_TIME = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}$")
_CENTS = Decimal("0.01")
_ONLINE = "online payment is not available"
_PAY_WINDOW = timedelta(minutes=15)
_CLOSED = "place is closed"
_SLOT = "slot is empty"
_STOPPED = "item is in the stop list"
_OUTSIDE = "address is outside the delivery zone"
_MISSING = "address not found"
_ORDER_MISSING = "order not found"
_KEY = "Idempotency-Key must be a uuid"
_MENU = "item is not in the menu"
_PRICE = "item price is missing"
_SERVICE = "service is not available"


class OrderLineIn(BaseModel):
    """One dish on the way to the kitchen."""

    model_config = ConfigDict(extra="forbid")

    service_id: str
    product_id: str
    size_id: str | None = None
    quantity: int = Field(ge=1, le=999)

    @field_validator("service_id")
    @classmethod
    def _service_id(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("service_id is required")
        return stripped

    @field_validator("product_id")
    @classmethod
    def _product_id(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("product_id is required")
        return stripped

    @field_validator("size_id")
    @classmethod
    def _size_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class CreateOrder(BaseModel):
    """Checkout body. ``payment`` is ``on_receipt`` or ``online``."""

    model_config = ConfigDict(extra="forbid")

    payment: str
    fulfillment: str
    address_id: UUID | None = None
    items: list[OrderLineIn] = Field(min_length=1)
    comment: str | None = None
    time: str

    @field_validator("payment")
    @classmethod
    def _payment(cls, value: str) -> str:
        if value not in ("on_receipt", "online"):
            raise ValueError("payment must be on_receipt or online")
        return value

    @field_validator("fulfillment")
    @classmethod
    def _fulfillment(cls, value: str) -> str:
        if value not in ("pickup", "delivery"):
            raise ValueError("fulfillment must be pickup or delivery")
        return value

    @field_validator("comment")
    @classmethod
    def _comment(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if len(value) > 1000:
            raise ValueError("comment is longer than 1000 characters")
        stripped = value.strip()
        return stripped or None

    @field_validator("time")
    @classmethod
    def _time(cls, value: str) -> str:
        if value == "asap" or _SLOT_TIME.fullmatch(value):
            return value
        raise ValueError("time must be asap or yyyy-MM-dd HH:mm:ss.fff")

    @model_validator(mode="after")
    def _delivery_needs_address(self) -> "CreateOrder":
        if self.fulfillment == "delivery" and self.address_id is None:
            raise ValueError("address_id is required")
        return self


class OrderCreated(BaseModel):
    """The id of the saved order. It is the idempotency key.

    Online checkout also returns the YooKassa confirmation URL and the
    payment deadline. Pay-on-receipt leaves those fields empty.
    """

    id: UUID
    confirmation_url: str | None = None
    payment_expires_at: datetime | None = None


class _Line:
    def __init__(
        self,
        service_id: str,
        product_id: str,
        size_id: str | None,
        name: str,
        quantity: int,
        unit_price: Decimal,
        price: int | float,
        image_url: str | None,
    ) -> None:
        self.service_id = service_id
        self.product_id = product_id
        self.size_id = size_id
        self.name = name
        self.quantity = quantity
        self.unit_price = unit_price
        self.price = price
        self.image_url = image_url


class _Rejection:
    def __init__(self, status_code: int, detail: str) -> None:
        self.status_code = status_code
        self.detail = detail


class _Checked:
    def __init__(
        self,
        lines: tuple[_Line, ...],
        dishes_total: Decimal,
        delivery_fee: Decimal | None,
    ) -> None:
        self.lines = lines
        self.dishes_total = dishes_total
        self.delivery_fee = delivery_fee


class _Placed:
    def __init__(
        self,
        correlation_id: str,
        lines: tuple[_Line, ...],
        dishes_total: Decimal,
        delivery_fee: Decimal | None,
    ) -> None:
        self.correlation_id = correlation_id
        self.lines = lines
        self.dishes_total = dishes_total
        self.delivery_fee = delivery_fee


def _money(value: int | float) -> Decimal:
    return Decimal(str(value)).quantize(_CENTS)


def _complete_before(time: str) -> datetime | None:
    """Wall time of a slot in Europe/Moscow. ``asap`` stays empty."""
    if time == "asap":
        return None
    from app.place.hours import MOSCOW

    parsed = datetime.strptime(time, "%Y-%m-%d %H:%M:%S.%f")
    return parsed.replace(tzinfo=MOSCOW)


def _menu_item(menu: dict[str, Any], product_id: str) -> dict[str, Any] | None:
    groups = menu.get("itemsGroups")
    if not isinstance(groups, list):
        return None
    for group in groups:
        if not isinstance(group, dict):
            continue
        rows = group.get("items")
        if not isinstance(rows, list):
            continue
        for row in rows:
            if isinstance(row, dict) and row.get("productId") == product_id:
                return row
    return None


def _number(value: object) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _size_entry(row: dict[str, Any], size_id: str | None) -> dict[str, Any] | None:
    prices = row.get("sizePrices")
    if not isinstance(prices, list):
        return None
    if size_id is not None:
        for entry in prices:
            if isinstance(entry, dict) and entry.get("sizeId") == size_id:
                return entry
        return None
    chosen: dict[str, Any] | None = None
    for entry in prices:
        if not isinstance(entry, dict):
            continue
        if _number(entry.get("price")) is None:
            continue
        if entry.get("isDefault") is True:
            return entry
        if chosen is None:
            chosen = entry
    return chosen


def _size_price(row: dict[str, Any], size_id: str | None) -> int | float | None:
    entry = _size_entry(row, size_id)
    if entry is None:
        return None
    return _number(entry.get("price"))


def _size_image(row: dict[str, Any], size_id: str | None) -> str | None:
    entry = _size_entry(row, size_id)
    if entry is None:
        return None
    value = entry.get("buttonImageUrl")
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _price_lines(
    menus: dict[str, dict[str, Any]],
    known_ids: frozenset[str],
    items: list[OrderLineIn],
) -> tuple[_Line, ...] | _Rejection:
    lines: list[_Line] = []
    for item in items:
        if item.service_id not in known_ids:
            return _Rejection(422, _SERVICE)
        menu = menus.get(item.service_id)
        if menu is None:
            return _Rejection(422, _SERVICE)
        row = _menu_item(menu, item.product_id)
        if row is None:
            return _Rejection(422, _MENU)
        name = row.get("name")
        if not isinstance(name, str) or not name.strip():
            return _Rejection(422, _MENU)
        price = _size_price(row, item.size_id)
        if price is None:
            return _Rejection(422, _PRICE)
        lines.append(
            _Line(
                service_id=item.service_id,
                product_id=item.product_id,
                size_id=item.size_id,
                name=name,
                quantity=item.quantity,
                unit_price=_money(price),
                price=price,
                image_url=_size_image(row, item.size_id),
            )
        )
    return tuple(lines)


def _item_body(line: _Line) -> dict[str, object]:
    body: dict[str, object] = {
        "type": "Product",
        "amount": line.quantity,
        "productId": line.product_id,
        "price": line.price,
    }
    if line.size_id is not None:
        body["productSizeId"] = line.size_id
    return body


def _text(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _delivery_point(address: Address) -> dict[str, object]:
    """Same pin the guest sent, plus the street address iiko create requires."""
    fields: dict[str, object] = {
        "type": "city",
        "line1": delivery_line1(address.street, address.house),
    }
    flat = _text(address.apartment)
    entrance = _text(address.entrance)
    floor = _text(address.floor)
    doorphone = _text(address.intercom)
    if flat is not None:
        fields["flat"] = flat
    if entrance is not None:
        fields["entrance"] = entrance
    if floor is not None:
        fields["floor"] = floor
    if doorphone is not None:
        fields["doorphone"] = doorphone
    return {
        "coordinates": {
            "latitude": address.latitude,
            "longitude": address.longitude,
        },
        "address": fields,
    }


def _create_request(
    organization_id: str,
    order_id: UUID,
    user: User,
    body: CreateOrder,
    address: Address | None,
    lines: tuple[_Line, ...],
) -> dict[str, object]:
    """Body of ``POST /api/1/deliveries/create``. Payment is omitted."""
    name = user.name.strip() or "Гость"
    service = "DeliveryByClient" if body.fulfillment == "pickup" else "DeliveryByCourier"
    order: dict[str, object] = {
        "id": str(order_id),
        "phone": user.phone,
        "orderServiceType": service,
        "customer": {"type": "one-time", "name": name},
        "items": [_item_body(line) for line in lines],
    }
    if body.comment is not None:
        order["comment"] = body.comment
    if body.time != "asap":
        order["completeBefore"] = body.time
    if address is not None:
        order["deliveryPoint"] = _delivery_point(address)
    return {"organizationId": organization_id, "order": order}


def _copy(address: Address | None, name: str) -> str | None:
    if address is None:
        return None
    return getattr(address, name)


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
    from app.iiko.transport import post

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
    from app.iiko.catalog import _select_organization

    organizations = await _load_organizations(client, token, settings, cache)
    return _select_organization(organizations, token, settings)


async def _check(
    client: Any,
    token: str,
    settings: Any,
    *,
    body: CreateOrder,
    address: Address | None,
    cache: IikoCache | None = None,
) -> _Checked | _Rejection:
    """Open place, slot, stop-list, price, and zone. Does not create in iiko."""
    from app.iiko.catalog import fetch_menus
    from app.place.schemas import DeliveryCheck
    from app.place.service import load_delivery, load_place
    from app.stop_list import StopQuery, check_stops

    place = await load_place(client, token, settings, cache=cache)
    if not place.open:
        return _Rejection(422, _CLOSED)
    if body.time != "asap" and body.time not in place.slots:
        return _Rejection(422, _SLOT)

    source = await fetch_menus(
        client,
        token,
        settings,
        [item.service_id for item in body.items],
        cache=cache,
    )
    queries = [StopQuery(product_id=item.product_id, size_id=item.size_id) for item in body.items]
    if any(match.stopped for match in check_stops(queries, source.stop_items).items):
        return _Rejection(409, _STOPPED)

    priced = _price_lines(source.menus, source.known_ids, body.items)
    if isinstance(priced, _Rejection):
        return priced
    dishes_total = sum((line.unit_price * line.quantity for line in priced), Decimal("0.00"))

    delivery_fee = None
    if address is not None:
        check = DeliveryCheck(
            latitude=address.latitude,
            longitude=address.longitude,
            dishes_total=float(dishes_total),
            time=body.time,
        )
        quote = await load_delivery(client, token, settings, check, cache=cache)
        if not quote.in_zone:
            return _Rejection(422, _OUTSIDE)
        if quote.delivery_fee is not None:
            delivery_fee = _money(quote.delivery_fee)
    return _Checked(lines=priced, dishes_total=dishes_total, delivery_fee=delivery_fee)


async def _place(
    client: Any,
    token: str,
    settings: Any,
    *,
    user: User,
    body: CreateOrder,
    address: Address | None,
    order_id: UUID,
    cache: IikoCache | None = None,
) -> _Placed | _Rejection:
    """Checks, then ``POST /api/1/deliveries/create``. A rejection skips create."""
    from app.iiko.errors import IikoError
    from app.iiko.transport import correlation_id, post

    checked = await _check(client, token, settings, body=body, address=address, cache=cache)
    if isinstance(checked, _Rejection):
        return checked

    organization_id = await _organization_id(client, token, settings, cache)
    created = await post(
        client,
        token,
        settings,
        _CREATE,
        _create_request(organization_id, order_id, user, body, address, checked.lines),
    )
    found = correlation_id(created, token, settings)
    if found is None:
        raise IikoError(
            f"iiko response from {_CREATE} is invalid",
            status=502,
        )
    return _Placed(
        correlation_id=found,
        lines=checked.lines,
        dishes_total=checked.dishes_total,
        delivery_fee=checked.delivery_fee,
    )


@router.post("", response_model=OrderCreated, response_model_exclude_none=True)
async def create_order(
    body: CreateOrder,
    request: Request,
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key")],
) -> OrderCreated:
    """Place an order. Pay on receipt goes to iiko. Online waits for YooKassa."""
    try:
        order_id = UUID(idempotency_key.strip())
    except ValueError:
        raise HTTPException(status_code=422, detail=_KEY) from None

    existing = await session.get(Order, order_id)
    if existing is not None:
        if existing.user_id != user.id:
            raise HTTPException(status_code=404, detail=_ORDER_MISSING)
        if existing.payment == Payment.ONLINE:
            return await _online_existing(request, session, existing)
        return OrderCreated(id=existing.id)

    address = None
    if body.fulfillment == "delivery":
        if body.address_id is None:
            raise HTTPException(status_code=422, detail="address_id is required")
        address = await session.get(Address, body.address_id)
        if address is None or address.user_id != user.id:
            raise HTTPException(status_code=404, detail=_MISSING)
        problem = iiko_address_error(
            address.street,
            address.house,
            address.apartment,
            address.entrance,
            address.floor,
            address.intercom,
        )
        if problem is not None:
            raise HTTPException(status_code=422, detail=problem)

    import httpx

    from app.config import Settings
    from app.iiko.auth import IikoAuth
    from app.main import _load_iiko
    from app.yookassa import online_ready

    settings: Settings = request.app.state.settings
    client: httpx.AsyncClient = request.app.state.http_client
    auth: IikoAuth = request.app.state.auth
    cache = _app_cache(request)

    if body.payment == "online":
        if not online_ready(settings):
            raise HTTPException(status_code=422, detail=_ONLINE)
        return await _create_online(
            request,
            session,
            user=user,
            body=body,
            address=address,
            order_id=order_id,
            settings=settings,
            client=client,
            auth=auth,
            cache=cache,
        )

    async def load(iiko_client: httpx.AsyncClient, token: str, iiko_settings: Settings) -> _Placed | _Rejection:
        return await _place(
            iiko_client,
            token,
            iiko_settings,
            user=user,
            body=body,
            address=address,
            order_id=order_id,
            cache=cache,
        )

    placed = await _load_iiko(auth, client, settings, load, "order request failed")
    if isinstance(placed, _Rejection):
        raise HTTPException(status_code=placed.status_code, detail=placed.detail)

    order = Order(
        id=order_id,
        user_id=user.id,
        fulfillment=body.fulfillment,
        submit_state=SubmitState.PENDING,
        guest_status=None,
        iiko_status=None,
        correlation_id=placed.correlation_id,
        comment=body.comment,
        complete_before=_complete_before(body.time),
        payment=Payment.ON_RECEIPT,
        dishes_total=placed.dishes_total,
        delivery_fee=placed.delivery_fee,
        title=_copy(address, "title"),
        street=_copy(address, "street"),
        house=_copy(address, "house"),
        apartment=_copy(address, "apartment"),
        entrance=_copy(address, "entrance"),
        floor=_copy(address, "floor"),
        intercom=_copy(address, "intercom"),
        latitude=None if address is None else address.latitude,
        longitude=None if address is None else address.longitude,
        created_at=datetime.now(timezone.utc),
    )
    session.add(order)
    for line in placed.lines:
        session.add(
            OrderItem(
                id=uuid4(),
                order_id=order.id,
                service_id=line.service_id,
                product_id=line.product_id,
                size_id=line.size_id,
                name=line.name,
                quantity=line.quantity,
                unit_price=line.unit_price,
                image_url=line.image_url,
            )
        )
    await session.commit()
    return OrderCreated(id=order.id)


async def _online_existing(
    request: Request,
    session: AsyncSession,
    order: Order,
) -> OrderCreated:
    """Return the saved online order. Recreate the payment if the first try failed."""
    if order.yookassa_payment_id and order.yookassa_confirmation_url:
        return OrderCreated(
            id=order.id,
            confirmation_url=order.yookassa_confirmation_url,
            payment_expires_at=order.payment_expires_at,
        )
    from app.yookassa import online_ready

    settings = request.app.state.settings
    if not online_ready(settings):
        raise HTTPException(status_code=422, detail=_ONLINE)
    await _attach_payment(request, session, order, settings)
    return OrderCreated(
        id=order.id,
        confirmation_url=order.yookassa_confirmation_url,
        payment_expires_at=order.payment_expires_at,
    )


async def _create_online(
    request: Request,
    session: AsyncSession,
    *,
    user: User,
    body: CreateOrder,
    address: Address | None,
    order_id: UUID,
    settings: Any,
    client: Any,
    auth: Any,
    cache: IikoCache | None = None,
) -> OrderCreated:
    """Save the online order, then open a YooKassa payment. iiko is not called."""
    from app.main import _load_iiko

    async def load(iiko_client: Any, token: str, iiko_settings: Any) -> _Checked | _Rejection:
        return await _check(
            iiko_client,
            token,
            iiko_settings,
            body=body,
            address=address,
            cache=cache,
        )

    checked = await _load_iiko(auth, client, settings, load, "order request failed")
    if isinstance(checked, _Rejection):
        raise HTTPException(status_code=checked.status_code, detail=checked.detail)

    created_at = datetime.now(timezone.utc)
    order = Order(
        id=order_id,
        user_id=user.id,
        fulfillment=body.fulfillment,
        submit_state=SubmitState.PENDING,
        guest_status=None,
        iiko_status=None,
        correlation_id=None,
        comment=body.comment,
        complete_before=_complete_before(body.time),
        payment=Payment.ONLINE,
        dishes_total=checked.dishes_total,
        delivery_fee=checked.delivery_fee,
        title=_copy(address, "title"),
        street=_copy(address, "street"),
        house=_copy(address, "house"),
        apartment=_copy(address, "apartment"),
        entrance=_copy(address, "entrance"),
        floor=_copy(address, "floor"),
        intercom=_copy(address, "intercom"),
        latitude=None if address is None else address.latitude,
        longitude=None if address is None else address.longitude,
        created_at=created_at,
        payment_expires_at=created_at + _PAY_WINDOW,
        refunded=False,
    )
    session.add(order)
    for line in checked.lines:
        session.add(
            OrderItem(
                id=uuid4(),
                order_id=order.id,
                service_id=line.service_id,
                product_id=line.product_id,
                size_id=line.size_id,
                name=line.name,
                quantity=line.quantity,
                unit_price=line.unit_price,
                image_url=line.image_url,
            )
        )
    await session.commit()
    await _attach_payment(request, session, order, settings)
    return OrderCreated(
        id=order.id,
        confirmation_url=order.yookassa_confirmation_url,
        payment_expires_at=order.payment_expires_at,
    )


async def _attach_payment(
    request: Request,
    session: AsyncSession,
    order: Order,
    settings: Any,
) -> None:
    """Create the YooKassa payment and store its id and confirmation URL."""
    from app.yookassa import (
        YooKassaError,
        confirmation_url_of,
        create_payment,
        payment_amount,
        payment_id_of,
    )

    client = getattr(request.app.state, "yookassa_client", None)
    if client is None:
        raise HTTPException(status_code=502, detail="yookassa client is not available")
    try:
        payload = await create_payment(
            client,
            settings,
            order_id=order.id,
            amount=payment_amount(order.dishes_total, order.delivery_fee),
        )
    except YooKassaError:
        raise HTTPException(status_code=502, detail="yookassa payment request failed") from None
    payment_id = payment_id_of(payload)
    confirmation_url = confirmation_url_of(payload)
    if payment_id is None or confirmation_url is None:
        raise HTTPException(status_code=502, detail="yookassa payment response is invalid")
    order.yookassa_payment_id = payment_id
    order.yookassa_confirmation_url = confirmation_url
    await session.commit()
