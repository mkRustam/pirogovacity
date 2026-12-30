"""SMS.ru Flash Call provider.

The documented call is ``POST https://sms.ru/code/call`` with form fields
``phone``, ``ip``, and ``api_id``. The response field ``code`` is the last
four digits of the calling number. See https://sms.ru/api/code_call
(same method: https://sms.ru/docs/api/api_group_call/code_call).
"""

import ipaddress
import re
from typing import Any

import httpx

from app.auth.confirmation.errors import ConfirmationError

FLASH_CALL_URL = "https://sms.ru/code/call"
_TIMEOUT_SECONDS = 30.0


def caller_ip(host: str | None) -> str:
    """Public guest address, or ``-1`` when the peer is not a public IP.

    SMS.ru requires ``ip``. Local, private, and non-IP peers are rejected
    by them; their docs say to send ``-1`` for those requests.
    """
    if not host:
        return "-1"
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return "-1"
    if not address.is_global:
        return "-1"
    return str(address)


class SmsRuFlashCallProvider:
    """SMS.ru implementation of Flash Call."""

    name = "smsru"

    def __init__(self, client: httpx.AsyncClient | None, *, api_id: str) -> None:
        self._client = client
        self._api_id = api_id

    async def start_flash_call(self, phone: str, *, client_host: str | None) -> str:
        """Ask SMS.ru to call ``phone`` and return the four-digit code."""
        if self._client is None:
            raise ConfirmationError("confirmation failed")
        return await request_flash_call(
            self._client,
            api_id=self._api_id,
            phone=phone.removeprefix("+"),
            ip=caller_ip(client_host),
        )


async def request_flash_call(
    client: httpx.AsyncClient,
    *,
    api_id: str,
    phone: str,
    ip: str,
) -> str:
    """Ask SMS.ru to call ``phone`` and return the four-digit code."""
    try:
        response = await client.post(
            FLASH_CALL_URL,
            data={"phone": phone, "ip": ip, "api_id": api_id},
            timeout=_TIMEOUT_SECONDS,
            follow_redirects=False,
        )
        response.raise_for_status()
        payload: Any = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise ConfirmationError("confirmation failed") from exc
    if not isinstance(payload, dict) or payload.get("status") != "OK":
        raise ConfirmationError("confirmation failed")
    code = payload.get("code")
    if isinstance(code, int) and not isinstance(code, bool):
        code = str(code)
    if isinstance(code, str):
        code = code.strip()
    if not isinstance(code, str) or re.fullmatch(r"\d{4}", code) is None:
        raise ConfirmationError("confirmation failed")
    return code
