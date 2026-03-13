# EDGAR Search Cache – Design Document

## Motivation

`EDGARSearch` POSTs to a rate-limited, paid external API. EDGAR filings are immutable and append-only, so any query whose `endDate` is in the past always returns the same result. Caching eliminates redundant requests across parallel agents and across repeated benchmark runs.

## Scope

Only `EDGARSearch` is cached. Other tools (`web_search`, `parse_html_page`) involve mutable or user-specific data and are out of scope.

## Cache tiers

| Configuration | Behavior |
|---|---|
| Default (no flag) | In-memory cache; deduplicates within a single process run |
| `--cache-dir <path>` | Adds a disk persistence layer; in-memory acts as write-through |

## Cache key

Derived from the **post-normalization** request parameters (i.e. after date clamping to `MAX_END_DATE` and list sorting):

- `query` (stripped, lowercased)
- `startDate`, `endDate`
- `page`
- `formTypes` (sorted)
- `ciks` (sorted)

Key = SHA-256 of canonical JSON (dict with sorted keys). Files stored at `<cache_dir>/<2-char prefix>/<full-hash>.json`.

Note: the design considered a `<MAX_END_DATE>` subdirectory for easy invalidation when the benchmark date advances, but this was not implemented — old keys simply become unreachable as the clamped `endDate` in the key changes.

## Invalidation

None needed. All queries are clamped to `MAX_END_DATE`, so results are permanently valid. When `MAX_END_DATE` advances in code, old entries become unreachable (new subdir); no explicit deletion required.

## Implementation

**Single class** `EDGARCache(cache_dir: Path | None)`:
- `_memory: dict[str, list]` — always present
- `_in_flight: dict[str, asyncio.Future]` — thundering herd guard, always present
- `_cache_dir: Path | None` — `None` skips all disk I/O

**Lookup order**: memory → in-flight (await) → disk (if configured) → network.

**On a miss**: create a Future in `_in_flight`, `await fetch_fn()`, populate memory, resolve the Future, then attempt the disk write as a best-effort side-effect. The Future is resolved before the disk write so that concurrent waiters receive the result regardless of disk outcome.

**Disk reads** are wrapped in a try/except; any error (missing file, corrupt JSON) is logged as a warning and treated as a cache miss, falling through to a fresh network fetch.

**Disk writes** use an atomic rename: write to `<hash>.tmp`, then `os.replace` to `<hash>.json`. Errors are logged as warnings and do not propagate to the caller.

**Exception handling**: `except BaseException` (not `Exception`) ensures `asyncio.CancelledError` is caught and the Future is resolved with the exception before propagating. A `finally` guard (`if not future.done(): future.cancel()`) covers any remaining edge case where the Future could be left pending.

**`EDGARSearch` always receives an `EDGARCache` instance** — no `None` guard needed at call sites.

## Scope of the cache object

**Process-scoped singleton**: one `EDGARCache` is constructed in `get_agent.py` and shared across all parallel agent instances. This maximises deduplication under `--parallelism N` — a query fetched by one agent is immediately available to all others.

## Disk format

One JSON file per cache entry (the raw `list[dict]` result). Human-readable; easy to inspect or selectively delete.

---

## Accepted trade-offs

### Exception cascading across parallel questions

When `fetch_fn()` raises after all retries, `future.set_exception(exc)` propagates that exception to every coroutine awaiting the future. A single flaky network request can therefore cause multiple parallel questions to fail with the same error, even though a fresh individual retry might have succeeded.

Accepted. Re-queuing waiting coroutines for individual retries would add significant complexity. For benchmark use, all affected questions can simply be re-run.

### Blocking disk I/O on the event loop

`path.read_text()`, `path.write_text()`, and `path.mkdir()` are synchronous calls executed on the asyncio event loop thread. Under high parallelism with a slow disk, these block all other coroutines for their duration.

Accepted for now. EDGAR result payloads are small JSON objects and disk access is infrequent relative to network calls. If this becomes measurable, the fix is `asyncio.to_thread(...)` or the `aiofiles` library.
