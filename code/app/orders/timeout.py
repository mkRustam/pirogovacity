"""Cancel unpaid online orders after 15 minutes.

The background loop lives in ``app.main`` lifespan and uses ``asyncio``.
Before a local cancel the job reads ``GET /payments/{payment_id}`` and
acts only on that status. A failed GET leaves the order unchanged so the
next pass can try again.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.iiko.auth import IikoAuth
from app.iiko.cache import IikoCache
from app.models import Order, Payment, SubmitState
from app.orders.paid import fulfill_paid_order
from app.yookassa import YooKassaError, get_payment, payment_status

_LOG = logging.getLogger(__name__)
_PAY_WINDOW = timedelta(minutes=15)
_CANCELLED = "Отменён"


def payment_deadline(order: Order) -> datetime:
    """Stored expiry, or 15 minutes after ``created_at``."""
    if order.payment_expires_at is not None:
        return order.payment_expires_at
    created = order.created_at
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return created + _PAY_WINDOW


async def expire_due_online_orders(
    session: AsyncSession,
    *,
    settings: Settings,
    iiko_client: httpx.AsyncClient,
    yookassa_client: httpx.AsyncClient,
    auth: IikoAuth,
    now: datetime | None = None,
    cache: IikoCache | None = None,
) -> None:
    """One timeout pass over online orders that still have no iiko id."""
    moment = now if now is not None else datetime.now(timezone.utc)
    found = await session.scalars(
        select(Order).where(
            Order.payment == Payment.ONLINE,
            Order.submit_state == SubmitState.PENDING,
            Order.correlation_id.is_(None),
        )
    )
    for order in list(found.all()):
        if payment_deadline(order) > moment:
            continue
        await _expire_one(
            session,
            order,
            settings=settings,
            iiko_client=iiko_client,
            yookassa_client=yookassa_client,
            auth=auth,
            cache=cache,
        )


async def run_timeout_pass(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    settings: Settings,
    iiko_client: httpx.AsyncClient,
    yookassa_client: httpx.AsyncClient,
    auth: IikoAuth,
    now: datetime | None = None,
    cache: IikoCache | None = None,
) -> None:
    """Open a session and run one timeout pass."""
    async with session_factory() as session:
        await expire_due_online_orders(
            session,
            settings=settings,
            iiko_client=iiko_client,
            yookassa_client=yookassa_client,
            auth=auth,
            now=now,
            cache=cache,
        )


async def _expire_one(
    session: AsyncSession,
    order: Order,
    *,
    settings: Settings,
    iiko_client: httpx.AsyncClient,
    yookassa_client: httpx.AsyncClient,
    auth: IikoAuth,
    cache: IikoCache | None = None,
) -> None:
    payment_id = (order.yookassa_payment_id or "").strip()
    if not payment_id:
        _cancel_unpaid(order)
        await session.commit()
        return
    try:
        payload = await get_payment(yookassa_client, settings, payment_id)
    except YooKassaError:
        _LOG.warning("yookassa GET failed for order %s; leaving it unpaid", order.id)
        return
    status = payment_status(payload)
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
    if status in {"pending", "canceled"}:
        _cancel_unpaid(order)
        await session.commit()
        return
    if status == "waiting_for_capture":
        _LOG.warning(
            "order %s payment is waiting_for_capture; not cancelling and not creating in iiko",
            order.id,
        )
        return
    _LOG.warning("order %s payment GET returned unexpected status %s", order.id, status)


def _cancel_unpaid(order: Order) -> None:
    order.submit_state = SubmitState.CANCELLED
    order.guest_status = _CANCELLED
