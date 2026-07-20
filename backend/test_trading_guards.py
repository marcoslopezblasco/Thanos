import asyncio
from decimal import Decimal

import pytest

import bot_engine
import polymarket_data
import trading
from arb_math import calc_trade, calc_trade_for_contracts, poly_fee_per_contract
from bot_engine import BotController
from trading import (
    CloseTradeRequest,
    LiquidityMiss,
    OpenTradeRequest,
    PreTradePriceMoveError,
    PolymarketTradingRestricted,
    PendingPolymarketOrderError,
    _apply_edge_aware_open_caps,
    _can_retry_open_after_liquidity_rejection,
    _execute_open_trade_sync,
    _kalshi_exception_from_response,
)


class _AcceptedPolyOrder:
    ok = True
    order_id = "poly-order-1"
    status = "delayed"
    making_amount = "3000000"
    taking_amount = "10000000"
    trade_ids = ()
    transactions_hashes = ()

    def model_dump(self, mode="json"):
        return {"orderID": self.order_id, "status": self.status}


class _ResolvedPolyOrder:
    def __init__(self, matched="10", status="ORDER_STATUS_MATCHED"):
        self.size_matched = Decimal(matched)
        self.status = status


def test_delayed_poly_order_resolves_by_order_id_without_balance_wait(monkeypatch):
    updates = []

    class FakeStore:
        def update_execution_order(self, intent_id, **updates_value):
            updates.append((intent_id, updates_value))

    class FakeClient:
        def get_order(self, *, order_id):
            assert order_id == "poly-order-1"
            return _ResolvedPolyOrder()

    monkeypatch.setattr(trading, "store", FakeStore())
    response = trading._poly_sdk_order_response(
        _AcceptedPolyOrder(), filled_shares=Decimal("10"), price=Decimal("0.30"), action="buy"
    )

    resolved = trading._resolve_poly_order(
        FakeClient(), response, "intent-1", "market-1", Decimal("10")
    )

    assert resolved["status"] == "matched"
    assert resolved["resolved_from"] == "order_status"
    assert updates[-1][1]["state"] == "matched"


def test_unresolved_poly_order_stays_pending_and_is_not_a_liquidity_miss(monkeypatch):
    states = []

    class FakeStore:
        def update_execution_order(self, _intent_id, **updates_value):
            states.append(updates_value["state"])

    class FakeClient:
        def get_order(self, *, order_id):
            raise RuntimeError("index not ready")

    monkeypatch.setattr(trading, "store", FakeStore())
    monkeypatch.setenv("POLYMARKET_DELAYED_ORDER_TIMEOUT_SECONDS", "0")
    response = trading._poly_sdk_order_response(
        _AcceptedPolyOrder(), filled_shares=Decimal("10"), price=Decimal("0.30"), action="buy"
    )

    with pytest.raises(PendingPolymarketOrderError, match="retry and unwind are locked"):
        trading._resolve_poly_order(FakeClient(), response, "intent-1", "market-1", Decimal("10"))

    assert states[-1] == "pending"


def test_background_inventory_verification_preserves_matched_state(monkeypatch):
    updates = []

    class FakeStore:
        def update_execution_order(self, intent_id, **values):
            updates.append((intent_id, values))

    monkeypatch.setattr(trading, "store", FakeStore())
    monkeypatch.setattr(
        trading,
        "_poly_token_balance_with_client",
        lambda _client, _token_id: Decimal("6"),
    )

    trading._verify_poly_buy_inventory(object(), "token-1", Decimal("6"), "intent-1")

    assert updates[-1][1]["state"] == "matched"
    assert updates[-1][1]["details"]["inventoryVerified"] is True


def test_background_inventory_lag_does_not_make_matched_order_ambiguous(monkeypatch):
    updates = []

    class FakeStore:
        def update_execution_order(self, intent_id, **values):
            updates.append((intent_id, values))

    monkeypatch.setattr(trading, "store", FakeStore())
    monkeypatch.setattr(
        trading,
        "_poly_token_balance_with_client",
        lambda _client, _token_id: Decimal("0"),
    )
    monkeypatch.setattr(trading.time, "sleep", lambda _seconds: None)

    trading._verify_poly_buy_inventory(object(), "token-1", Decimal("6"), "intent-1")

    assert updates[-1][1]["state"] == "matched"
    assert updates[-1][1]["details"]["inventoryVerified"] is False
    assert updates[-1][1]["details"]["inventoryVerificationPending"] is True


