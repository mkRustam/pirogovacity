"""Confirmation delivery providers."""

from app.auth.confirmation.providers.smsru import SmsRuFlashCallProvider
from app.auth.confirmation.providers.stand import StandFlashCallProvider

__all__ = ["SmsRuFlashCallProvider", "StandFlashCallProvider"]
