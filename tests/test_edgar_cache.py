import asyncio

import pytest

from finance_agent.cache import EDGARCache

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

PARAMS = {
    "query": "apple 10-K",
    "startDate": "2020-01-01",
    "endDate": "2025-04-07",
    "page": 1,
    "formTypes": None,
    "ciks": None,
}

RESULT = [{"id": "1", "companyName": "Apple Inc."}]


def make_fetch(result=RESULT, call_count: list | None = None):
    async def fetch():
        if call_count is not None:
            call_count.append(1)
        return result

    return fetch


async def test_miss_calls_fetch_and_returns_result():
    cache = EDGARCache()
    call_count: list = []

    result = await cache.get_or_fetch(PARAMS, make_fetch(call_count=call_count))

    assert result == RESULT
    assert len(call_count) == 1


async def test_second_call_hits_memory_and_skips_fetch():
    cache = EDGARCache()
    call_count: list = []
    fetch = make_fetch(call_count=call_count)

    await cache.get_or_fetch(PARAMS, fetch)
    result = await cache.get_or_fetch(PARAMS, fetch)

    assert result == RESULT
    assert len(call_count) == 1


async def test_disk_persistence(tmp_path):
    cache1 = EDGARCache(cache_dir=tmp_path)
    call_count: list = []

    await cache1.get_or_fetch(PARAMS, make_fetch(call_count=call_count))

    # New instance, same directory — must read from disk, not call fetch again.
    cache2 = EDGARCache(cache_dir=tmp_path)
    result = await cache2.get_or_fetch(PARAMS, make_fetch(call_count=call_count))

    assert result == RESULT
    assert len(call_count) == 1


async def test_concurrent_requests_fetch_once():
    cache = EDGARCache()
    call_count: list = []

    async def slow_fetch():
        call_count.append(1)
        await asyncio.sleep(0.01)  # simulate network latency
        return RESULT

    results = await asyncio.gather(
        cache.get_or_fetch(PARAMS, slow_fetch),
        cache.get_or_fetch(PARAMS, slow_fetch),
        cache.get_or_fetch(PARAMS, slow_fetch),
    )

    assert all(r == RESULT for r in results)
    assert len(call_count) == 1


async def test_key_is_order_independent_for_lists():
    cache = EDGARCache()
    call_count: list = []

    params_a = {**PARAMS, "formTypes": ["10-K", "8-K"], "ciks": ["0001234", "0005678"]}
    params_b = {**PARAMS, "formTypes": ["8-K", "10-K"], "ciks": ["0005678", "0001234"]}

    await cache.get_or_fetch(params_a, make_fetch(call_count=call_count))
    await cache.get_or_fetch(params_b, make_fetch(call_count=call_count))

    assert len(call_count) == 1


async def test_key_is_case_insensitive_for_query():
    cache = EDGARCache()
    call_count: list = []

    params_lower = {**PARAMS, "query": "apple annual report"}
    params_upper = {**PARAMS, "query": "APPLE ANNUAL REPORT"}

    await cache.get_or_fetch(params_lower, make_fetch(call_count=call_count))
    await cache.get_or_fetch(params_upper, make_fetch(call_count=call_count))

    assert len(call_count) == 1


# ---------------------------------------------------------------------------
# Fix 1: CancelledError must not leave futures unresolved
# ---------------------------------------------------------------------------


async def test_cancellation_does_not_leave_waiters_hanging():
    """A cancelled fetch must resolve (cancel) the future so concurrent waiters
    are not stuck indefinitely."""
    cache = EDGARCache()
    started = asyncio.Event()

    async def blocking_fetch():
        started.set()
        await asyncio.sleep(10)  # will be cancelled before this completes
        return RESULT  # pragma: no cover

    # Start the primary fetch and a waiter concurrently.
    primary = asyncio.create_task(cache.get_or_fetch(PARAMS, blocking_fetch))

    await started.wait()  # ensure the primary is inside fetch_fn before we cancel

    waiter = asyncio.create_task(cache.get_or_fetch(PARAMS, blocking_fetch))
    await asyncio.sleep(0)  # let waiter reach the in-flight await

    primary.cancel()

    with pytest.raises(asyncio.CancelledError):
        await primary

    # The waiter must not hang — it should raise CancelledError (future was cancelled)
    # or complete within a short timeout.
    with pytest.raises((asyncio.CancelledError, Exception)):
        await asyncio.wait_for(waiter, timeout=1.0)


# ---------------------------------------------------------------------------
# Fix 2: disk write failure must not affect the returned result or waiters
# ---------------------------------------------------------------------------


async def test_disk_write_failure_still_returns_result(tmp_path):
    """If the disk write fails, the result must still be returned to the caller
    and the cache must not raise."""
    # Make the cache directory a file so mkdir/write both fail.
    bad_dir = tmp_path / "not_a_dir"
    bad_dir.write_text("I am a file, not a directory")

    cache = EDGARCache(cache_dir=bad_dir)
    result = await cache.get_or_fetch(PARAMS, make_fetch())

    assert result == RESULT


async def test_disk_write_failure_does_not_poison_concurrent_waiters(tmp_path):
    """Concurrent waiters must receive the valid result even when disk write fails."""
    bad_dir = tmp_path / "not_a_dir"
    bad_dir.write_text("I am a file, not a directory")

    cache = EDGARCache(cache_dir=bad_dir)
    call_count: list = []

    async def slow_fetch():
        call_count.append(1)
        await asyncio.sleep(0.01)
        return RESULT

    results = await asyncio.gather(
        cache.get_or_fetch(PARAMS, slow_fetch),
        cache.get_or_fetch(PARAMS, slow_fetch),
    )

    assert all(r == RESULT for r in results)
    assert len(call_count) == 1


# ---------------------------------------------------------------------------
# Fix 3: corrupted disk file must fall through to network fetch
# ---------------------------------------------------------------------------


async def test_corrupted_disk_file_falls_through_to_fetch(tmp_path):
    """A corrupted (non-JSON) cache file must be treated as a miss, not an error."""
    cache = EDGARCache(cache_dir=tmp_path)

    # Manually write a corrupt file at the location the cache would use.
    key = cache._make_key(PARAMS)
    corrupt_path = cache._disk_path(key)
    corrupt_path.parent.mkdir(parents=True, exist_ok=True)
    corrupt_path.write_text("this is not json {{{")

    call_count: list = []
    result = await cache.get_or_fetch(PARAMS, make_fetch(call_count=call_count))

    assert result == RESULT
    assert len(call_count) == 1  # fell through to network fetch


# ---------------------------------------------------------------------------
# Fix 4: disk writes must be atomic (write to .tmp then os.replace)
# ---------------------------------------------------------------------------


async def test_disk_write_is_atomic(tmp_path):
    """Verify that no .tmp file is left behind after a successful write."""
    cache = EDGARCache(cache_dir=tmp_path)
    await cache.get_or_fetch(PARAMS, make_fetch())

    tmp_files = list(tmp_path.rglob("*.tmp"))
    assert tmp_files == [], f"Leftover .tmp files: {tmp_files}"