def test_exact_share_price_rounds_up_to_marketable_cent_precise_cost():
    price = trading._poly_exact_share_limit_price(
        Decimal("0.041"), Decimal("5"), Decimal("0.22")
    )

    assert price == Decimal("0.042")
    assert price * Decimal("5") == Decimal("0.21")


def test_exact_share_price_rejects_when_precision_would_break_edge_cap():
    with pytest.raises(LiquidityMiss, match="cent-precise"):
        trading._poly_exact_share_limit_price(
            Decimal("0.041"), Decimal("5"), Decimal("0.205")
        )


def test_execution_health_blocks_on_unresolved_polymarket_order(monkeypatch):
    class FakeStore:
        def list_positions(self, status=None):
            return []

        def list_pending_execution_orders(self, venue=None):
            return [{"intentId": "intent-1", "state": "pending"}]

        def get_state(self, key, default=None):
            return {"passedAt": "2026-07-19T00:00:00+00:00"} if key == "live_execution_smoke" else default

        def list_logs(self, limit=300):
            return []

    monkeypatch.setattr(bot_engine, "store", FakeStore())
    monkeypatch.setattr(bot_engine, "polymarket_open_blocker", lambda: None)

    health = BotController()._execution_health({"require_execution_smoke_test": True})

    assert health["canOpenLiveTrades"] is False
    assert health["modeBlockers"] == ["1 unresolved Polymarket order(s) require reconciliation"]


def test_duplicate_poly_submission_is_blocked_while_original_is_pending(monkeypatch):
    class FakeStore:
        def list_pending_execution_orders(self, venue=None):
            return [{
                "intentId": "intent-1", "orderId": "order-1", "marketId": "market-1",
                "tokenId": "token-1", "state": "delayed",
            }]

    monkeypatch.setattr(trading, "store", FakeStore())

    with pytest.raises(PendingPolymarketOrderError, match="duplicate submission blocked"):
        trading._assert_no_pending_poly_order("token-1")


def _close_req(**updates):
    base = {
        "poly_id": "poly",
        "kalshi_id": "kalshi",
        "poly_action": "NO",
        "kalshi_action": "YES",
        "contracts": Decimal("6"),
        "min_poly_price": Decimal("0.70"),
        "min_kalshi_price": Decimal("0.20"),
        "min_total_proceeds": Decimal("5.40"),
        "execution_strategy": "concurrent_fok",
    }
    base.update(updates)
    return CloseTradeRequest(**base)


def test_close_preflight_blocks_phantom_poly_inventory(monkeypatch):
    monkeypatch.setattr(trading, "_poly_token_balance", lambda *_args: Decimal("0"))
    monkeypatch.setattr(trading, "_kalshi_position_contracts", lambda *_args: Decimal("6"))
    with pytest.raises(RuntimeError, match="Polymarket inventory 0"):
        trading._verify_close_inventory(_close_req(), Decimal("6"))


def test_kalshi_close_uses_inventory_verified_fallback(monkeypatch):
    monkeypatch.setattr(
        trading,
        "_place_kalshi_sell",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("invalid_order")),
    )
    monkeypatch.setattr(trading, "_kalshi_position_contracts", lambda *_args: Decimal("6"))
    monkeypatch.setattr(
        trading,
        "_place_kalshi_offset",
        lambda *_args, **_kwargs: {"fill_count": "6.00", "order_id": "close-order"},
    )
    result = trading._place_kalshi_sell_with_verified_fallback(
        "kalshi", "YES", Decimal("6"), Decimal("0.20")
    )
    assert result["fallback"] == "verified_exact_opposite_fok"
    assert result["verifiedExposureBefore"] == "6"


def _open_req(**updates):
    base = {
        "poly_id": "poly",
        "kalshi_id": "kalshi",
        "poly_action": "YES",
        "kalshi_action": "NO",
        "contracts": Decimal("10"),
        "max_poly_price": Decimal("0.30"),
        "max_kalshi_price": Decimal("0.60"),
        "max_total_cost": Decimal("9.00"),
        "max_leg_slippage": Decimal("0.02"),
        "allow_shrink": True,
        "poly_fee": Decimal("0"),
        "kalshi_fee": Decimal("0"),
        "min_net_edge": Decimal("0.05"),
        "allow_edge_aware_caps": True,
    }
    base.update(updates)
    return OpenTradeRequest(**base)


