"""Guest tables.

Phone numbers are stored as ``+7…``. Call codes are stored only as
``code_hash``. Access tokens are not stored. An order copies the address
into its own columns, so deleting an address book row leaves the order.
"""

from datetime import datetime, timezone
from decimal import Decimal
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import Boolean, CheckConstraint, DateTime, Float, ForeignKey, Index, Integer, Numeric, String, Text, func, text
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class Fulfillment(StrEnum):
    PICKUP = "pickup"
    DELIVERY = "delivery"


class SubmitState(StrEnum):
    PENDING = "pending"
    ACCEPTED = "accepted"
    FAILED = "failed"
    CANCELLED = "cancelled"


class Payment(StrEnum):
    ON_RECEIPT = "on_receipt"
    ONLINE = "online"


def _now() -> datetime:
    return datetime.now(timezone.utc)


class User(Base):
    __tablename__ = "users"

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
        server_default=text("gen_random_uuid()"),
    )
    phone: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)
    name: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default=text("''"))
    email: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default=text("''"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_now,
        server_default=func.now(),
    )


class AuthCall(Base):
    """One phone confirmation attempt. A correct code sets ``consumed_at``.

    ``method`` is the guest challenge. ``provider`` stays on the server.
    """

    __tablename__ = "auth_calls"

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
        server_default=text("gen_random_uuid()"),
    )
    phone: Mapped[str] = mapped_column(String(32), nullable=False)
    code_hash: Mapped[str] = mapped_column(Text, nullable=False)
    method: Mapped[str] = mapped_column(String(32), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_now,
        server_default=func.now(),
    )


class Address(Base):
    __tablename__ = "addresses"

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
        server_default=text("gen_random_uuid()"),
    )
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    title: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default=text("''"))
    street: Mapped[str] = mapped_column(Text, nullable=False)
    house: Mapped[str] = mapped_column(Text, nullable=False)
    apartment: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default=text("''"))
    entrance: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default=text("''"))
    floor: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default=text("''"))
    intercom: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default=text("''"))
    comment: Mapped[str] = mapped_column(String(200), nullable=False, default="", server_default=text("''"))
    latitude: Mapped[float] = mapped_column(Float, nullable=False)
    longitude: Mapped[float] = mapped_column(Float, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_now,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_now,
        onupdate=_now,
        server_default=func.now(),
    )


class Order(Base):
    """A guest order.

    ``id`` is the ``Idempotency-Key`` and has no server default. Address
    columns are a copy. There is no foreign key to ``addresses``.
    ``complete_before`` empty means as soon as possible.
    """

    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint(
            "fulfillment IN ('pickup', 'delivery')",
            name="fulfillment",
        ),
        CheckConstraint(
            "submit_state IN ('pending', 'accepted', 'failed', 'cancelled')",
            name="submit_state",
        ),
        CheckConstraint(
            "payment IN ('on_receipt', 'online')",
            name="payment",
        ),
        Index("ix_orders_user_id_created_at", "user_id", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    user_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    fulfillment: Mapped[str] = mapped_column(String(16), nullable=False)
    submit_state: Mapped[str] = mapped_column(String(16), nullable=False)
    guest_status: Mapped[str | None] = mapped_column(Text, nullable=True)
    iiko_status: Mapped[str | None] = mapped_column(String(64), nullable=True)
    correlation_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    comment: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    complete_before: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    payment: Mapped[str] = mapped_column(String(16), nullable=False)
    dishes_total: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    delivery_fee: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    yookassa_payment_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    yookassa_confirmation_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    payment_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    refunded: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    street: Mapped[str | None] = mapped_column(Text, nullable=True)
    house: Mapped[str | None] = mapped_column(Text, nullable=True)
    apartment: Mapped[str | None] = mapped_column(Text, nullable=True)
    entrance: Mapped[str | None] = mapped_column(Text, nullable=True)
    floor: Mapped[str | None] = mapped_column(Text, nullable=True)
    intercom: Mapped[str | None] = mapped_column(Text, nullable=True)
    latitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    longitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=_now,
        server_default=func.now(),
    )


class OrderItem(Base):
    """One line captured when the order is placed."""

    __tablename__ = "order_items"

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
        server_default=text("gen_random_uuid()"),
    )
    order_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("orders.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    service_id: Mapped[str] = mapped_column(String(64), nullable=False)
    product_id: Mapped[str] = mapped_column(String(64), nullable=False)
    size_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    unit_price: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    image_url: Mapped[str | None] = mapped_column(Text, nullable=True)
