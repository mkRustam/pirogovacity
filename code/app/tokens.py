"""Guest access tokens.

An access token is a JWT signed with ``JWT_SECRET`` using HS256. ``sub`` is
the guest ``users.id``. The token expires seven days after it is issued and
is not stored in the database.
"""

from datetime import datetime, timedelta, timezone
from uuid import UUID

import jwt

ALGORITHM = "HS256"
ACCESS_TOKEN_TTL = timedelta(days=7)


class TokenError(Exception):
    """The access token cannot be issued or accepted."""


def issue_access_token(user_id: UUID, secret: str, *, now: datetime | None = None) -> str:
    """Sign a guest access token for ``user_id``."""
    if not secret:
        raise TokenError("jwt secret is empty")
    issued_at = now if now is not None else datetime.now(timezone.utc)
    if issued_at.tzinfo is None:
        issued_at = issued_at.replace(tzinfo=timezone.utc)
    payload = {"sub": str(user_id), "exp": issued_at + ACCESS_TOKEN_TTL}
    encoded = jwt.encode(payload, secret, algorithm=ALGORITHM)
    if isinstance(encoded, bytes):
        return encoded.decode("ascii")
    return encoded


def user_id_from_access_token(token: str, secret: str) -> UUID:
    """Return the guest id from a valid access token."""
    if not secret or not token:
        raise TokenError("access token is invalid")
    try:
        payload = jwt.decode(
            token,
            secret,
            algorithms=[ALGORITHM],
            options={"require": ["exp", "sub"]},
        )
    except jwt.PyJWTError as exc:
        raise TokenError("access token is invalid") from exc
    subject = payload.get("sub")
    if not isinstance(subject, str):
        raise TokenError("access token is invalid")
    try:
        return UUID(subject)
    except ValueError as exc:
        raise TokenError("access token is invalid") from exc