def test_edge_aware_caps_adjust_when_fresh_edge_survives():
    req = _open_req()
    adjusted, guard = _apply_edge_aware_open_caps(
        req,
        {"yes_ask": 0.31},
        {"no_ask": 0.62},
    )

    assert adjusted.max_poly_price == Decimal("0.320")
    assert adjusted.max_kalshi_price == Decimal("0.62")
    assert adjusted.max_total_cost == Decimal("9.400000")
    assert guard is not None
    assert guard["reason"] == "edge_aware_cap_adjustment"


def test_edge_aware_caps_use_polymarket_fee_schedule_over_flat_fallback():
    req = _open_req(poly_fee=Decimal("0.99"))

    adjusted, guard = _apply_edge_aware_open_caps(
        req,
        {"yes_ask": 0.31, "poly_fee_info": {"rate": 0.02, "exponent": 1, "source": "clob_fd"}},
        {"no_ask": 0.62},
    )

    assert adjusted.max_poly_price == Decimal("0.320")
    assert guard is not None
    assert guard["polyFeeSource"] == "clob_fd"


def test_edge_aware_caps_reject_when_fresh_edge_falls_below_threshold():
    req = _open_req(max_kalshi_price=Decimal("0.64"))

    with pytest.raises(PreTradePriceMoveError, match="Fresh net edge"):
        _apply_edge_aware_open_caps(
            req,
            {"yes_ask": 0.31},
            {"no_ask": 0.65},
        )


def test_price_move_does_not_enter_liquidity_shrink_retry():
    req = _open_req()
    exc = PreTradePriceMoveError("Kalshi", "NO", Decimal("0.42"), Decimal("0.36"))

    assert not _can_retry_open_after_liquidity_rejection(exc, req)


def test_only_typed_liquidity_miss_enters_shrink_retry():
    req = _open_req()

    assert _can_retry_open_after_liquidity_rejection(LiquidityMiss("FOK liquidity vanished"), req)
    assert not _can_retry_open_after_liquidity_rejection(RuntimeError("Kalshi FOK could not fill"), req)
    assert not _can_retry_open_after_liquidity_rejection(LiquidityMiss("FOK liquidity vanished"), req.model_copy(update={"allow_shrink": False}))


def test_polymarket_fee_schedule_overrides_flat_fee_math():
    poly = {
        "yes_ask": 0.40,
        "no_ask": 0.60,
        "poly_fee_info": {"rate": 0.02, "exponent": 1, "source": "clob_fd"},
    }
    kalshi = {"yes_ask": 0.42, "no_ask": 0.58}

    assert poly_fee_per_contract(0.40, 0.99, poly) == pytest.approx(0.0048)

    trade = calc_trade(poly, kalshi, 100, 0.99, 0, "kalshi_yes")
    assert trade is not None
    assert trade["direction"] == "A"
    assert trade["netEdge"] == pytest.approx(0.0152)
    assert trade["polyFeeSource"] == "clob_fd"

    fixed = calc_trade_for_contracts("A", 0.40, 0.58, 10, 0.99, 0, "kalshi_yes", poly_market=poly)
    assert fixed is not None
    assert fixed["polyFeesPaid"] == pytest.approx(0.048)


def test_polymarket_fees_disabled_overrides_fallback_fee():
    assert poly_fee_per_contract(0.40, 0.02, {"fees_enabled": False}) == 0


def test_kalshi_resting_volume_error_maps_to_liquidity_miss():
    exc = _kalshi_exception_from_response(
        400,
        '{"error":{"code":"fill_or_kill_insufficient_resting_volume","message":"not enough resting volume"}}',
    )

    assert isinstance(exc, LiquidityMiss)


