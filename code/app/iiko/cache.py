"""In-process cache of raw iiko payloads.

The cache instance lives on ``app.state.iiko_cache``. It is not a module
global. Each FastAPI app, including a test app built without lifespan,
owns its own instance. Create one with ``IikoCache()`` or
``create_iiko_cache()`` and attach it to ``app.state``.

``get_or_load``, ``invalidate``, and ``refresh`` keep the Phase 0
signatures. Each key has its own lock: parallel callers wait for one
load. A successful payload stays fresh for ``ttl`` seconds. ``invalidate``
marks the key stale and keeps the previous snapshot. ``refresh`` runs one
background load per key.

Store the raw iiko response. Do not store errors. An empty successful
payload, including an empty stop-list, is a valid cache value.

When a load fails with HTTP 429, HTTP 502, or a network error, return the
previous successful payload of that key if it is younger than 24 hours.
If there is no previous success, or it is 24 hours old or older, return
the error. Do not serve a previous payload for 401, 403, or 404.

TTL values below are stand defaults. iiko does not publish them.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import TypeVar, cast

import httpx

from app.iiko.errors import IikoError

_T = TypeVar("_T")

_LOG = logging.getLogger(__name__)

# Attribute name on ``app.state``.
STATE_ATTR = "iiko_cache"

KEY_ORGANIZATIONS = "organizations"
KEY_MENUS = "menus"
KEY_TERMINAL_GROUPS = "terminal_groups"
KEY_STOP_LIST = "stop_list"
KEY_DELIVERY_RESTRICTIONS = "delivery_restrictions"

# Menu key format: ``menu:{id}:{org}:{price}``.
MENU_KEY_PREFIX = "menu"

TTL_DICTIONARY_SECONDS = 30 * 60
TTL_MENU_SECONDS = 30 * 60
TTL_STOP_LIST_SECONDS = 60
STALE_MAX_AGE_SECONDS = 24 * 60 * 60

# Pause before the single refresh retry when iiko returns 429 without Retry-After.
_REFRESH_RETRY_PAUSE_SECONDS = 1.0

_STALE_STATUSES = frozenset({429, 502})

Loader = Callable[[], Awaitable[_T]]

_MISSING = object()


def menu_key(
    menu_id: str,
    organization_id: str,
    price_category_id: str | None,
) -> str:
    """Return ``menu:{id}:{org}:{price}``.

    ``price_category_id`` ``None`` becomes an empty price segment, so the
    key stays ``menu:{id}:{org}:``.
    """
    price = "" if price_category_id is None else price_category_id
    return f"{MENU_KEY_PREFIX}:{menu_id}:{organization_id}:{price}"


class _Slot:
    """State for one cache key. The lock serializes loads of that key."""

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.payload: object = _MISSING
        self.stored_at = 0.0
        self.stale = True
        self.invalidate_id = 0
        self.load_id = 0
        self.refreshing = False
        self.refresh_done: asyncio.Event | None = None


class IikoCache:
    """Per-app cache of raw iiko payloads.

    Values live on this instance only. ``clock`` and ``sleep`` default to
    ``time.monotonic`` and ``asyncio.sleep``; tests may replace them.
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._clock = time.monotonic if clock is None else clock
        self._sleep = asyncio.sleep if sleep is None else sleep
        self._slots: dict[str, _Slot] = {}

    async def get_or_load(
        self,
        key: str,
        ttl: float,
        loader: Callable[[], Awaitable[_T]],
    ) -> _T:
        """Return the payload for ``key``, loading it when needed.

        ``ttl`` is the freshness window in seconds. A fresh value is
        returned without calling ``loader``. After the TTL, or after
        ``invalidate``, callers of the same key wait for one load.
        """
        slot = self._slot(key)
        cached = self._fresh_payload(slot, ttl)
        if cached is not _MISSING:
            return cast(_T, cached)

        if slot.refreshing and slot.refresh_done is not None:
            await slot.refresh_done.wait()
            cached = self._fresh_payload(slot, ttl)
            if cached is not _MISSING:
                return cast(_T, cached)

        async with slot.lock:
            cached = self._fresh_payload(slot, ttl)
            if cached is not _MISSING:
                return cast(_T, cached)
            try:
                return await self._fetch_and_store(slot, loader, retry_on_429=False)
            except Exception as exc:
                stale = self._stale_payload(slot, exc)
                if stale is not _MISSING:
                    return cast(_T, stale)
                raise

    def invalidate(self, key: str) -> None:
        """Mark ``key`` stale. Keep the previous successful snapshot.

        The next ``get_or_load`` does not treat that snapshot as fresh.
        """
        slot = self._slot(key)
        slot.stale = True
        slot.invalidate_id += 1

    async def refresh(
        self,
        key: str,
        loader: Callable[[], Awaitable[object]],
    ) -> None:
        """Run one background load for ``key``.

        At most one load of a given key may run at a time. A caller that
        must return immediately, such as the stop-list webhook, schedules
        this coroutine and does not await it. If a refresh is already
        running, this call waits for that load and does not start a second.

        On HTTP 429 the load waits ``Retry-After`` when the exception
        carries it, otherwise a short pause, then retries once. A failed
        refresh is logged and leaves the previous snapshot in place.
        """
        slot = self._slot(key)
        if slot.refreshing:
            done = slot.refresh_done
            if done is not None:
                await done.wait()
            return

        slot.refreshing = True
        done = asyncio.Event()
        slot.refresh_done = done
        load_id = slot.load_id
        invalidate_id = slot.invalidate_id
        try:
            async with slot.lock:
                if (
                    slot.payload is not _MISSING
                    and not slot.stale
                    and slot.load_id != load_id
                    and slot.invalidate_id == invalidate_id
                ):
                    return
                try:
                    await self._fetch_and_store(slot, loader, retry_on_429=True)
                except Exception:
                    _LOG.exception("iiko cache refresh failed for %s", key)
        finally:
            slot.refreshing = False
            slot.refresh_done = None
            done.set()

    def _slot(self, key: str) -> _Slot:
        slot = self._slots.get(key)
        if slot is None:
            slot = _Slot()
            self._slots[key] = slot
        return slot

    def _fresh_payload(self, slot: _Slot, ttl: float) -> object:
        if slot.payload is _MISSING or slot.stale:
            return _MISSING
        if (self._clock() - slot.stored_at) >= ttl:
            return _MISSING
        return slot.payload

    def _stale_payload(self, slot: _Slot, exc: BaseException) -> object:
        if slot.payload is _MISSING:
            return _MISSING
        if not _can_serve_stale(exc):
            return _MISSING
        if (self._clock() - slot.stored_at) >= STALE_MAX_AGE_SECONDS:
            return _MISSING
        return slot.payload

    async def _fetch_and_store(
        self,
        slot: _Slot,
        loader: Callable[[], Awaitable[_T]],
        *,
        retry_on_429: bool,
    ) -> _T:
        invalidate_id = slot.invalidate_id
        try:
            payload = await loader()
        except Exception as exc:
            if not (retry_on_429 and _error_status(exc) == 429):
                raise
            await self._sleep(_retry_delay_seconds(exc))
            payload = await loader()
        slot.payload = payload
        slot.stored_at = self._clock()
        slot.load_id += 1
        slot.stale = slot.invalidate_id != invalidate_id
        return payload


def create_iiko_cache() -> IikoCache:
    """Return an empty cache instance for lifespan or a test app."""
    return IikoCache()


def _can_serve_stale(exc: BaseException) -> bool:
    """True for HTTP 429, HTTP 502, and network errors.

    Transport maps a network failure to ``IikoError`` with status 502.
    Direct ``httpx.RequestError`` from a loader is treated as network too.
    """
    status = _error_status(exc)
    if status is not None:
        return status in _STALE_STATUSES
    return isinstance(exc, httpx.RequestError)


def _error_status(exc: BaseException) -> int | None:
    if isinstance(exc, IikoError):
        return exc.status
    return None


def _retry_delay_seconds(exc: BaseException) -> float:
    raw = getattr(exc, "retry_after", None)
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        return _REFRESH_RETRY_PAUSE_SECONDS
    delay = float(raw)
    if delay < 0:
        return _REFRESH_RETRY_PAUSE_SECONDS
    return delay
