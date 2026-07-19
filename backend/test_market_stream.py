import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from market_stream import MarketStream


def test_polymarket_empty_book_side_clears_stale_quote():
    stream = MarketStream()
    stream._poly_markets["market"] = {
        "id": "market",
        "yes_ask": 0.54,
        "yes_bid": 0.53,
        "no_ask": 0.47,
        "no_bid": 0.46,
    }
    stream._poly_market_tokens["market"] = {"YES": "yes", "NO": "no"}
    stream._poly_token_map.update({"yes": ("market", "YES"), "no": ("market", "NO")})
    stream._poly_books["yes"] = {"asks": [], "bids": []}
    stream._poly_books["no"] = {"asks": [(0.47, 10)], "bids": [(0.46, 10)]}

    stream._touch_poly_market_for_token("yes", source="websocket")

    market = stream._poly_markets["market"]
    assert market["yes_ask"] == 0
    assert market["yes_bid"] == 0
    assert market["best_ask"] == 0
    assert market["best_bid"] == 0


def test_kalshi_empty_book_side_clears_stale_implied_quote():
    stream = MarketStream()
    stream._kalshi_markets["ticker"] = {
        "id": "ticker",
        "yes_ask": 0.20,
        "yes_bid": 0.19,
        "no_ask": 0.81,
        "no_bid": 0.80,
    }
    stream._kalshi_books["ticker"] = {"yes": [], "no": []}

    stream._touch_kalshi_market_from_book("ticker", source="websocket")

    market = stream._kalshi_markets["ticker"]
    assert market["yes_ask"] == 0
    assert market["yes_bid"] == 0
    assert market["no_ask"] == 0
    assert market["no_bid"] == 0
    assert market["best_ask"] == 0
    assert market["best_bid"] == 0


def test_kalshi_reconnect_regenerates_auth_headers(monkeypatch):
    stream = MarketStream()
    generated = []

    def fake_headers(method, path):
        generated.append((method, path))
        return {"signature": str(len(generated))}

    class FakeSocket:
        async def send(self, _message):
            return None

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise RuntimeError("disconnect")

        async def close(self):
            return None

    async def fake_connect(_url, headers=None):
        if len(generated) >= 2:
            raise asyncio.CancelledError
        return FakeSocket()

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr("market_stream.kalshi_data._build_auth_headers", fake_headers)
    monkeypatch.setattr(stream, "_connect_ws", fake_connect)
    monkeypatch.setattr("market_stream.asyncio.sleep", no_sleep)

    try:
        asyncio.run(stream._kalshi_loop(["ticker"]))
    except asyncio.CancelledError:
        pass

    assert generated == [
        ("GET", "/trade-api/ws/v2"),
        ("GET", "/trade-api/ws/v2"),
    ]


def test_execution_snapshot_uses_fresh_synchronized_cache_without_rest(monkeypatch):
    stream = MarketStream()
    now = datetime.now(timezone.utc).isoformat()
    stream._poly_markets["poly"] = {"id": "poly", "live_updated_at": now, "live_source": "websocket"}
    stream._kalshi_markets["kalshi"] = {"id": "kalshi", "live_updated_at": now, "live_source": "websocket"}

    async def fail_refresh(*_args):
        raise AssertionError("fresh synchronized books must not use REST")

    monkeypatch.setattr(stream, "refresh_pair_books", fail_refresh)
    poly, kalshi, meta = asyncio.run(
        stream.execution_pair_snapshot("poly", "kalshi", max_age_ms=1000, max_skew_ms=100)
    )

    assert poly["id"] == "poly"
    assert kalshi["id"] == "kalshi"
    assert meta["exactBookRefresh"] is False


def test_execution_snapshot_refreshes_only_exact_books_when_stale(monkeypatch):
    stream = MarketStream()
    old = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
    stream._poly_markets["poly"] = {"id": "poly", "live_updated_at": old, "live_source": "websocket"}
    stream._kalshi_markets["kalshi"] = {"id": "kalshi", "live_updated_at": old, "live_source": "websocket"}
    refreshed = []

    async def exact_refresh(poly_id, kalshi_id):
        refreshed.append((poly_id, kalshi_id))
        now = datetime.now(timezone.utc).isoformat()
        stream._poly_markets[poly_id]["live_updated_at"] = now
        stream._kalshi_markets[kalshi_id]["live_updated_at"] = now

    monkeypatch.setattr(stream, "refresh_pair_books", exact_refresh)
    _, _, meta = asyncio.run(
        stream.execution_pair_snapshot("poly", "kalshi", max_age_ms=1000, max_skew_ms=100)
    )

    assert refreshed == [("poly", "kalshi")]
    assert meta["exactBookRefresh"] is True


def test_execution_snapshot_fails_closed_when_exact_refresh_misses_budget(monkeypatch):
    stream = MarketStream()
    old = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
    stream._poly_markets["poly"] = {"id": "poly", "live_updated_at": old}
    stream._kalshi_markets["kalshi"] = {"id": "kalshi", "live_updated_at": old}

    async def ineffective_refresh(*_args):
        return None

    monkeypatch.setattr(stream, "refresh_pair_books", ineffective_refresh)
    with pytest.raises(ValueError, match="latency budget"):
        asyncio.run(stream.execution_pair_snapshot("poly", "kalshi", max_age_ms=1000, max_skew_ms=100))