def test_kalshi_unwind_falls_back_to_verified_exact_offset(monkeypatch):
    async def markets(_tickers):
        return [{"no_bid": 0.94}]

    monkeypatch.setattr(
        trading.kalshi_data,
        "fetch_markets_by_tickers",
        markets,
    )
    monkeypatch.setattr(
        trading,
        "_place_kalshi_sell",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("Kalshi HTTP 400: invalid_order - invalid order")),
    )
    monkeypatch.setattr(trading, "_kalshi_position_contracts", lambda _ticker: Decimal("-6"))
    monkeypatch.setattr(
        trading,
        "_place_kalshi_offset",
        lambda *_args, **_kwargs: {"ok": True, "fill_count": "6.00"},
    )

    result = trading._try_unwind_kalshi("TICKER", "NO", Decimal("6"))

    assert result["ok"] is True
    assert result["fallback"] == "verified_exact_opposite_fok"
    assert result["verifiedExposureBefore"] == "-6"


def test_kalshi_unwind_does_not_offset_unverified_exposure(monkeypatch):
    async def markets(_tickers):
        return [{"no_bid": 0.94}]

    monkeypatch.setattr(
        trading.kalshi_data,
        "fetch_markets_by_tickers",
        markets,
    )
    monkeypatch.setattr(
        trading,
        "_place_kalshi_sell",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("invalid_order")),
    )
    monkeypatch.setattr(trading, "_kalshi_position_contracts", lambda _ticker: Decimal("-2"))

    result = trading._try_unwind_kalshi("TICKER", "NO", Decimal("6"))

    assert result["ok"] is False
    assert "does not cover" in result["error"]


def test_bot_treats_pre_submit_price_move_as_recoverable():
    exc = PreTradePriceMoveError("Kalshi", "NO", Decimal("0.42"), Decimal("0.36"))

    assert BotController._is_recoverable_open_miss(exc)
    assert BotController._is_recoverable_open_miss(LiquidityMiss("FOK liquidity vanished"))
    assert BotController._is_recoverable_open_miss(ValueError("Kalshi NO ask moved to 0.42, above max 0.36"))
    assert not BotController._is_recoverable_open_miss(RuntimeError("Kalshi leg failed after Polymarket fill"))


def test_execution_health_blocks_new_opens_when_polymarket_geoblocked(monkeypatch):
    class FakeStore:
        def list_positions(self, status=None):
            return []

        def get_state(self, key, default=None):
            if key == "live_execution_smoke":
                return {"passedAt": "2026-07-10T00:00:00+00:00"}
            return default

        def list_logs(self, limit=300):
            return []

    monkeypatch.setattr(bot_engine, "store", FakeStore())
    monkeypatch.setattr(
        bot_engine,
        "polymarket_open_blocker",
        lambda: {"reason": "polymarket_geoblock", "message": "Polymarket live opens are blocked from US/IA"},
    )

    health = BotController()._execution_health(
        {"require_execution_smoke_test": True, "block_live_trading_on_one_sided": True}
    )

    assert health["canEnterLiveMode"] is True
    assert health["canOpenLiveTrades"] is False
    assert health["openBlockers"] == ["Polymarket live opens are blocked from US/IA"]


def test_execution_health_fails_closed_on_standby(monkeypatch):
    class FakeStore:
        def list_positions(self, status=None):
            return []

        def get_state(self, key, default=None):
            if key == "live_execution_smoke":
                return {"passedAt": "2026-07-10T00:00:00+00:00"}
            return default

        def list_logs(self, limit=300):
            return []

    monkeypatch.setattr(bot_engine, "store", FakeStore())
    monkeypatch.setattr(bot_engine, "polymarket_open_blocker", lambda: None)
    monkeypatch.setattr(bot_engine, "is_primary_node", lambda: False)
    monkeypatch.setattr(
        bot_engine,
        "primary_required_message",
        lambda action: f"{action} is disabled on ARBITROLY_NODE_ROLE=standby",
    )

    health = BotController()._execution_health(
        {"require_execution_smoke_test": True, "block_live_trading_on_one_sided": True}
    )

    assert health["canEnterLiveMode"] is False
    assert health["canOpenLiveTrades"] is False
    assert health["modeBlockers"] == ["Live bot mode is disabled on ARBITROLY_NODE_ROLE=standby"]


