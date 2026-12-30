"""Application settings.

Importing this module does not load secrets. Call ``get_settings()`` only
when the process environment or ``server/code/.env`` is filled in.
"""

from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_ENV_FILE = Path(__file__).resolve().parent.parent / ".env"


class Settings(BaseSettings):
    """Process settings from the environment and ``server/code/.env``."""

    model_config = SettingsConfigDict(
        env_file=_ENV_FILE,
        env_file_encoding="utf-8",
        extra="ignore",
    )

    IIKO_BASE_URL: str = "https://api-ru.iiko.services"
    IIKO_APP_ID: str
    IIKO_CLIENT_SECRET: str
    IIKO_API_KEY: str
    IIKO_ORGANIZATION_ID: str | None = None
    IIKO_PRICE_CATEGORY_ID: str | None = None
    IIKO_TERMINAL_GROUP_ID: str | None = None
    DATABASE_URL: str
    JWT_SECRET: str
    SMSRU_API_ID: str = ""
    IIKO_WEBHOOK_TOKEN: str = ""
    YOOKASSA_SHOP_ID: str = ""
    YOOKASSA_SECRET_KEY: str = ""
    YOOKASSA_RETURN_URL: str = ""
    IIKO_ONLINE_PAYMENT_TYPE_ID: str = ""
    DADATA_API_KEY: str = ""
    DADATA_SECRET_KEY: str = ""

    @field_validator("DATABASE_URL")
    @classmethod
    def _database_url(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped.startswith("postgresql+asyncpg://"):
            raise ValueError("must use the postgresql+asyncpg driver")
        return stripped

    @field_validator("JWT_SECRET")
    @classmethod
    def _jwt_secret(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("must not be empty")
        return stripped

    @field_validator("SMSRU_API_ID")
    @classmethod
    def _smsru_api_id(cls, value: str) -> str:
        return value.strip()

    @field_validator("IIKO_WEBHOOK_TOKEN")
    @classmethod
    def _iiko_webhook_token(cls, value: str) -> str:
        return value.strip()

    @field_validator(
        "YOOKASSA_SHOP_ID",
        "YOOKASSA_SECRET_KEY",
        "YOOKASSA_RETURN_URL",
        "IIKO_ONLINE_PAYMENT_TYPE_ID",
        "DADATA_API_KEY",
        "DADATA_SECRET_KEY",
    )
    @classmethod
    def _optional_payment_setting(cls, value: str) -> str:
        return value.strip()


def get_settings() -> Settings:
    """Load settings from the environment and ``server/code/.env``."""
    return Settings()
