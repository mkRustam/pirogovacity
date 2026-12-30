"""Start a confirmation and accept the guest code.

The route issues the JWT. This service stores the attempt, checks the
code, and finds or creates the guest.
"""

from collections.abc import Mapping
from datetime import datetime, timezone
from uuid import UUID, uuid4

from app.auth.codes import (
    CODE_TTL,
    MAX_WRONG_ATTEMPTS,
    code_matches,
    hash_code,
)
from app.auth.confirmation.errors import (
    ConfirmationClosed,
    ConfirmationError,
    InvalidConfirmationCode,
)
from app.auth.confirmation.providers.base import FlashCallProvider
from app.auth.confirmation.selector import ConfirmationSelector
from app.auth.confirmation.types import CODE_LENGTH, ConfirmationMethod, StartedChallenge
from app.auth.store import SessionAuthRepository
from app.config import Settings
from app.models import AuthCall, User


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _call_is_open(row: AuthCall, now: datetime) -> bool:
    if row.consumed_at is not None:
        return False
    if row.attempts >= MAX_WRONG_ATTEMPTS:
        return False
    return _aware(row.expires_at) > now


class ConfirmationService:
    """Select a provider, start the challenge, and confirm the code."""

    def __init__(
        self,
        *,
        settings: Settings,
        selector: ConfirmationSelector,
        flash_call_providers: Mapping[str, FlashCallProvider],
    ) -> None:
        self._settings = settings
        self._selector = selector
        self._flash_call_providers = flash_call_providers

    async def start(
        self,
        repo: SessionAuthRepository,
        phone: str,
        *,
        client_host: str | None,
    ) -> StartedChallenge:
        """Place the selected challenge and store only the code hash."""
        offer = self._selector.choose(phone)
        if offer.method is not ConfirmationMethod.FLASH_CALL:
            raise ConfirmationError("confirmation failed")
        provider = self._flash_call_providers.get(offer.provider)
        if provider is None:
            raise ConfirmationError("confirmation failed")
        code = await provider.start_flash_call(phone, client_host=client_host)
        now = datetime.now(timezone.utc)
        await repo.add_call(
            AuthCall(
                id=uuid4(),
                phone=phone,
                code_hash=hash_code(code, self._settings.JWT_SECRET),
                method=offer.method.value,
                provider=offer.provider,
                expires_at=now + CODE_TTL,
                attempts=0,
                created_at=now,
            )
        )
        return StartedChallenge(
            phone=phone,
            method=offer.method,
            code_length=CODE_LENGTH,
        )

    async def confirm_code(
        self,
        repo: SessionAuthRepository,
        phone: str,
        code: str,
    ) -> UUID:
        """Accept the latest code, then find or create the guest."""
        now = datetime.now(timezone.utc)
        row = await repo.latest_call(phone)
        if row is None or not _call_is_open(row, now):
            raise ConfirmationClosed("code is invalid")
        if not code_matches(code, row.code_hash, self._settings.JWT_SECRET):
            row.attempts += 1
            raise InvalidConfirmationCode("code is invalid")
        user = await repo.find_user(phone)
        if user is None:
            user = User(
                id=uuid4(),
                phone=phone,
                name="",
                email="",
                created_at=now,
            )
            await repo.add_user(user)
        row.consumed_at = now
        return user.id