def test_execution_health_warns_but_allows_opens_for_one_sided_by_default(monkeypatch):
    class FakeStore:
        def list_positions(self, status=None):
            return [
                {
                    "id": "one-sided",
                    "status": "open",
                    "executionMode": "live",
                    "recoveryState": "terminal_one_sided",
                }
            ]

        def get_state(self, key, default=None):
            if key == "live_execution_smoke":
                return {"passedAt": "2026-07-10T00:00:00+00:00"}
            return default

        def list_logs(self, limit=300):
            return []

    monkeypatch.setattr(bot_engine, "store", FakeStore())
    monkeypatch.setattr(bot_engine, "polymarket_open_blocker", lambda: None)

    health = BotController()._execution_health({"require_execution_smoke_test": True})

    assert health["canEnterLiveMode"] is True
    assert health["canOpenLiveTrades"] is True
    assert health["openBlockers"] == []
    assert health["warnings"] == [
        "1 one-sided live position(s) require recovery, settlement, or manual intervention"
    ]


def test_execution_health_can_still_block_on_one_sided_when_enabled(monkeypatch):
    class FakeStore:
        def list_positions(self, status=None):
            return [
                {
                    "id": "one-sided",
                    "status": "open",
                    "executionMode": "live",
                    "recoveryState": "terminal_one_sided",
                }
            ]

        def get_state(self, key, default=None):
            if key == "live_execution_smoke":
                return {"passedAt": "2026-07-10T00:00:00+00:00"}
            return default

        def list_logs(self, limit=300):
            return []

    monkeypatch.setattr(bot_engine, "store", FakeStore())
    monkeypatch.setattr(bot_engine, "polymarket_open_blocker", lambda: None)

    health = BotController()._execution_health(
        {"require_execution_smoke_test": True, "block_live_trading_on_one_sided": True}
    )

    assert health["canOpenLiveTrades"] is False
    assert health["openBlockers"] == [
        "1 one-sided live position(s) require recovery, settlement, or manual intervention"
    ]


def test_execution_health_rejection_message_names_blocker():
    message = BotController._execution_health_block_message(
        {
            "blockers": [
                "1 one-sided live position(s) require recovery, settlement, or manual intervention",
                "Polymarket live opens are blocked from US/IA",
            ]
        }
    )

    assert message == (
        "New live opens blocked: "
        "1 one-sided live position(s) require recovery, settlement, or manual intervention; "
        "Polymarket live opens are blocked from US/IA"
    )


def test_sync_open_records_leg_timing(monkeypatch):
    monkeypatch.setattr(trading, "_remember_poly_market_tokens", lambda market: None)
    monkeypatch.setattr(trading, "_ensure_polymarket_open_allowed", lambda: None)
    monkeypatch.setattr(trading, "_place_poly_buy", lambda *args: {"ok": True, "venue": "poly"})
    monkeypatch.setattr(trading, "_place_kalshi_buy", lambda *args: {"ok": True, "venue": "kalshi"})
    req = _open_req(first_venue="polymarket", allow_edge_aware_caps=False)

    result = _execute_open_trade_sync(
        req,
        {"yes_ask": 0.30, "liquidity": 100},
        {"no_ask": 0.60, "liquidity": 200},
    )

    timing = result["timing"]
    assert timing["executionStrategy"] == "sequential"
    assert timing["firstVenue"] == "polymarket"
    assert timing["polyOrderMs"] >= 0
    assert timing["kalshiOrderMs"] >= 0
    assert timing["syncTotalMs"] >= timing["preSubmitValidationMs"]


def test_open_geoblock_preflight_blocks_before_kalshi_first(monkeypatch):
    calls = []

    def blocked():
        calls.append("geoblock")
        raise PolymarketTradingRestricted("Polymarket live opens are blocked from US")

    monkeypatch.setattr(trading, "_remember_poly_market_tokens", lambda market: None)
    monkeypatch.setattr(trading, "_ensure_polymarket_open_allowed", blocked)
    monkeypatch.setattr(trading, "_place_kalshi_buy", lambda *args: calls.append("kalshi") or {"ok": True})
    req = _open_req(first_venue="kalshi", allow_edge_aware_caps=False)

    with pytest.raises(PolymarketTradingRestricted, match="blocked"):
        _execute_open_trade_sync(
            req,
            {"yes_ask": 0.30, "liquidity": 100},
            {"no_ask": 0.60, "liquidity": 200},
        )

    assert calls == ["geoblock"]


