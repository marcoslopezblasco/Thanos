import asyncio
import os
import tempfile

import market_catalog as catalog_module
from market_catalog import MarketCatalog, filter_catalog
from store import Store


def test_filter_catalog_searches_candidate_and_event_identity():
    markets = [{
        "id": "KXBALLONDOR-26-LMES",
        "title": "Lionel Messi",
        "event_title": "Who will win the Ballon d'Or in 2026?",
        "subtitle": "Lionel Messi",
        "category": "Sports",
        "volume": 10,
        "liquidity": 2,
        "end_date": "2026-12-31T04:59:00Z",
    }]
    assert filter_catalog(markets, search="ballon") == markets
    assert filter_catalog(markets, search="messi") == markets
    assert filter_catalog(markets, search="KXBALLONDOR") == markets


def test_catalog_only_tombstones_after_completed_crawl():
    with tempfile.TemporaryDirectory() as directory:
        catalog_store = Store(os.path.join(directory, "catalog.sqlite3"))
        catalog_store.start_market_catalog_crawl("kalshi", "crawl-1")
        catalog_store.upsert_market_catalog("kalshi", [{"id": "old"}], "crawl-1")
        assert catalog_store.list_market_catalog("kalshi") == []
        catalog_store.finish_market_catalog_crawl("kalshi", "crawl-1")

        catalog_store.start_market_catalog_crawl("kalshi", "crawl-2")
        catalog_store.upsert_market_catalog("kalshi", [{"id": "new"}], "crawl-2")
        assert [m["id"] for m in catalog_store.list_market_catalog("kalshi")] == ["old"]
        catalog_store.finish_market_catalog_crawl("kalshi", "crawl-2")
        assert [m["id"] for m in catalog_store.list_market_catalog("kalshi")] == ["new"]


def test_failed_catalog_crawl_preserves_last_successful_snapshot():
    with tempfile.TemporaryDirectory() as directory:
        catalog_store = Store(os.path.join(directory, "catalog.sqlite3"))
        catalog_store.start_market_catalog_crawl("polymarket", "good")
        catalog_store.upsert_market_catalog("polymarket", [{"id": "current"}], "good")
        catalog_store.finish_market_catalog_crawl("polymarket", "good")
        catalog_store.start_market_catalog_crawl("polymarket", "failed")
        catalog_store.upsert_market_catalog("polymarket", [{"id": "partial"}], "failed")
        catalog_store.fail_market_catalog_crawl("polymarket", "failed", "timeout")
        assert [m["id"] for m in catalog_store.list_market_catalog("polymarket")] == ["current"]


def test_sql_filters_before_limit():
    with tempfile.TemporaryDirectory() as directory:
        catalog_store = Store(os.path.join(directory, "catalog.sqlite3"))
        catalog_store.start_market_catalog_crawl("kalshi", "crawl")
        markets = [{"id": f"high-{index}", "title": "Other", "volume": 100_000 - index} for index in range(5001)]
        markets.append({"id": "needle", "title": "Unique searchable proposition", "volume": 1})
        catalog_store.upsert_market_catalog("kalshi", markets, "crawl")
        catalog_store.finish_market_catalog_crawl("kalshi", "crawl")
        results, total = catalog_store.search_market_catalog("kalshi", search="unique searchable", limit=10)
        assert total == 1
        assert [market["id"] for market in results] == ["needle"]


def test_refresh_requests_attach_to_one_running_crawl(monkeypatch):
    with tempfile.TemporaryDirectory() as directory:
        catalog_store = Store(os.path.join(directory, "catalog.sqlite3"))
        release = asyncio.Event()
        starts = 0

        async def pages():
            nonlocal starts
            starts += 1
            await release.wait()
            yield [{"id": "one"}], 1, True

        monkeypatch.setattr(catalog_module, "store", catalog_store)
        monkeypatch.setattr(catalog_module.polymarket_data, "iter_market_catalog_pages", pages)

        async def scenario():
            catalog = MarketCatalog()
            first = await catalog.request_refresh("polymarket")
            second = await catalog.request_refresh("polymarket")
            assert first["crawlId"] == second["crawlId"]
            release.set()
            await catalog.refresh("polymarket")

        asyncio.run(scenario())
        assert starts == 1
