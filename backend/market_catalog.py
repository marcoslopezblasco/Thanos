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


class MarketCatalog:
    def __init__(self) -> None:
        self.interval_seconds = _env_int("MARKET_CATALOG_REFRESH_SECONDS", 900)
        self._task: asyncio.Task | None = None
        self._locks = {"polymarket": asyncio.Lock(), "kalshi": asyncio.Lock()}
        self._status: dict[str, dict[str, Any]] = {
            "polymarket": {},
            "kalshi": {},
        }

    async def start(self) -> None:
        if not self._task or self._task.done():
            self._task = asyncio.create_task(self._loop())

    async def shutdown(self) -> None:
        if not self._task:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass

    async def _loop(self) -> None:
        while True:
            await asyncio.gather(self.refresh("polymarket"), self.refresh("kalshi"), return_exceptions=True)
            await asyncio.sleep(self.interval_seconds)

    async def refresh(self, venue: str) -> dict[str, Any]:
        page_iterator = polymarket_data.iter_market_catalog_pages if venue == "polymarket" else kalshi.iter_market_catalog_pages
        async with self._locks[venue]:
            started_at = _utc_now()
            self._status[venue] = {**self._status[venue], "running": True, "startedAt": started_at}
            crawl_id = uuid.uuid4().hex
            try:
                count = 0
                pages = 0
                complete = False
                async for markets, pages, complete in page_iterator():
                    count += store.upsert_market_catalog(venue, markets, crawl_id)
                    self._status[venue] = {
                        **self._status[venue],
                        "count": count,
                        "pages": pages,
                    }
                if complete and count == 0:
                    raise RuntimeError("exhaustive crawl returned no markets")
                if complete:
                    store.finish_market_catalog_crawl(venue, crawl_id)
                self._status[venue] = {
                    "running": False,
                    "complete": complete,
                    "count": count,
                    "pages": pages,
                    "startedAt": started_at,
                    "finishedAt": _utc_now(),
                    "error": None,
                }
            except Exception as exc:
                self._status[venue] = {
                    **self._status[venue],
                    "running": False,
                    "finishedAt": _utc_now(),
                    "error": f"{type(exc).__name__}: {exc}",
                }
            return self._status[venue]

    def status(self) -> dict[str, Any]:
        return {
            "refreshIntervalSeconds": self.interval_seconds,
            "venues": {
                venue: {**status, "storedCount": store.market_catalog_count(venue)}
                for venue, status in self._status.items()
            },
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
