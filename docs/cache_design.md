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

Key = SHA-256 of canonical JSON (dict with sorted keys). Files stored at `<cache_dir>/<MAX_END_DATE>/<2-char prefix>/<full-hash>.json`.

Subdirectory by `MAX_END_DATE` makes it trivial to wipe stale entries when the date advances.

## Invalidation

None needed. All queries are clamped to `MAX_END_DATE`, so results are permanently valid. When `MAX_END_DATE` advances in code, old entries become unreachable (new subdir); no explicit deletion required.

## Implementation

**Single class** `EDGARCache(cache_dir: Path | None)`:
- `_memory: dict[str, list]` — always present
- `_in_flight: dict[str, asyncio.Future]` — thundering herd guard, always present
- `_cache_dir: Path | None` — `None` skips all disk I/O

**Lookup order**: memory → in-flight (await) → disk (if configured) → network.
On a miss: create a Future in `_in_flight`, fetch, populate both layers, resolve the Future.

**`EDGARSearch` always receives an `EDGARCache` instance** — no `None` guard needed at call sites.

## Scope of the cache object

**Process-scoped singleton**: one `EDGARCache` is constructed in `get_agent.py` and shared across all parallel agent instances. This maximises deduplication under `--parallelism N` — a query fetched by one agent is immediately available to all others.

## Disk format

One JSON file per cache entry (the raw `list[dict]` result). Human-readable; easy to inspect or selectively delete.
