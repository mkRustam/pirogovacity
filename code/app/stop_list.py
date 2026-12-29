"""Guest view of an iiko stop-list.

Rows come from ``POST /api/1/stop_lists`` after ``fetch_stop_list``. This
module does not call iiko. A row without ``sizeId`` covers the whole product.
A row with ``sizeId`` covers that size only. ``balance`` above zero keeps the
position on sale; the row is still in the stop-list.
"""

from pydantic import BaseModel, ConfigDict, Field, field_validator


class StopListItem(BaseModel):
    """One position returned by the stop-list."""

    model_config = ConfigDict(extra="ignore")

    product_id: str
    size_id: str | None = None
    balance: float
    stopped: bool


class StopList(BaseModel):
    """Stop-list of the selected terminal group."""

    model_config = ConfigDict(extra="ignore")

    items: list[StopListItem]


class StopQuery(BaseModel):
    """A dish, and a size when the check is for one size only."""

    model_config = ConfigDict(extra="ignore")

    product_id: str
    size_id: str | None = None

    @field_validator("product_id")
    @classmethod
    def _product_id(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("product_id is required")
        return stripped

    @field_validator("size_id")
    @classmethod
    def _size_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            return None
        return stripped


class StopMatch(BaseModel):
    """Whether one queried dish is in the stop-list."""

    model_config = ConfigDict(extra="ignore")

    product_id: str
    size_id: str | None = None
    in_stop_list: bool
    stopped: bool


class StopQueryBatch(BaseModel):
    """Several dishes to check against the stop-list."""

    model_config = ConfigDict(extra="ignore")

    items: list[StopQuery] = Field(min_length=1)


class StopMatchBatch(BaseModel):
    """Check result, in the same order as the request."""

    model_config = ConfigDict(extra="ignore")

    items: list[StopMatch]


def to_stop_list(stop_items: list[dict]) -> StopList:
    """Map parsed stop-list rows to the guest list."""
    return StopList(items=[_position(item) for item in stop_items])


def check_stop(query: StopQuery, stop_items: list[dict]) -> StopMatch:
    """Check one dish against parsed stop-list rows."""
    return _match(query, stop_items)


def check_stops(queries: list[StopQuery], stop_items: list[dict]) -> StopMatchBatch:
    """Check several dishes. The result follows the query order."""
    return StopMatchBatch(items=[_match(query, stop_items) for query in queries])


def _position(item: dict) -> StopListItem:
    product_id, size_id, balance = _row(item)
    return StopListItem(
        product_id=product_id,
        size_id=size_id,
        balance=balance,
        stopped=balance <= 0,
    )


def _match(query: StopQuery, stop_items: list[dict]) -> StopMatch:
    in_stop_list = False
    stopped = False
    for item in stop_items:
        product_id, size_id, balance = _row(item)
        if product_id != query.product_id:
            continue
        if size_id is not None and size_id != query.size_id:
            continue
        in_stop_list = True
        if balance <= 0:
            stopped = True
    return StopMatch(
        product_id=query.product_id,
        size_id=query.size_id,
        in_stop_list=in_stop_list,
        stopped=stopped,
    )


def _row(item: dict) -> tuple[str, str | None, float]:
    if not isinstance(item, dict):
        raise ValueError("stop item must be an object")
    product_id = item.get("productId")
    if not isinstance(product_id, str) or not product_id:
        raise ValueError("stop item productId is required")
    if "balance" not in item or item.get("balance") is None:
        raise ValueError("stop item balance is required")
    balance = item.get("balance")
    if isinstance(balance, bool) or not isinstance(balance, (int, float)):
        raise ValueError("stop item balance must be a number")
    size_id = item.get("sizeId")
    if isinstance(size_id, str) and not size_id.strip():
        size_id = None
    if size_id is not None and not isinstance(size_id, str):
        raise ValueError("stop item sizeId must be a string")
    return product_id, size_id, float(balance)
