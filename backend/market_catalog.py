import asyncio
import os
import uuid
from datetime import datetime, timezone
from typing import Any

import kalshi
import polymarket_data
from store import store


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return default


async def _with_deadline(iterator, timeout_seconds: int):
    deadline = asyncio.get_running_loop().time() + timeout_seconds
    async_iterator = iterator.__aiter__()
    while True:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise TimeoutError(f"catalog crawl exceeded {timeout_seconds} seconds")
        try:
            yield await asyncio.wait_for(anext(async_iterator), timeout=remaining)
        except StopAsyncIteration:
            return


class MarketCatalog:
    def __init__(self) -> None:
        self.interval_seconds = _env_int("MARKET_CATALOG_REFRESH_SECONDS", 900)
        self.crawl_timeout_seconds = _env_int("MARKET_CATALOG_CRAWL_TIMEOUT_SECONDS", 1800)
        self.count_drop_warning_percent = min(99, _env_int("MARKET_CATALOG_COUNT_DROP_WARNING_PERCENT", 50))
        self._task: asyncio.Task | None = None
        self._refresh_tasks: dict[str, asyncio.Task | None] = {"polymarket": None, "kalshi": None}
        self._status: dict[str, dict[str, Any]] = {
            "polymarket": {},
            "kalshi": {},
        }

    async def start(self) -> None:
        if not self._task or self._task.done():
            self._task = asyncio.create_task(self._loop())

    async def shutdown(self) -> None:
        tasks = [task for task in [self._task, *self._refresh_tasks.values()] if task and not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _loop(self) -> None:
        while True:
            await asyncio.gather(
                self.request_refresh("polymarket"), self.request_refresh("kalshi"),
                return_exceptions=True,
            )
            await asyncio.sleep(self.interval_seconds)

    async def request_refresh(self, venue: str) -> dict[str, Any]:
        """Start one crawl per venue, or attach to the crawl already in progress."""
        if venue not in self._refresh_tasks:
            raise ValueError(f"unsupported venue: {venue}")
        task = self._refresh_tasks[venue]
        if task and not task.done():
            return self.status()["venues"][venue]
        task = asyncio.create_task(self._run_refresh(venue))
        self._refresh_tasks[venue] = task
        # Yield once so callers immediately receive the assigned crawl id/status.
        await asyncio.sleep(0)
        return self.status()["venues"][venue]

    async def refresh(self, venue: str) -> dict[str, Any]:
        """Compatibility helper used by tests and jobs that need to await completion."""
        await self.request_refresh(venue)
        task = self._refresh_tasks[venue]
        if task:
            return await task
        return self.status()["venues"][venue]

    async def _run_refresh(self, venue: str) -> dict[str, Any]:
        page_iterator = polymarket_data.iter_market_catalog_pages if venue == "polymarket" else kalshi.iter_market_catalog_pages
        started_at = _utc_now()
        crawl_id = uuid.uuid4().hex
        store.start_market_catalog_crawl(venue, crawl_id)
        self._status[venue] = {
            "crawlId": crawl_id, "running": True, "complete": False,
            "startedAt": started_at, "count": 0, "pages": 0, "error": None,
        }
        try:
            previous_count = store.market_catalog_count(venue)
            count = pages = duplicate_count = invalid_count = 0
            complete = False
            seen: set[str] = set()
            previous_page = 0
            async for markets, pages, complete in _with_deadline(page_iterator(), self.crawl_timeout_seconds):
                if pages <= previous_page:
                    raise RuntimeError("catalog pagination did not advance")
                previous_page = pages
                unique_markets = []
                for market in markets:
                    market_id = str(market.get("id") or "")
                    if not market_id:
                        invalid_count += 1
                    elif market_id in seen:
                        duplicate_count += 1
                    else:
                        seen.add(market_id)
                        unique_markets.append(market)
                count += store.upsert_market_catalog(venue, unique_markets, crawl_id)
                metrics = {
                    "pages": pages, "raw_count": count + duplicate_count + invalid_count,
                    "accepted_count": count, "duplicate_count": duplicate_count,
                    "invalid_count": invalid_count,
                }
                store.update_market_catalog_crawl(crawl_id, **metrics)
                self._status[venue] = {**self._status[venue], "count": count, **metrics}
            if not complete:
                raise RuntimeError("catalog crawl ended before the terminal cursor")
            if count == 0:
                raise RuntimeError("exhaustive crawl returned no markets")
            warning = None
            if previous_count >= 100 and count * 100 < previous_count * (100 - self.count_drop_warning_percent):
                drop = round((1 - (count / previous_count)) * 100)
                warning = f"catalog count dropped {drop}% from the previous successful snapshot"
            store.finish_market_catalog_crawl(venue, crawl_id)
            self._status[venue] = {
                **self._status[venue], "running": False, "complete": True,
                "finishedAt": _utc_now(), "error": None, "warning": warning,
            }
        except asyncio.CancelledError:
            store.fail_market_catalog_crawl(venue, crawl_id, "crawl cancelled")
            raise
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            store.fail_market_catalog_crawl(venue, crawl_id, error)
            self._status[venue] = {
                **self._status[venue], "running": False, "complete": False,
                "finishedAt": _utc_now(), "error": error,
            }
        return self._status[venue]

    def status(self) -> dict[str, Any]:
        venues = {}
        for venue, memory_status in self._status.items():
            latest = store.latest_market_catalog_crawl(venue) or {}
            durable_status = {
                "crawlId": latest.get("crawl_id"),
                "running": latest.get("status") == "running",
                "complete": latest.get("status") == "succeeded",
                "startedAt": latest.get("started_at"),
                "finishedAt": latest.get("finished_at"),
                "pages": latest.get("pages", 0),
                "count": latest.get("accepted_count", 0),
                "rawCount": latest.get("raw_count", 0),
                "duplicateCount": latest.get("duplicate_count", 0),
                "invalidCount": latest.get("invalid_count", 0),
                "error": latest.get("error"),
            } if latest else {}
            venues[venue] = {**durable_status, **memory_status, "storedCount": store.market_catalog_count(venue)}
        return {
            "refreshIntervalSeconds": self.interval_seconds,
            "venues": venues,
        }


market_catalog = MarketCatalog()


def filter_catalog(markets: list[dict], *, search: str = "", end_date_min: str = "", end_date_max: str = "", volume_min: float = 0, liquidity_min: float = 0) -> list[dict]:
    needle = search.strip().casefold()
    fields = ("title", "event_title", "subtitle", "id", "category", "series_ticker")
    filtered = []
    for market in markets:
        end_date = str(market.get("end_date") or "")
        if end_date_min and (not end_date or end_date[:10] < end_date_min[:10]):
            continue
        if end_date_max and (not end_date or end_date[:10] > end_date_max[:10]):
            continue
        if float(market.get("volume") or 0) < volume_min or float(market.get("liquidity") or 0) < liquidity_min:
            continue
        if needle and not any(needle in str(market.get(field) or "").casefold() for field in fields):
            continue
        filtered.append(market)
    return sorted(filtered, key=lambda market: float(market.get("volume") or 0), reverse=True)
