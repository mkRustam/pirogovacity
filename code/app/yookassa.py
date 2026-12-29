"""YooKassa REST client.

Calls use ``httpx.AsyncClient``. Paths and required fields come from the
YooKassa OpenAPI document ``https://yookassa.ru/developers/api/yookassa-openapi-specification.yaml``:

- ``POST /payments`` — create a payment. Header ``Idempotence-Key`` is required.
  ``CreatePaymentRequest`` requires ``amount``. Redirect confirmation requires
  ``return_url``.
- ``GET /payments/{payment_id}`` — ``Get payment information``. The payment
  ``status`` is ``pending``, ``waiting_for_capture``, ``succeeded``, or
  ``canceled``.
- ``POST /refunds`` — create a refund. Header ``Idempotence-Key`` is required.
  The body requires ``payment_id`` and ``amount``.

The API host is ``https://api.yookassa.ru/v3``. Authentication is HTTP Basic
with the shop id and secret key. This module does not log those values.
"""

from __future__ import annotations

import base64
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx

from app.config import Settings

_BASE = "https://api.yookassa.ru/v3"
_PAYMENTS = "/payments"
_REFUNDS = "/refunds"
_CENTS = Decimal("0.01")


class YooKassaError(Exception):
    """A failed YooKassa call. ``message`` must not contain secrets."""

    def __init__(self, message: str, *, status: int) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def credentials_ready(settings: Settings) -> bool:
    """True when shop id and secret key are both non-empty."""
    return bool(_shop_id(settings) and _secret(settings))


def online_ready(settings: Settings) -> bool:
    """True when online checkout can start.

    Redirect confirmation requires ``return_url``. After payment the
    server needs ``IIKO_ONLINE_PAYMENT_TYPE_ID`` to send the processed
    payment in ``POST /api/1/deliveries/create``. Empty shop id, secret
    key, return URL, or payment type id closes online checkout. GET and
    refund still use ``credentials_ready`` and do not need the return URL
    or the payment type id. Pay on receipt does not use this check.
    """
    return (
        credentials_ready(settings)
        and bool(_return_url(settings))
        and bool(_online_payment_type_id(settings))
    )


def payment_amount(dishes_total: Decimal, delivery_fee: Decimal | None) -> Decimal:
    """Guest total: dishes plus delivery, or dishes alone."""
    extra = delivery_fee if delivery_fee is not None else Decimal("0.00")
    return (dishes_total + extra).quantize(_CENTS)


def refund_idempotence_key(order_id: UUID) -> str:
    """Stable refund key. Distinct from the payment-create key, which is the order id."""
    return f"refund-{order_id}"


async def create_payment(
    client: httpx.AsyncClient,
    settings: Settings,
    *,
    order_id: UUID,
    amount: Decimal,
) -> dict[str, Any]:
    """Create a captured redirect payment. Idempotence key is the order id."""
    return_url = _return_url(settings)
    if not return_url:
        raise YooKassaError("yookassa return url is not configured", status=503)
    body = {
        "amount": {"value": _money(amount), "currency": "RUB"},
        "capture": True,
        "confirmation": {"type": "redirect", "return_url": return_url},
        "metadata": {"order_id": str(order_id)},
        "description": f"Заказ {order_id}",
    }
    return await _request(
        client,
        settings,
        "POST",
        _PAYMENTS,
        body=body,
        idempotence_key=str(order_id),
    )


async def get_payment(
    client: httpx.AsyncClient,
    settings: Settings,
    payment_id: str,
) -> dict[str, Any]:
    """Read the current payment. Callers use this status, not a local copy."""
    if not payment_id.strip():
        raise YooKassaError("payment id is empty", status=502)
    return await _request(client, settings, "GET", f"{_PAYMENTS}/{payment_id}")


