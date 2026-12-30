"""Channel protocols for confirmation providers.

A provider implements only the channels it supports. Flash Call returns
the code. SMS and voice deliver a code the server already generated.
Reverse Flash Call waits for the guest to place the call.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol


class FlashCallProvider(Protocol):
    """Place a Flash Call and return the four-digit code."""

    name: str

    async def start_flash_call(self, phone: str, *, client_host: str | None) -> str:
        """Call ``phone`` and return the code the guest must enter."""


class SmsProvider(Protocol):
    """Deliver a server-generated code by SMS."""

    name: str

    async def send_sms(self, phone: str, text: str) -> None:
        """Send ``text`` to ``phone``."""


class VoiceCallProvider(Protocol):
    """Deliver a server-generated code by a voice call."""

    name: str

    async def call_with_code(self, phone: str, code: str) -> None:
        """Call ``phone`` and speak ``code``."""


@dataclass(frozen=True)
class ReverseCallTarget:
    """Number the guest must call from the phone being confirmed."""

    call_number: str
    provider_session_id: str


@dataclass(frozen=True)
class ReverseCallEvent:
    """Inbound call reported by a reverse Flash Call provider."""

    phone: str
    provider_session_id: str


class ReverseFlashCallProvider(Protocol):
    """Ask the guest to call a service number."""

    name: str

    async def start_reverse_call(self, phone: str) -> ReverseCallTarget:
        """Return the number ``phone`` must call."""

    def parse_callback(
        self,
        payload: bytes,
        headers: Mapping[str, str],
    ) -> ReverseCallEvent:
        """Read the provider webhook for a completed reverse call."""
