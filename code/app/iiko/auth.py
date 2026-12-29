"""iiko Cloud API access tokens.

``POST /api/v2/access_token`` is in the local OpenAPI snapshot
``docs/development/server/iiko/openapi/iiko-cloud-api.yaml``.
The request body is only ``appId``, ``clientSecret``, and ``apiKey``.
There is no refresh endpoint: a new token is requested when the cached
JWT ``exp`` is inside the skew window.
"""

import asyncio
import base64
import json
import time

import httpx

from app.config import Settings
from app.iiko.errors import IikoError

_ACCESS_TOKEN_PATH = "/api/v2/access_token"
_EXPIRY_SKEW_SECONDS = 60
_BAD_GATEWAY = 502


class IikoAuth:
    """Requests and caches an iiko session token.

    ``token`` returns the cached JWT until ``exp`` minus a short skew.
    ``invalidate`` drops that cache and does not request a replacement.
    """

    def __init__(self, client: httpx.AsyncClient, settings: Settings) -> None:
        self._client = client
        self._settings = settings
        self._token: str | None = None
        self._exp: int | None = None
        self._lock = asyncio.Lock()

    async def token(self) -> str:
        """Return a usable token, requesting one when the cache is stale."""
        cached = self._cached_token(time.time())
        if cached is not None:
            return cached
        async with self._lock:
            cached = self._cached_token(time.time())
            if cached is not None:
                return cached
            return await self._request_token()

    def invalidate(self) -> None:
        """Drop the cached token without requesting a new one."""
        self._token = None
        self._exp = None

    def _cached_token(self, now: float) -> str | None:
        token = self._token
        exp = self._exp
        if token is None or exp is None:
            return None
        if now >= exp - _EXPIRY_SKEW_SECONDS:
            return None
        return token

    async def _request_token(self) -> str:
        url = f"{self._settings.IIKO_BASE_URL.rstrip('/')}{_ACCESS_TOKEN_PATH}"
        body = {
            "appId": self._settings.IIKO_APP_ID,
            "clientSecret": self._settings.IIKO_CLIENT_SECRET,
            "apiKey": self._settings.IIKO_API_KEY,
        }
        try:
            response = await self._client.post(url, json=body)
        except httpx.RequestError:
            raise IikoError(
                "iiko access token request failed",
                status=_BAD_GATEWAY,
            ) from None

        if response.status_code != 200:
            raise IikoError(
                "iiko access token request was rejected",
                status=response.status_code,
                correlation_id=_correlation_id(response),
            )

        token = _token_from_body(response)
        exp = _unverified_exp(token)
        self._token = token
        self._exp = exp
        return token


def _correlation_id(response: httpx.Response) -> str | None:
    body = _json_object(response)
    if body is None:
        return None
    value = body.get("correlationId")
    if isinstance(value, str) and value:
        return value
    return None


def _token_from_body(response: httpx.Response) -> str:
    body = _json_object(response)
    if body is None:
        raise _invalid_response()
    token = body.get("token")
    if not isinstance(token, str) or token == "":
        raise _invalid_response()
    return token


def _json_object(response: httpx.Response) -> dict | None:
    try:
        body = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    return body


def _unverified_exp(token: str) -> int:
    """Read the JWT ``exp`` claim without checking the signature."""
    parts = token.split(".")
    if len(parts) != 3 or parts[1] == "":
        raise _invalid_response()
    segment = parts[1]
    padding = "=" * (-len(segment) % 4)
    try:
        raw = base64.urlsafe_b64decode(segment + padding)
        payload = json.loads(raw)
    except (ValueError, json.JSONDecodeError, UnicodeError):
        raise _invalid_response() from None
    if not isinstance(payload, dict):
        raise _invalid_response()
    exp = payload.get("exp")
    if isinstance(exp, bool) or not isinstance(exp, int | float):
        raise _invalid_response()
    return int(exp)


def _invalid_response() -> IikoError:
    return IikoError(
        "iiko access token response is invalid",
        status=_BAD_GATEWAY,
    )
