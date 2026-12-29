"""iiko webhook receiver. Included at ``POST /iiko/webhook``.

iiko sends events to ``webHooksUri`` after
``POST /api/1/webhooks/update_settings``. That path is in
``docs/development/server/iiko/openapi/iiko-cloud-api.yaml``.
``UpdateWebHookSettingsRequest`` requires ``organizationId`` and
``webHooksUri``. ``authToken`` is optional and arrives in the
``Authorization`` header of each webhook.

The body is an array of events. ``DeliveryOrderUpdate`` carries
``eventInfo`` as ``OrderInfo``: ``id``, ``creationStatus``, and ``order``
when creation succeeded. ``order.status`` is a ``DeliveryStatus``.

The handler checks ``IIKO_WEBHOOK_TOKEN``, updates a known local order,
calls ``notify_guest_status``, and returns 200. It does not call iiko.
An empty token rejects the request: the URL must not be registered until
the token and public HTTPS exist.

To start receiving events later:

1. Set ``IIKO_WEBHOOK_TOKEN`` to a long random string.
2. Put this process behind public HTTPS.
3. Call ``POST /api/1/webhooks/update_settings`` with that token and
   ``https://<host>/iiko/webhook``.
4. Fill ``app.push.notify_guest_status``.
"""

import hmac
import json
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.deps import get_session
from app.models import Order, Payment, SubmitState
from app.orders.status import guest_status
from app.push import notify_guest_status

router = APIRouter(tags=["webhooks"])

_UNAUTHORIZED = "webhook authorization failed"
_UNAVAILABLE = "webhook token is not configured"
_PAID = "Оплачен"
_EARLY_KITCHEN = frozenset({"Unconfirmed", "WaitCooking", "ReadyForCooking"})


def _authorized(header: str | None, token: str) -> bool:
    if header is None or len(header) != len(token):
        return False
    return hmac.compare_digest(header, token)


async def _apply_update(
    session: AsyncSession,
    event: dict[str, Any],
    request: Request,
) -> None:
    """Store the kitchen status of one ``DeliveryOrderUpdate``."""
    info = event.get("eventInfo")
    if not isinstance(info, dict):
        return
    try:
        order_id = UUID(str(info.get("id")))
    except (TypeError, ValueError):
        return
    order = await session.get(Order, order_id)
    if order is None:
        return

    creation = info.get("creationStatus")
    if creation == "Error":
        if order.submit_state == SubmitState.PENDING:
            if order.payment == Payment.ONLINE:
                from app.orders.paid import refund_if_iiko_failed

                yookassa_client = getattr(request.app.state, "yookassa_client", None)
                if yookassa_client is not None:
                    await refund_if_iiko_failed(
                        session,
                        order,
                        settings=request.app.state.settings,
                        yookassa_client=yookassa_client,
                    )
                    return
            order.submit_state = SubmitState.FAILED
            await session.commit()
        return
    if creation != "Success":
        return

    payload = info.get("order")
    if not isinstance(payload, dict):
        return
    status = payload.get("status")
    if not isinstance(status, str) or not status:
        return
    try:
        label = guest_status(status, order.fulfillment)
    except ValueError:
        return

    previous = order.guest_status
    if order.payment == Payment.ONLINE and status in _EARLY_KITCHEN:
        label = _PAID
    order.submit_state = SubmitState.ACCEPTED
    order.iiko_status = status
    order.guest_status = label
    await session.commit()
    if label != previous:
        await notify_guest_status(order.user_id, order.id, label)


@router.post("/iiko/webhook")
async def receive_iiko_webhook(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    """Accept one iiko webhook batch and answer 200."""
    settings: Settings = request.app.state.settings
    token = settings.IIKO_WEBHOOK_TOKEN
    if not token:
        raise HTTPException(status_code=503, detail=_UNAVAILABLE)
    if not _authorized(request.headers.get("Authorization"), token):
        raise HTTPException(status_code=401, detail=_UNAUTHORIZED)

    try:
        payload = json.loads(await request.body())
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return Response(status_code=200)
    if not isinstance(payload, list):
        return Response(status_code=200)

    for event in payload:
        if isinstance(event, dict) and event.get("eventType") == "DeliveryOrderUpdate":
            await _apply_update(session, event, request)
    return Response(status_code=200)