def test_auto_open_sends_thinner_kalshi_leg_first(monkeypatch):
    calls = []

    monkeypatch.setattr(trading, "_remember_poly_market_tokens", lambda market: None)
    monkeypatch.setattr(trading, "_ensure_polymarket_open_allowed", lambda: None)
    monkeypatch.setattr(trading, "_place_poly_buy", lambda *args: calls.append("poly") or {"ok": True, "venue": "poly"})
    monkeypatch.setattr(trading, "_place_kalshi_buy", lambda *args: calls.append("kalshi") or {"ok": True, "venue": "kalshi"})
    req = _open_req(first_venue="auto", allow_edge_aware_caps=False)

    result = _execute_open_trade_sync(
        req,
        {"yes_ask": 0.30, "liquidity": 10_000},
        {"no_ask": 0.60, "liquidity": 1},
    )

    assert result["first_venue"] == "kalshi"
    assert calls == ["kalshi", "poly"]


def test_liquidity_guard_sets_auto_open_first_venue_from_thin_depth(monkeypatch):
    async def fake_depth(*args, **kwargs):
        return {
            "source": "websocket-cache",
            "poly_fee_source": "fallback",
            "A": {
                "max_shares": 20,
                "leg_a": "poly_yes",
                "leg_b": "kalshi_no",
                "leg_a_available": 100,
                "leg_b_available": 12,
                "thin_leg": "kalshi_no",
            },
        }

    monkeypatch.setattr(trading.market_stream, "analyse_depth", fake_depth)
    req = _open_req(first_venue="auto", allow_edge_aware_caps=False)

    guarded, guard = asyncio.run(
        trading._guard_open_trade_liquidity(
            req,
            {"yes_ask": 0.30},
            {"no_ask": 0.60},
        )
    )

    assert guarded.first_venue == "kalshi"
    assert guard["preferredFirstVenue"] == "kalshi"


def test_open_latency_summary_sums_chunk_timings():
    summary = BotController._summarize_open_latency(
        [
            {"timing": {"totalMs": 10, "polyOrderMs": 3, "kalshiOrderMs": 4, "firstVenue": "polymarket"}},
            {"timing": {"totalMs": 5, "polyOrderMs": 2, "kalshiOrderMs": 1, "retried": True, "firstVenue": "kalshi"}},
        ]
    )

    assert summary["chunks"] == 2
    assert summary["totalMs"] == 15
    assert summary["polyOrderMs"] == 5
    assert summary["kalshiOrderMs"] == 5
    assert summary["retried"]
    assert summary["firstVenue"] == "kalshi"


def test_balance_check_error_does_not_trip_circuit_breaker(monkeypatch):
    class FakeStore:
        def __init__(self):
            self.state = {"bot_consecutive_failures": 3}
            self.logs = []
            self.mode = "on"

        def get_state(self, key, default=None):
            return self.state.get(key, default)

        def set_state(self, key, value):
            self.state[key] = value

        def log(self, level, event_type, message, data=None):
            self.logs.append({"level": level, "eventType": event_type, "message": message, "data": data or {}})

        def set_bot_mode(self, mode):
            self.mode = mode
            return {"mode": mode}

    fake_store = FakeStore()
    monkeypatch.setattr(bot_engine, "store", fake_store)
    monkeypatch.setattr(BotController, "_notify", lambda *args, **kwargs: None)
    controller = BotController()
    summary = {"errorCount": 0, "errors": []}

    asyncio.run(
        controller._record_error(
            {"max_consecutive_failures": 3, "stop_on_api_error": True},
            summary,
            "balance_check_failed",
            "One or both balances returned errors",
            {"polymarket": {"error": "CLOB auth failed"}, "kalshi": {"available": 58.25}},
            count_failure=False,
            trip_on_api_error=False,
            log_level="warning",
            notify=False,
        )
    )

    assert fake_store.state["bot_consecutive_failures"] == 3
    assert fake_store.mode == "on"
    assert summary["errorCount"] == 1
    assert [item["eventType"] for item in summary["errors"]] == ["balance_check_failed"]
    assert fake_store.logs[0]["level"] == "warning"


def test_polymarket_balance_uses_funder_wallet_before_legacy_proxy(monkeypatch):
    env = {
        "POLYMARKET_PRIVATE_KEY": "private",
        "POLYMARKET_FUNDER_ADDRESS": "funder-wallet",
        "POLYMARKET_PROXY": "legacy-proxy",
    }
    calls = []

    def fake_env(*names):
        return next((env[name] for name in names if env.get(name)), "")

    def fake_sdk_balance(private_key, wallet):
        calls.append((private_key, wallet))
        return {"total": 12.5, "available": 12.5, "reserved": 0.0, "source": "polymarket_sdk"}

    monkeypatch.setattr(polymarket_data, "_env", fake_env)
    monkeypatch.setattr(polymarket_data, "_fetch_balance_with_secure_client", fake_sdk_balance)

    result = asyncio.run(polymarket_data.fetch_balance())

    assert result["total"] == 12.5
    assert result["source"] == "polymarket_sdk"
    assert calls == [("private", "funder-wallet")]


