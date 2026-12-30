"""Build the confirmation service from process settings."""

import httpx
from fastapi import Request

from app.auth.confirmation.providers.smsru import SmsRuFlashCallProvider
from app.auth.confirmation.providers.stand import StandFlashCallProvider
from app.auth.confirmation.selector import (
    SMSRU_PROVIDER,
    STAND_PROVIDER,
    ConfiguredSelector,
    offer_from_settings,
)
from app.auth.confirmation.service import ConfirmationService
from app.config import Settings


def build_confirmation_service(
    settings: Settings,
    client: httpx.AsyncClient | None,
) -> ConfirmationService:
    """Register the stand provider and SMS.ru, then select from settings."""
    stand = StandFlashCallProvider()
    smsru = SmsRuFlashCallProvider(client, api_id=settings.SMSRU_API_ID)
    return ConfirmationService(
        settings=settings,
        selector=ConfiguredSelector(offer_from_settings(settings)),
        flash_call_providers={
            STAND_PROVIDER: stand,
            SMSRU_PROVIDER: smsru,
        },
    )


def get_confirmation_service(request: Request) -> ConfirmationService:
    """Return the process service, or build one for a test app."""
    existing = getattr(request.app.state, "confirmation", None)
    if isinstance(existing, ConfirmationService):
        return existing
    settings: Settings = request.app.state.settings
    client = getattr(request.app.state, "confirmation_client", None)
    if client is not None and not isinstance(client, httpx.AsyncClient):
        client = None
    service = build_confirmation_service(settings, client)
    request.app.state.confirmation = service
    return service
