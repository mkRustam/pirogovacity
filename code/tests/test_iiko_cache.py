"""In-process iiko cache: TTL, lock, stale fallback, and Retry-After."""

import asyncio
import unittest

import httpx

from app.iiko.cache import (
    KEY_MENUS,
    KEY_STOP_LIST,
    STALE_MAX_AGE_SECONDS,
    IikoCache,
    create_iiko_cache,
)
from app.iiko.errors import IikoError
from app.iiko import transport
from app.config import Settings

_TTL = 60.0


class FakeClock:
    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeSleep:
    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)


def _iiko_error(status: int, *, retry_after: float | None = None) -> IikoError:
    error = IikoError(f"iiko status {status}", status=status)
    if retry_after is not None:
        error.retry_after = retry_after
    return error


def _settings() -> Settings:
    return Settings.model_construct(
        IIKO_BASE_URL="https://api-ru.iiko.services",
        IIKO_APP_ID="app-id-value",
        IIKO_CLIENT_SECRET="client-secret-value",
        IIKO_API_KEY="api-key-value",
        JWT_SECRET="test-jwt-secret-with-32-bytes-ok",
        DATABASE_URL="postgresql+asyncpg://test:test@localhost:5432/test",
        SMSRU_API_ID="",
    )


class IikoCacheTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.sleep = FakeSleep()
        self.cache = IikoCache(clock=self.clock, sleep=self.sleep)

    async def test_ttl_hit_does_not_call_loader(self) -> None:
        calls = 0

        async def loader() -> dict[str, str]:
            nonlocal calls
            calls += 1
            return {"id": "menu"}

        first = await self.cache.get_or_load(KEY_MENUS, _TTL, loader)
        self.clock.advance(_TTL - 0.001)
        second = await self.cache.get_or_load(KEY_MENUS, _TTL, loader)

        self.assertEqual(first, {"id": "menu"})
        self.assertIs(second, first)
        self.assertEqual(calls, 1)

    async def test_ttl_miss_reloads_and_replaces_payload(self) -> None:
        calls = 0

        async def loader() -> dict[str, int]:
            nonlocal calls
            calls += 1
            return {"n": calls}

        first = await self.cache.get_or_load(KEY_MENUS, _TTL, loader)
        self.clock.advance(_TTL)
        second = await self.cache.get_or_load(KEY_MENUS, _TTL, loader)

        self.assertEqual(first, {"n": 1})
        self.assertEqual(second, {"n": 2})
        self.assertEqual(calls, 2)
        third = await self.cache.get_or_load(KEY_MENUS, _TTL, loader)
        self.assertEqual(third, {"n": 2})
        self.assertEqual(calls, 2)

    async def test_parallel_callers_share_one_load(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def loader() -> dict[str, int]:
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return {"n": calls}

        first = asyncio.create_task(self.cache.get_or_load(KEY_MENUS, _TTL, loader))
        await started.wait()
        second = asyncio.create_task(self.cache.get_or_load(KEY_MENUS, _TTL, loader))
        await asyncio.sleep(0)
        self.assertEqual(calls, 1)
        release.set()
        results = await asyncio.gather(first, second)

        self.assertEqual(results, [{"n": 1}, {"n": 1}])
        self.assertEqual(calls, 1)

    async def test_invalidate_keeps_snapshot_but_forces_reload(self) -> None:
        calls = 0

        async def loader() -> dict[str, int]:
            nonlocal calls
            calls += 1
            return {"n": calls}

        await self.cache.get_or_load(KEY_STOP_LIST, _TTL, loader)
        self.cache.invalidate(KEY_STOP_LIST)

        async def fail_429() -> dict[str, int]:
            raise _iiko_error(429)

        stale = await self.cache.get_or_load(KEY_STOP_LIST, _TTL, fail_429)
        self.assertEqual(stale, {"n": 1})

        reloaded = await self.cache.get_or_load(KEY_STOP_LIST, _TTL, loader)
        self.assertEqual(reloaded, {"n": 2})
        self.assertEqual(calls, 2)

    async def test_get_or_load_waits_for_in_flight_refresh(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def initial() -> dict[str, str]:
            return {"state": "old"}

        async def refreshed() -> dict[str, str]:
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return {"state": "new"}

        await self.cache.get_or_load(KEY_STOP_LIST, _TTL, initial)
        self.cache.invalidate(KEY_STOP_LIST)
        refresh_task = asyncio.create_task(self.cache.refresh(KEY_STOP_LIST, refreshed))
        await started.wait()

        guest_calls = 0

        async def guest_loader() -> dict[str, str]:
            nonlocal guest_calls
            guest_calls += 1
            return {"state": "guest"}

        guest = asyncio.create_task(
            self.cache.get_or_load(KEY_STOP_LIST, _TTL, guest_loader)
        )
        await asyncio.sleep(0)
        self.assertEqual(guest_calls, 0)
        release.set()
        payload = await guest
        await refresh_task

        self.assertEqual(payload, {"state": "new"})
        self.assertEqual(calls, 1)
        self.assertEqual(guest_calls, 0)

    async def test_refresh_is_single_flight(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def loader() -> dict[str, int]:
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return {"n": calls}

        first = asyncio.create_task(self.cache.refresh(KEY_STOP_LIST, loader))
        await started.wait()
        second = asyncio.create_task(self.cache.refresh(KEY_STOP_LIST, loader))
        await asyncio.sleep(0)
        self.assertEqual(calls, 1)
        release.set()
        await asyncio.gather(first, second)
        self.assertEqual(calls, 1)

        stored = await self.cache.get_or_load(KEY_STOP_LIST, _TTL, loader)
        self.assertEqual(stored, {"n": 1})
        self.assertEqual(calls, 1)

    async def test_empty_success_is_cached(self) -> None:
        calls = 0

        async def loader() -> list[object]:
            nonlocal calls
            calls += 1
            return []

        first = await self.cache.get_or_load(KEY_STOP_LIST, _TTL, loader)
        second = await self.cache.get_or_load(KEY_STOP_LIST, _TTL, loader)

        self.assertEqual(first, [])
        self.assertIs(second, first)
        self.assertEqual(calls, 1)

    async def test_errors_are_not_cached(self) -> None:
        calls = 0

        async def loader() -> dict[str, int]:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise _iiko_error(500)
            return {"n": calls}

        with self.assertRaises(IikoError) as caught:
            await self.cache.get_or_load(KEY_MENUS, _TTL, loader)
        self.assertEqual(caught.exception.status, 500)

        payload = await self.cache.get_or_load(KEY_MENUS, _TTL, loader)
        self.assertEqual(payload, {"n": 2})
        self.assertEqual(calls, 2)

    async def test_stale_on_429_502_and_network_under_24h(self) -> None:
        async def seed() -> dict[str, str]:
            return {"ok": "yes"}

        await self.cache.get_or_load(KEY_MENUS, _TTL, seed)
        self.clock.advance(_TTL)

        async def fail_429() -> dict[str, str]:
            raise _iiko_error(429)

        async def fail_502() -> dict[str, str]:
            raise _iiko_error(502)

        async def fail_network() -> dict[str, str]:
            raise httpx.ConnectError("down")

        self.assertEqual(
            await self.cache.get_or_load(KEY_MENUS, _TTL, fail_429),
            {"ok": "yes"},
        )
        self.assertEqual(
            await self.cache.get_or_load(KEY_MENUS, _TTL, fail_502),
            {"ok": "yes"},
        )
        self.assertEqual(
            await self.cache.get_or_load(KEY_MENUS, _TTL, fail_network),
            {"ok": "yes"},
        )

        self.clock.advance(STALE_MAX_AGE_SECONDS - _TTL - 0.001)
        self.assertEqual(
            await self.cache.get_or_load(KEY_MENUS, _TTL, fail_429),
            {"ok": "yes"},
        )

    async def test_no_stale_after_24h(self) -> None:
        async def seed() -> dict[str, str]:
            return {"ok": "yes"}

        await self.cache.get_or_load(KEY_MENUS, _TTL, seed)
        self.clock.advance(STALE_MAX_AGE_SECONDS)

        async def fail_429() -> dict[str, str]:
            raise _iiko_error(429)

        with self.assertRaises(IikoError) as caught:
            await self.cache.get_or_load(KEY_MENUS, _TTL, fail_429)
        self.assertEqual(caught.exception.status, 429)

    async def test_no_stale_on_401_403_404(self) -> None:
        async def seed() -> dict[str, str]:
            return {"ok": "yes"}

        await self.cache.get_or_load(KEY_MENUS, _TTL, seed)
        self.clock.advance(_TTL)

        for status in (401, 403, 404):
            async def fail(status: int = status) -> dict[str, str]:
                raise _iiko_error(status)

            with self.assertRaises(IikoError) as caught:
                await self.cache.get_or_load(KEY_MENUS, _TTL, fail)
            self.assertEqual(caught.exception.status, status)

        async def still_cached() -> dict[str, str]:
            raise AssertionError("fresh payload must still be served")

        self.clock.now -= _TTL
        payload = await self.cache.get_or_load(KEY_MENUS, _TTL, still_cached)
        self.assertEqual(payload, {"ok": "yes"})

    async def test_refresh_retries_429_once_using_retry_after(self) -> None:
        calls = 0

        async def loader() -> dict[str, str]:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise _iiko_error(429, retry_after=7.5)
            return {"state": "fresh"}

        await self.cache.refresh(KEY_STOP_LIST, loader)
        payload = await self.cache.get_or_load(
            KEY_STOP_LIST,
            _TTL,
            loader,
        )

        self.assertEqual(self.sleep.delays, [7.5])
        self.assertEqual(payload, {"state": "fresh"})
        self.assertEqual(calls, 2)

    async def test_refresh_429_without_retry_after_uses_short_pause(self) -> None:
        calls = 0

        async def loader() -> dict[str, str]:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise _iiko_error(429)
            return {"state": "fresh"}

        await self.cache.refresh(KEY_STOP_LIST, loader)
        self.assertEqual(self.sleep.delays, [1.0])
        self.assertEqual(calls, 2)

    async def test_instances_do_not_share_payloads(self) -> None:
        other = create_iiko_cache()

        async def loader() -> dict[str, str]:
            return {"from": "first"}

        async def other_loader() -> dict[str, str]:
            return {"from": "second"}

        first = await self.cache.get_or_load(KEY_MENUS, _TTL, loader)
        second = await other.get_or_load(KEY_MENUS, _TTL, other_loader)
        self.assertEqual(first, {"from": "first"})
        self.assertEqual(second, {"from": "second"})

    async def test_transport_429_exposes_retry_after(self) -> None:
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                429,
                json={"errorDescription": "slow down"},
                headers={"Retry-After": "12"},
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with self.assertRaises(IikoError) as caught:
                await transport.post(
                    client,
                    "token-value",
                    _settings(),
                    "/api/1/organizations",
                    {},
                )

        self.assertEqual(caught.exception.status, 429)
        self.assertEqual(caught.exception.retry_after, 12.0)
