"""HTTP POST to the iiko Cloud API.

Callers pass a bearer token. This module does not obtain one and does not
retry a rejected token: ``app.main._load_iiko`` retries a 401 once.

A non-200 response becomes ``IikoError`` with that status. A network failure
or a body that is not a JSON object becomes ``IikoError`` with status 502.
When the response has a usable ``Retry-After`` header, that delay in seconds
is stored on the exception as ``retry_after``. Secrets from the token and
settings are removed from error text.
"""

import json
import logging
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from app.config import Settings
from app.iiko.errors import IikoError

_LOG = logging.getLogger(__name__)


def scrub(message: str, token: str, settings: Settings) -> str:
    """Replace known secrets in ``message`` with ``[redacted]``."""
    for secret in sorted(_secrets(token, settings), key=len, reverse=True):
        message = message.replace(secret, "[redacted]")
    return message


def correlation_id(body: dict[str, Any], token: str, settings: Settings) -> str | None:
    """Return ``correlationId`` when it is a string and not a secret."""
    value = body.get("correlationId")
    if not isinstance(value, str) or _contains_secret(value, token, settings):
        return None
    return value


async def post(
    client: httpx.AsyncClient,
    token: str,
    settings: Settings,
    path: str,
    body: dict[str, Any] | None,
) -> dict[str, Any]:
    """POST ``path`` and return the JSON object.

    ``body`` ``None`` sends no JSON body. A 401 is not retried.
    """
    url = f"{settings.IIKO_BASE_URL.rstrip('/')}{path}"
    headers = {"Authorization": f"Bearer {token}"}
    try:
        if body is None:
            response = await client.post(url, headers=headers)
        else:
            headers["Content-Type"] = "application/json"
            response = await client.post(url, headers=headers, json=body)
    except httpx.RequestError as exc:
        _LOG.warning(
            "iiko network error calling %s: %s: %s",
            path,
            type(exc).__name__,
            scrub(str(exc), token, settings),
        )
        raise IikoError(
            scrub(f"iiko network error calling {path}", token, settings),
            status=502,
        ) from None

    payload = _parse_json(response)
    if response.status_code != 200:
        found_correlation_id = None
        if isinstance(payload, dict):
            found_correlation_id = correlation_id(payload, token, settings)
        error = IikoError(
            _error_message(path, response.status_code, payload, token, settings),
            status=response.status_code,
            correlation_id=found_correlation_id,
        )
        delay = _retry_after_seconds(response)
        if delay is not None:
            error.retry_after = delay
        raise error
    if not isinstance(payload, dict):
        raise IikoError(
            f"iiko response from {path} is invalid",
            status=502,
        )
    return payload


def _secrets(token: str, settings: Settings) -> tuple[str, ...]:
    values = (
        token,
        settings.IIKO_API_KEY,
        settings.IIKO_CLIENT_SECRET,
        settings.IIKO_APP_ID,
    )
    return tuple(value for value in values if isinstance(value, str) and len(value) >= 8)


def _contains_secret(value: str, token: str, settings: Settings) -> bool:
    return any(secret in value for secret in _secrets(token, settings))


def _error_message(
    path: str,
    status: int,
    body: Any,
    token: str,
    settings: Settings,
) -> str:
    description: str | None = None
    if isinstance(body, dict):
        raw = body.get("errorDescription")
        if isinstance(raw, str) and raw.strip():
            description = raw.strip()
    if description is None:
        description = f"iiko request to {path} failed with status {status}"
    return scrub(description, token, settings)


def _parse_json(response: httpx.Response) -> Any:
    if not response.content:
        return None
    try:
        return response.json()
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None


def _retry_after_seconds(response: httpx.Response) -> float | None:
    """Return ``Retry-After`` as seconds, or ``None`` when it is absent or invalid."""
    raw = response.headers.get("Retry-After")
    if raw is None:
        return None
    value = raw.strip()
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        seconds = None
    else:
        if seconds < 0 or seconds != seconds:
            return None
        return seconds
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    delay = (when - datetime.now(timezone.utc)).total_seconds()
    if delay < 0:
        return 0.0
    return delay

