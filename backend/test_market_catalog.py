import os
import tempfile

from market_catalog import filter_catalog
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
        catalog_store.upsert_market_catalog("kalshi", [{"id": "old"}], "crawl-1")
        catalog_store.upsert_market_catalog("kalshi", [{"id": "new"}], "crawl-2")
        assert {m["id"] for m in catalog_store.list_market_catalog("kalshi")} == {"old", "new"}
        catalog_store.finish_market_catalog_crawl("kalshi", "crawl-2")
        assert [m["id"] for m in catalog_store.list_market_catalog("kalshi")] == ["new"]
