"""Phone confirmation: method selection, providers, start, and code check."""

from app.auth.confirmation.factory import build_confirmation_service, get_confirmation_service
from app.auth.confirmation.service import ConfirmationService
from app.auth.confirmation.types import ConfirmationMethod, StartedChallenge

__all__ = [
    "ConfirmationMethod",
    "ConfirmationService",
    "StartedChallenge",
    "build_confirmation_service",
    "get_confirmation_service",
]
