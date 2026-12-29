"""YooKassa notification receiver. Included at ``POST /yookassa/webhook``.

The handler answers 200. Authenticity is checked by
``GET /payments/{payment_id}``; the notification body is not treated as the
payment status. A succeeded payment uses the same fulfill path as the
15-minute timer.
"""

from __future__ import annotations

import json
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.deps import get_session
from app.iiko.cache import STATE_ATTR, IikoCache
from app.orders.paid import confirm_from_payment_id
from app.yookassa import YooKassaError

router = APIRouter(tags=["webhooks"])


@router.post("/yookassa/webhook")
async def receive_yookassa_webhook(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    """Accept one YooKassa notification and answer 200."""
    try:
        payload = json.loads(await request.body())
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return Response(status_code=200)
    payment_id = _payment_id(payload)
    if payment_id is None:
        return Response(status_code=200)
    settings: Settings = request.app.state.settings
    cache = getattr(request.app.state, STATE_ATTR, None)
    if not isinstance(cache, IikoCache):
        cache = None
    try:
        await confirm_from_payment_id(
            session,
            settings=settings,
            iiko_client=request.app.state.http_client,
            yookassa_client=request.app.state.yookassa_client,
            auth=request.app.state.auth,
            payment_id=payment_id,
            cache=cache,
        )
    except YooKassaError:
        return Response(status_code=200)
    return Response(status_code=200)


def _payment_id(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    obj = payload.get("object")
    if not isinstance(obj, dict):
        return None
    value = obj.get("id")
    if isinstance(value, str) and value.strip():
        return value
    return None
