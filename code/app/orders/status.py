"""Guest labels for an iiko delivery status.

Stage 5 reads this module. Creating an order does not.

The names are the ``DeliveryStatus`` enum of
``docs/development/server/iiko/openapi/iiko-cloud-api.yaml``:
``Unconfirmed``, ``WaitCooking``, ``ReadyForCooking``, ``CookingStarted``,
``CookingCompleted``, ``Waiting``, ``OnWay``, ``Delivered``, ``Closed``,
``Cancelled``.
"""


_ACCEPTED = "Принят"
_PAID = "Оплачен"
_COOKING = "Готовится"
_READY = "Готов к выдаче"
_HANDED_TO_COURIER = "Передан курьеру"
_DONE = "Выполнен"
_CANCELLED = "Отменён"
DONE = _DONE
CANCELLED = _CANCELLED
_EARLY_KITCHEN = frozenset({"Unconfirmed", "WaitCooking", "ReadyForCooking"})

_LABELS = {
    "Unconfirmed": _ACCEPTED,
    "WaitCooking": _ACCEPTED,
    "ReadyForCooking": _ACCEPTED,
    "CookingStarted": _COOKING,
    "CookingCompleted": _COOKING,
    "OnWay": _HANDED_TO_COURIER,
    "Delivered": _DONE,
    "Closed": _DONE,
    "Cancelled": _CANCELLED,
}


def guest_status(delivery_status: str, fulfillment: str) -> str:
    """Map ``DeliveryStatus`` and ``pickup`` or ``delivery`` to the guest label.

    ``Waiting`` is still cooking for delivery. For pickup it means the order
    is ready to hand over. Any other listed status ignores fulfillment.
    Pay-on-receipt uses this map as-is, including «Принят» for the early
    kitchen statuses.
    """
    if fulfillment not in ("pickup", "delivery"):
        raise ValueError("fulfillment")
    if delivery_status == "Waiting":
        if fulfillment == "delivery":
            return _COOKING
        return _READY
    label = _LABELS.get(delivery_status)
    if label is None:
        raise ValueError("delivery status")
    return label


def online_guest_status(delivery_status: str, fulfillment: str) -> str:
    """Guest label for a paid online order that already exists in iiko.

    ``Unconfirmed``, ``WaitCooking``, and ``ReadyForCooking`` stay «Оплачен».
    ``Waiting`` and later statuses use ``guest_status``.
    """
    label = guest_status(delivery_status, fulfillment)
    if delivery_status in _EARLY_KITCHEN:
        return _PAID
    return label
