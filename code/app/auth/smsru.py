"""SMS.ru Flash Call client.

The documented call is ``POST https://sms.ru/code/call`` with form fields
``phone``, ``ip``, and ``api_id``. The response field ``code`` is the last
four digits of the calling number. See https://sms.ru/api/code_call
(same method: https://sms.ru/docs/api/api_group_call/code_call).
"""

import ipaddress
import re
from typing import Any

import httpx

FLASH_CALL_URL = "https://sms.ru/code/call"
_TIMEOUT_SECONDS = 30.0


class FlashCallError(Exception):
    """SMS.ru did not return a four-digit Flash Call code."""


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
        raise FlashCallError("flash call failed") from exc
    if not isinstance(payload, dict) or payload.get("status") != "OK":
        raise FlashCallError("flash call failed")
    code = payload.get("code")
    if isinstance(code, int) and not isinstance(code, bool):
        code = str(code)
    if isinstance(code, str):
        code = code.strip()
    if not isinstance(code, str) or re.fullmatch(r"\d{4}", code) is None:
        raise FlashCallError("flash call failed")
    return code
