"""Confirmation failures that routes map to HTTP status codes."""


class ConfirmationError(Exception):
    """The selected provider did not start a confirmation."""


class ConfirmationClosed(Exception):
    """There is no open confirmation attempt for this phone."""


class InvalidConfirmationCode(Exception):
    """The submitted code does not match. The attempt counter is already updated."""
