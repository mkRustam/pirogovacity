"""Choose the confirmation method and provider for a phone."""

from typing import Protocol

from app.auth.confirmation.types import ConfirmationMethod, Offer
from app.config import Settings

STAND_PROVIDER = "stand"
SMSRU_PROVIDER = "smsru"


class ConfirmationSelector(Protocol):
    """Pick one enabled offer. Later this is also the A/B entry point."""

    def choose(self, phone: str) -> Offer:
        """Return the method and provider for ``phone``."""


class ConfiguredSelector:
    """Always return the offer selected from process settings."""

    def __init__(self, offer: Offer) -> None:
        self._offer = offer

    def choose(self, phone: str) -> Offer:
        del phone
        return self._offer


def offer_from_settings(settings: Settings) -> Offer:
    """Use SMS.ru Flash Call when a key is set, otherwise the stand provider."""
    if settings.SMSRU_API_ID.strip():
        return Offer(method=ConfirmationMethod.FLASH_CALL, provider=SMSRU_PROVIDER)
    return Offer(method=ConfirmationMethod.FLASH_CALL, provider=STAND_PROVIDER)
