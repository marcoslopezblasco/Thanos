import asyncio

import kalshi


class _FakeClient:
    def __init__(self, **_kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False


def test_normalize_market_keeps_parent_event_context_for_side_market():
    market = kalshi._normalize_market(
        {
            "ticker": "KXPM-ANDY",
            "event_ticker": "KXPM",
            "title": "Who will be the next UK Prime Minister?",
            "yes_sub_title": "Andy Burnham",
            "status": "active",
        },
        event_title="Who will be the next UK Prime Minister?",
        event_category="Politics",
    )

    assert market["title"] == "Who will be the next UK Prime Minister? — Andy Burnham"
    assert market["event_title"] == "Who will be the next UK Prime Minister?"
    assert market["subtitle"] == "Andy Burnham"


def test_normalize_market_does_not_duplicate_candidate_already_in_parent_title():
    assert kalshi._combined_market_title("Will Andy Burnham be PM?", "Andy Burnham") == "Will Andy Burnham be PM?"


def test_dated_search_uses_one_market_pagination_path(monkeypatch):
    calls = {"market_pages": 0, "events": 0, "windows": 0}

    async def fake_market_pages(_client, params, max_pages):
        calls["market_pages"] += 1
        assert max_pages == 5
        assert "max_close_ts" in params
        return [{"ticker": "DATED", "event_ticker": "EVENT", "status": "active"}], False

    async def fake_events(*_args, **_kwargs):
        calls["events"] += 1
        return [], {}

    async def fake_window(*_args, **_kwargs):
        calls["windows"] += 1
        return []

    async def fake_metadata(_client, tickers):
        assert tickers == ["EVENT"]
        return {"EVENT": {"title": "Event", "category": "Test"}}

    monkeypatch.setattr(kalshi.httpx, "AsyncClient", _FakeClient)
    monkeypatch.setattr(kalshi, "_fetch_market_pages", fake_market_pages)
    monkeypatch.setattr(kalshi, "_fetch_event_pages", fake_events)
    monkeypatch.setattr(kalshi, "_fetch_market_window", fake_window)
    monkeypatch.setattr(kalshi, "_fetch_event_metadata", fake_metadata)
    monkeypatch.setattr(kalshi, "_open_status", lambda _raw: True)
    monkeypatch.setattr(kalshi, "_normalize_market", lambda raw, **_kwargs: {"id": raw["ticker"], "volume": 0})
    monkeypatch.setattr(kalshi, "_passes_filters", lambda *_args, **_kwargs: True)

    result = asyncio.run(kalshi.fetch_all_markets(max_pages=5, end_date_max="2026-08-01"))

    assert result == [{"id": "DATED", "volume": 0}]
    assert calls == {"market_pages": 1, "events": 0, "windows": 0}
