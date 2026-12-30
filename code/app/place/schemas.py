"""Guest request and response models for the place."""

import re

from pydantic import BaseModel, ConfigDict, field_validator

_SLOT_TIME = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}$")


class PlaceHours(BaseModel):
    """Work interval in minutes from the beginning of the day."""

    from_minutes: int
    to_minutes: int


class PlaceView(BaseModel):
    """The current place: name, address, coordinates, and whether it is open."""

    name: str | None
    address: str | None
    address_format_type: str | None
    latitude: float | None
    longitude: float | None
    open: bool
    hours: PlaceHours | None
    slots: list[str]


class PickupPointView(BaseModel):
    """One pickup point: organization name, restaurant address, and coordinates."""

    id: str
    name: str | None
    address: str | None
    address_format_type: str | None
    latitude: float | None
    longitude: float | None


class PickupPointsView(BaseModel):
    """Pickup points the guest can choose. The list is returned even for one point."""

    points: list[PickupPointView]


class DeliveryCheck(BaseModel):
    """Pin and order facts for a delivery-zone check."""

    model_config = ConfigDict(extra="forbid")

    latitude: float
    longitude: float
    dishes_total: float | None = None
    time: str | None = None

    @field_validator("latitude")
    @classmethod
    def _latitude(cls, value: float) -> float:
        if isinstance(value, bool) or not -90 <= value <= 90:
            raise ValueError("latitude is out of range")
        return float(value)

    @field_validator("longitude")
    @classmethod
    def _longitude(cls, value: float) -> float:
        if isinstance(value, bool) or not -180 <= value <= 180:
            raise ValueError("longitude is out of range")
        return float(value)

    @field_validator("time")
    @classmethod
    def _time(cls, value: str | None) -> str | None:
        if value is None or value == "asap":
            return value
        if _SLOT_TIME.fullmatch(value):
            return value
        raise ValueError("time must be asap or yyyy-MM-dd HH:mm:ss.fff")


class DeliveryQuote(BaseModel):
    """Zone check: whether delivery is possible, and what it costs."""

    in_zone: bool
    reject_code: str | None
    duration_minutes: int | None
    delivery_fee: float | None


class PaymentTypeView(BaseModel):
    """One checkout method the guest can send in ``POST /me/orders``."""

    payment: str


class PaymentTypesView(BaseModel):
    """Payment methods for the checkout screen."""

    payment_types: list[PaymentTypeView]
