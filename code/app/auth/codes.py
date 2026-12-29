"""Phone normalisation and the call-code digest.

The plan does not name a hash. The code is stored as the hex digest of
HMAC-SHA256 over the four digits, keyed with ``JWT_SECRET``.
"""

import hashlib
import hmac
import re
from datetime import timedelta

DEV_CODE = "0000"
CODE_TTL = timedelta(minutes=10)
MAX_WRONG_ATTEMPTS = 3

_SEPARATORS = re.compile(r"[\s()\-]")


def normalize_phone(value: str) -> str:
    """Return the guest phone as ``+7`` and ten digits."""
    cleaned = _SEPARATORS.sub("", value.strip())
    digits = cleaned[1:] if cleaned.startswith("+") else cleaned
    if not digits.isdigit():
        raise ValueError("phone is invalid")
    if len(digits) == 11 and digits[0] in {"7", "8"}:
        national = digits[1:]
    elif len(digits) == 10:
        national = digits
    else:
        raise ValueError("phone is invalid")
    return "+7" + national


def normalize_code(value: str) -> str:
    """Return a four-digit code, or reject any other shape."""
    code = value.strip()
    if re.fullmatch(r"\d{4}", code) is None:
        raise ValueError("code must be 4 digits")
    return code


def hash_code(code: str, secret: str) -> str:
    """Hex HMAC-SHA256 of ``code`` keyed with the JWT secret."""
    digest = hmac.new(secret.encode("utf-8"), code.encode("utf-8"), hashlib.sha256)
    return digest.hexdigest()


def code_matches(code: str, code_hash: str, secret: str) -> bool:
    """Compare a submitted code with the stored digest."""
    return hmac.compare_digest(hash_code(code, secret), code_hash)
