"""Stand-in Flash Call used when no delivery key is configured."""

from app.auth.codes import DEV_CODE


class StandFlashCallProvider:
    """Return the fixed stand code and do not contact a network service."""

    name = "stand"

    async def start_flash_call(self, phone: str, *, client_host: str | None) -> str:
        """Ignore the phone and the peer address. The stand code is ``0000``."""
        del phone, client_host
        return DEV_CODE