async def refund_payment(
    client: httpx.AsyncClient,
    settings: Settings,
    *,
    payment_id: str,
    amount: Decimal,
    order_id: UUID,
) -> dict[str, Any]:
    """Full refund of a succeeded payment.

    The Idempotence-Key is stable for the order and is not the payment-create
    key. HTTP 500 does not say whether the refund happened: the same POST is
    repeated with the same key. A new key is not minted.
    """
    body = {
        "payment_id": payment_id,
        "amount": {"value": _money(amount), "currency": "RUB"},
    }
    key = refund_idempotence_key(order_id)

    async def send() -> dict[str, Any]:
        return await _request(
            client,
            settings,
            "POST",
            _REFUNDS,
            body=body,
            idempotence_key=key,
        )

    try:
        return await send()
    except YooKassaError as exc:
        if exc.status != 500:
            raise
        return await send()


def payment_status(payload: dict[str, Any]) -> str | None:
    """``status`` when it is a non-empty string."""
    value = payload.get("status")
    if isinstance(value, str) and value.strip():
        return value
    return None


def payment_id_of(payload: dict[str, Any]) -> str | None:
    """``id`` when it is a non-empty string."""
    value = payload.get("id")
    if isinstance(value, str) and value.strip():
        return value
    return None


def confirmation_url_of(payload: dict[str, Any]) -> str | None:
    """Redirect ``confirmation.confirmation_url`` when present."""
    confirmation = payload.get("confirmation")
    if not isinstance(confirmation, dict):
        return None
    value = confirmation.get("confirmation_url")
    if isinstance(value, str) and value.strip():
        return value
    return None


def metadata_order_id(payload: dict[str, Any]) -> UUID | None:
    """``metadata.order_id`` when it is a UUID."""
    metadata = payload.get("metadata")
    if not isinstance(metadata, dict):
        return None
    raw = metadata.get("order_id")
    if not isinstance(raw, str):
        return None
    try:
        return UUID(raw)
    except ValueError:
        return None


async def _request(
    client: httpx.AsyncClient,
    settings: Settings,
    method: str,
    path: str,
    *,
    body: dict[str, Any] | None = None,
    idempotence_key: str | None = None,
) -> dict[str, Any]:
    if not credentials_ready(settings):
        raise YooKassaError("yookassa credentials are not configured", status=503)
    headers = {
        "Authorization": _basic(settings),
        "Accept": "application/json",
    }
    if idempotence_key is not None:
        headers["Idempotence-Key"] = idempotence_key
    url = f"{_BASE}{path}"
    try:
        if body is None:
            response = await client.request(method, url, headers=headers)
        else:
            headers["Content-Type"] = "application/json"
            response = await client.request(method, url, headers=headers, json=body)
    except httpx.RequestError:
        raise YooKassaError(f"yookassa network error calling {path}", status=502) from None
    payload = _parse_json(response)
    if response.status_code != 200:
        raise YooKassaError(
            f"yookassa request to {path} failed with status {response.status_code}",
            status=response.status_code if response.status_code >= 400 else 502,
        )
    if not isinstance(payload, dict):
        raise YooKassaError(f"yookassa response from {path} is invalid", status=502)
    return payload


def _parse_json(response: httpx.Response) -> Any:
    if not response.content:
        return None
    try:
        return response.json()
    except (UnicodeDecodeError, ValueError):
        return None


def _basic(settings: Settings) -> str:
    token = base64.b64encode(f"{_shop_id(settings)}:{_secret(settings)}".encode()).decode()
    return f"Basic {token}"


def _shop_id(settings: Settings) -> str:
    return str(getattr(settings, "YOOKASSA_SHOP_ID", "") or "").strip()


def _secret(settings: Settings) -> str:
    return str(getattr(settings, "YOOKASSA_SECRET_KEY", "") or "").strip()


def _return_url(settings: Settings) -> str:
    return str(getattr(settings, "YOOKASSA_RETURN_URL", "") or "").strip()


def _online_payment_type_id(settings: Settings) -> str:
    return str(getattr(settings, "IIKO_ONLINE_PAYMENT_TYPE_ID", "") or "").strip()


def _money(value: Decimal) -> str:
    return format(value.quantize(_CENTS), "f")
