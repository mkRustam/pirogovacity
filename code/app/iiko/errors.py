"""Errors raised by later iiko modules."""


class IikoError(Exception):
    """A failed iiko call.

    ``message`` is a short description. Do not put tokens, API keys,
    client secrets, or other credentials in ``message`` or on this exception.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int,
        correlation_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.correlation_id = correlation_id
