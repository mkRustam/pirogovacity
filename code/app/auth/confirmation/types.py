"""Guest-facing confirmation types.

The start result names the method and the code length. It does not name
the delivery service.
"""

from dataclasses import dataclass
from enum import StrEnum

CODE_LENGTH = 4


class ConfirmationMethod(StrEnum):
    """How the guest proves the phone number."""

    FLASH_CALL = "flash_call"
    REVERSE_FLASH_CALL = "reverse_flash_call"
    SMS = "sms"
    VOICE_CALL = "voice_call"


@dataclass(frozen=True)
class Offer:
    """One enabled method and provider pair. The provider stays on the server."""

    method: ConfirmationMethod
    provider: str


@dataclass(frozen=True)
class StartedChallenge:
    """What ``POST /auth/call`` may return to the guest."""

    phone: str
    method: ConfirmationMethod
    code_length: int
