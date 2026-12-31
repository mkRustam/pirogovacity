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
``StopListUpdate`` only reports that the stop list changed.

The handler checks ``IIKO_WEBHOOK_TOKEN``. ``DeliveryOrderUpdate`` still
updates a known local order and calls ``notify_guest_status`` before the
response. ``StopListUpdate`` marks the cached stop list stale, schedules
one background reload, and returns 200 without calling iiko. An empty
token rejects the request: the URL must not be registered until the
token and public HTTPS exist.

To start receiving events later:

1. Set ``IIKO_WEBHOOK_TOKEN`` to a long random string.
2. Put this process behind public HTTPS.
3. Call ``POST /api/1/webhooks/update_settings`` with that token and
   ``https://<host>/iiko/webhook``.
4. Fill ``app.push.notify_guest_status``.
"""

import asyncio
import hmac
import json
import logging
from typing import Annotated, Any
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.deps import get_session
from app.iiko.cache import KEY_STOP_LIST, STATE_ATTR, IikoCache
from app.iiko.catalog import (
    _select_organization,
    _select_terminal_group,
    _stop_list_body,
)
from app.iiko.transport import post as iiko_post
from app.models import Order, Payment, SubmitState
from app.orders.status import CANCELLED, guest_status
from app.push import notify_guest_status

router = APIRouter(tags=["webhooks"])

_UNAUTHORIZED = "webhook authorization failed"
_UNAVAILABLE = "webhook token is not configured"
_PAID = "Оплачен"
_EARLY_KITCHEN = frozenset({"Unconfirmed", "WaitCooking", "ReadyForCooking"})
_ORGANIZATIONS_PATH = "/api/1/organizations"
_TERMINAL_GROUPS_PATH = "/api/1/terminal_groups"
_STOP_LISTS_PATH = "/api/1/stop_lists"
_ORGANIZATIONS_BODY: dict[str, Any] = {"returnAdditionalInfo": True}
_REFRESH_TASK_ATTR = "_stop_list_refresh_task"
_LOG = logging.getLogger(__name__)


def _authorized(header: str | None, token: str) -> bool:
    if header is None or len(header) != len(token):
        return False
    return hmac.compare_digest(header, token)


def _configured_organization_id(settings: Settings) -> str | None:
    value = settings.IIKO_ORGANIZATION_ID
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    return stripped


def _stop_list_update_is_ours(event: dict[str, Any], settings: Settings) -> bool:
    """Return True when this ``StopListUpdate`` belongs to our organization.

    A configured ``IIKO_ORGANIZATION_ID`` must match ``organizationId``.
    When the setting is empty, the process serves one organization and the
    event is accepted: the handler must not call iiko to resolve the id.
    """
    configured = _configured_organization_id(settings)
    if configured is None:
        return True
    return event.get("organizationId") == configured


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
            order.guest_status = CANCELLED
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


async def _load_raw_stop_list(
    client: httpx.AsyncClient,
    token: str,
    settings: Settings,
) -> dict[str, Any]:
    """Return the raw ``POST /api/1/stop_lists`` payload.

    The cache stores that raw body. ``fetch_stop_list`` returns parsed rows
    and, when given the cache, reads ``KEY_STOP_LIST`` through
    ``get_or_load``. Calling it from ``refresh`` would store the wrong
    shape and can wait on the same key lock.
    """
    organizations = await iiko_post(
        client,
        token,
        settings,
        _ORGANIZATIONS_PATH,
        _ORGANIZATIONS_BODY,
    )
    organization_id = _select_organization(organizations, token, settings)
    terminal_groups = await iiko_post(
        client,
        token,
        settings,
        _TERMINAL_GROUPS_PATH,
        {"organizationIds": [organization_id]},
    )
    terminal_group_id = _select_terminal_group(
        terminal_groups,
        organization_id,
        token,
        settings,
    )
    return await iiko_post(
        client,
        token,
        settings,
        _STOP_LISTS_PATH,
        _stop_list_body(organization_id, terminal_group_id),
    )


async def _refresh_stop_list(app: Any, cache: IikoCache) -> None:
    """Reload the stop list in the background and store a success."""
    client = getattr(app.state, "http_client", None)
    auth = getattr(app.state, "auth", None)
    settings = getattr(app.state, "settings", None)
    if client is None or auth is None or settings is None:
        return

    async def loader() -> dict[str, Any]:
        token = await auth.token()
        return await _load_raw_stop_list(client, token, settings)

    try:
        await cache.refresh(KEY_STOP_LIST, loader)
    except Exception:
        _LOG.exception("stop list refresh failed")


def _schedule_stop_list_refresh(request: Request) -> None:
    """Mark the stop list stale and start at most one background reload."""
    cache = getattr(request.app.state, STATE_ATTR, None)
    if cache is None:
        return
    cache.invalidate(KEY_STOP_LIST)

    client = getattr(request.app.state, "http_client", None)
    auth = getattr(request.app.state, "auth", None)
    if client is None or auth is None:
        return

    current = getattr(request.app.state, _REFRESH_TASK_ATTR, None)
    if isinstance(current, asyncio.Task) and not current.done():
        return

    task = asyncio.create_task(_refresh_stop_list(request.app, cache))
    setattr(request.app.state, _REFRESH_TASK_ATTR, task)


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

    refresh_stop_list = False
    for event in payload:
        if not isinstance(event, dict):
            continue
        event_type = event.get("eventType")
        if event_type == "DeliveryOrderUpdate":
            await _apply_update(session, event, request)
        elif event_type == "StopListUpdate" and _stop_list_update_is_ours(event, settings):
            refresh_stop_list = True
    if refresh_stop_list:
        _schedule_stop_list_refresh(request)
    return Response(status_code=200)
