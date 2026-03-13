import asyncio
import hashlib
import json
import logging
import os
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


class EDGARCache:
    """Two-tier cache for EDGARSearch results: in-memory (always) + optional disk persistence.

    The in-memory layer deduplicates requests within a process run.
    The disk layer persists results across runs when cache_dir is provided.
    An in-flight guard prevents redundant concurrent fetches for the same key.
    """

    def __init__(self, cache_dir: Path | None = None) -> None:
        self._memory: dict[str, list] = {}
        self._in_flight: dict[str, asyncio.Future[list]] = {}
        self._cache_dir = cache_dir

    def _make_key(self, params: dict[str, Any]) -> str:
        normalized: dict[str, Any] = {
            "query": params["query"].strip().lower(),
            "startDate": params["startDate"],
            "endDate": params["endDate"],
            "page": params["page"],
            "formTypes": sorted(params["formTypes"]) if params["formTypes"] else [],
            "ciks": sorted(params["ciks"]) if params["ciks"] else [],
        }
        canonical = json.dumps(normalized, sort_keys=True)
        return hashlib.sha256(canonical.encode()).hexdigest()

    def _disk_path(self, key: str) -> Path:
        assert self._cache_dir is not None
        return self._cache_dir / key[:2] / f"{key}.json"

    def _read_from_disk(self, key: str) -> list | None:
        """Return the cached result from disk, or None if missing or unreadable.

        Any I/O or parse error is logged as a warning and treated as a cache miss
        so the caller falls through to a fresh network fetch (fix 3).
        """
        path = self._disk_path(key)
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text())
        except Exception:
            logger.warning("EDGARCache: unreadable cache file %s, treating as miss", path)
            return None

    def _write_to_disk(self, key: str, result: list) -> None:
        """Persist result to disk using an atomic rename (fix 4).

        Any I/O error is logged as a warning and silently ignored so that a disk
        problem never surfaces as a request failure (fix 2).
        """
        path = self._disk_path(key)
        tmp = path.with_suffix(".tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(result))
            os.replace(tmp, path)  # atomic on POSIX
        except Exception:
            logger.warning("EDGARCache: failed to write cache file %s, continuing without disk cache", path)
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass

    async def get_or_fetch(
        self,
        params: dict[str, Any],
        fetch_fn: Callable[[], Coroutine[Any, Any, list]],
    ) -> list:
        key = self._make_key(params)

        # 1. Memory hit
        if key in self._memory:
            return self._memory[key]

        # 2. In-flight: another coroutine is already fetching this key
        if key in self._in_flight:
            return await self._in_flight[key]

        # 3. Disk hit (falls through to network on any read/parse error)
        if self._cache_dir:
            result = self._read_from_disk(key)
            if result is not None:
                self._memory[key] = result
                return result

        # 4. Miss: fetch from network
        future: asyncio.Future[list] = asyncio.get_running_loop().create_future()
        self._in_flight[key] = future
        try:
            result = await fetch_fn()
            self._memory[key] = result
            # Resolve the future before touching disk: the future represents data
            # availability, which is independent of whether persistence succeeds (fix 2).
            future.set_result(result)
            if self._cache_dir:
                self._write_to_disk(key, result)  # best-effort; errors are logged, not raised
            return result
        except BaseException as exc:  # includes CancelledError (fix 1)
            future.set_exception(exc)
            raise
        finally:
            # Safety net: if an exception path somehow left the future unresolved
            # (e.g. future.set_exception itself raised), cancel it so waiters are
            # not stuck indefinitely (fix 1).
            if not future.done():
                future.cancel()
            self._in_flight.pop(key, None)