def test_polymarket_balance_preserves_sdk_error_without_static_creds(monkeypatch):
    env = {"POLYMARKET_PRIVATE_KEY": "private"}

    def fake_env(*names):
        return next((env[name] for name in names if env.get(name)), "")

    monkeypatch.setattr(polymarket_data, "_env", fake_env)
    monkeypatch.setattr(
        polymarket_data,
        "_fetch_balance_with_secure_client",
        lambda private_key, wallet: {"error": "SDK balance failed: invalid wallet"},
    )

    result = asyncio.run(polymarket_data.fetch_balance())

    assert result == {"error": "SDK balance failed: invalid wallet"}


def test_targeted_scan_rescopes_positions_after_store_reload(monkeypatch):
    pair = {
        "id": "pair-a",
        "polyId": "poly-a",
        "kalshiId": "kalshi-a",
        "polyTitle": "Poly A",
        "kalshiTitle": "Kalshi A",
    }
    position_a = {"id": "pos-a", "polyId": "poly-a", "kalshiId": "kalshi-a", "status": "open"}
    position_b = {"id": "pos-b", "polyId": "poly-b", "kalshiId": "kalshi-b", "status": "open"}

    class FakeStore:
        def list_whitelisted_pairs(self):
            return [pair]

        def list_positions(self, status=None):
            return [position_a, position_b]

    observed = {}

    async def fake_get_pair_markets(poly_ids, kalshi_ids):
        observed["fetched"] = {"poly": list(poly_ids), "kalshi": list(kalshi_ids)}
        return (
            [{"id": "poly-a", "yes_bid": 0.5, "yes_ask": 0.51, "no_bid": 0.49, "no_ask": 0.5}],
            [{"id": "kalshi-a", "yes_bid": 0.5, "yes_ask": 0.51, "no_bid": 0.49, "no_ask": 0.5}],
        )

    async def no_circuit_breaker(self, settings, summary):
        return False

    async def no_recoveries(self, settings, summary, open_positions, poly_by_id, kalshi_by_id, allow_execute):
        observed["recovery_positions"] = [position["id"] for position in open_positions]

    async def record_closes(self, settings, summary, open_positions, poly_by_id, kalshi_by_id, allow_execute):
        observed["close_positions"] = [position["id"] for position in open_positions]

    async def no_analog_recoveries(self, settings, summary, pairs, open_positions, poly_by_id, kalshi_by_id, allow_execute):
        return None

    async def no_opens(self, settings, summary, pairs, open_positions, poly_by_id, kalshi_by_id, allow_execute):
        return None

    monkeypatch.setattr(bot_engine, "store", FakeStore())
    monkeypatch.setattr(bot_engine.market_stream, "get_pair_markets", fake_get_pair_markets)
    monkeypatch.setattr(BotController, "_circuit_breaker_hit", no_circuit_breaker)
    monkeypatch.setattr(BotController, "_evaluate_recoveries", no_recoveries)
    monkeypatch.setattr(BotController, "_evaluate_closes", record_closes)
    monkeypatch.setattr(BotController, "_evaluate_analog_recoveries", no_analog_recoveries)
    monkeypatch.setattr(BotController, "_evaluate_opens", no_opens)
    monkeypatch.setattr(BotController, "_finish_scan", lambda self, started_at, summary: None)

    controller = BotController()
    summary = asyncio.run(
        controller._run_scan(
            {"mode": "on"},
            allow_execute=True,
            trigger="market_update",
            market_change={"changed": True, "all": False, "polyIds": ["poly-a"], "kalshiIds": []},
        )
    )

    assert summary["targeted"] is True
    assert observed["fetched"] == {"poly": ["poly-a"], "kalshi": ["kalshi-a"]}
    assert observed["recovery_positions"] == ["pos-a"]
    assert observed["close_positions"] == ["pos-a"]
