import asyncio
import math
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field

import kalshi as kalshi_data
import polymarket_data as poly_data
from arb_math import (
    calc_trade,
    calc_trade_for_contracts,
    calc_unrealized_pnl,
    compute_edges,
    direction_actions,
    hours_to_earliest_close,
    kalshi_fee,
    poly_fee_per_contract,
    position_from_trade,
    side_ask,
    side_bid,
)
from market_stream import market_stream
from node_role import is_primary_node, primary_required_message
from store import store, utc_now
from trading import (
    CloseTradeRequest,
    CounterpartFillRequest,
    LiquidityMiss,
    ExecutionSnapshotMiss,
    OneSidedOpenError,
    PendingPolymarketOrderError,
    OpenTradeRequest,
    RecoverableExecutionMiss,
    execute_close_trade,
    execute_counterpart_fill,
    execute_open_trade,
    min_poly_market_buy_contracts,
    polymarket_open_blocker,
)


BotMode = Literal["off", "test", "on"]
ExecutionStrategy = Literal["sequential", "concurrent_fok"]
_UNSET = object()
BOT_OPEN_LIQUIDITY_BUFFER = Decimal("0.50")
BOT_OPEN_MAX_ATTEMPTS = 2
BOT_OPEN_MISS_COOLDOWN_SECONDS = 45
BOT_OPEN_COOLDOWNS_STATE_KEY = "bot_open_pair_cooldowns"


class BotModeRequest(BaseModel):
    mode: BotMode


class BotSettingsUpdate(BaseModel):
    mode: BotMode | None = None
    scan_interval_seconds: float | None = Field(default=None, ge=1, le=3600)
    event_driven: bool | None = None
    event_debounce_ms: int | None = Field(default=None, ge=0, le=5000)
    open_enabled: bool | None = None
    close_enabled: bool | None = None
    min_net_edge: float | None = Field(default=None, ge=0, le=1)
    max_leg_slippage: float | None = Field(default=None, ge=0, le=0.5)
    fixed_trade_dollars: float | None = Field(default=None, gt=0)
    max_total_capital: float | None = Field(default=None, ge=0)
    max_open_positions: int | None = Field(default=None, ge=0)
    min_hours_to_close: float | None = Field(default=None, ge=0)
    poly_fee: float | None = Field(default=None, ge=0, le=1)
    kalshi_fee: float | None = Field(default=None, ge=0, le=1)
    take_profit_enabled: bool | None = None
    take_profit_pct: float | None = None
    stop_loss_enabled: bool | None = None
    stop_loss_pct: float | None = None
    spread_multiple_close_enabled: bool | None = None
    spread_multiple_close: float | None = Field(default=None, ge=1)
    close_before_close_enabled: bool | None = None
    close_before_close_hours: float | None = Field(default=None, ge=0)
    edge_reversion_enabled: bool | None = None
    close_edge_below_pct: float | None = None
    min_close_profit_pct: float | None = None
    max_daily_loss: float | None = Field(default=None, ge=0)
    max_daily_trades: int | None = Field(default=None, ge=0)
    max_consecutive_failures: int | None = Field(default=None, ge=0)
    stop_on_api_error: bool | None = None
    market_data_max_age_ms: int | None = Field(default=None, ge=100, le=60_000)
    execution_max_book_skew_ms: int | None = Field(default=None, ge=0, le=60_000)
    execution_exact_book_fallback: bool | None = None
    execution_latency_warn_ms: int | None = Field(default=None, ge=1, le=60_000)
    dynamic_minimum_sizing: bool | None = None
    balance_cache_seconds: float | None = Field(default=None, ge=0, le=300)
    execution_strategy: ExecutionStrategy | None = None
    settlement_reconciliation_enabled: bool | None = None
    settlement_reconciliation_interval_seconds: int | None = Field(default=None, ge=30, le=3600)
    require_execution_smoke_test: bool | None = None
    block_live_trading_on_one_sided: bool | None = None
    telegram_enabled: bool | None = None
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    notify_bot_status: bool | None = None
    notify_trade_opened: bool | None = None
    notify_trade_closed: bool | None = None
    notify_trade_failed: bool | None = None
    notify_circuit_breaker: bool | None = None


class BotController:
    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self._scan_lock = asyncio.Lock()
        self._last_mode: str | None = None
        self._warmup_complete = False
        self._balance_cache: tuple[float, dict[str, Any]] | None = None

    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._warmup_complete = False
        store.set_state("bot_warmup_complete", False)
        self._task = asyncio.create_task(self._loop())

    async def shutdown(self) -> None:
        if not self._task:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass

    def status(self) -> dict[str, Any]:
        settings = store.get_bot_settings()
        state = store.get_state("bot_runtime", {}) or {}
        return {
            "running": bool(self._task and not self._task.done()),
            "scanning": self._scan_lock.locked(),
            "warmupComplete": self._warmup_complete,
            "settings": self._public_settings(settings),
            "lastScanAt": state.get("lastScanAt"),
            "nextScanAt": state.get("nextScanAt"),
            "lastSummary": state.get("lastSummary") or {},
            "recentLogs": store.recent_logs(50),
            "dailyTradeCount": store.daily_trade_count(),
            "dailyRealizedPnl": store.daily_realized_pnl(),
            "consecutiveFailures": store.get_state("bot_consecutive_failures", 0) or 0,
            "marketData": market_stream.status(),
            "executionHealth": self._execution_health(settings),
        }

    async def set_mode(self, mode: BotMode) -> dict[str, Any]:
        settings_before = store.get_bot_settings()
        if mode == "on":
            health = self._execution_health(settings_before)
            if not health.get("canEnterLiveMode", health["canOpenLiveTrades"]):
                blockers = health.get("modeBlockers") or health["blockers"]
                message = "Live mode blocked by execution health gate: " + "; ".join(blockers)
                store.log("error", "execution_health_block", message, health)
                raise RuntimeError(message)
        settings = store.set_bot_mode(mode)
        self._warmup_complete = False
        store.set_state("bot_warmup_complete", False)
        store.set_state("bot_consecutive_failures", 0)
        store.log("info", "mode_changed", f"Bot mode set to {mode.upper()}", {"mode": mode})
        await self._notify(settings, "notify_bot_status", f"Bot mode set to {mode.upper()}")
        return self.status()

    def update_settings(self, update: BotSettingsUpdate) -> dict[str, Any]:
        updates = update.dict(exclude_none=True)
        mode_changed = "mode" in updates and updates["mode"] != store.get_bot_settings().get("mode")
        settings = store.update_bot_settings(updates)
        if mode_changed:
            self._warmup_complete = False
            store.set_state("bot_warmup_complete", False)
            store.set_state("bot_consecutive_failures", 0)
        store.log("info", "settings_updated", "Bot settings updated", {"keys": sorted(updates.keys())})
        return self.status()

    async def scan_once(self, trigger: str = "manual", market_change: dict[str, Any] | None = None) -> dict[str, Any]:
        async with self._scan_lock:
            settings = store.get_bot_settings()
            mode = settings["mode"]
            allow_execute = mode in ("test", "on") and self._warmup_complete
            summary = await self._run_scan(
                settings,
                allow_execute=allow_execute,
                trigger=trigger,
                market_change=market_change,
            )
            if mode in ("test", "on") and not self._warmup_complete:
                self._warmup_complete = True
                store.set_state("bot_warmup_complete", True)
                store.log(
                    "info",
                    "warmup_complete",
                    "Warm-up scan complete; bot execution is armed for the next scan.",
                    {},
                )
                await self._notify(
                    settings,
                    "notify_bot_status",
                    "Warm-up scan complete. Bot execution is armed for the next scan.",
                )
            return summary

    async def send_test_telegram(self) -> dict[str, Any]:
        settings = store.get_bot_settings()
        await self._send_telegram(settings, "Arbitroly bot Telegram test notification.")
        return {"status": "sent"}

    def mark_execution_smoke_passed(self, note: str = "") -> dict[str, Any]:
        payload = {"passedAt": utc_now(), "note": note}
        store.set_state("live_execution_smoke", payload)
        store.log("info", "execution_smoke_passed", "Live execution smoke test marked passed", payload)
        return self.status()

    async def _loop(self) -> None:
        trigger = "scheduled"
        market_change: dict[str, Any] | None = None
        sequence = int(market_stream.status().get("sequence") or 0)
        while True:
            settings = store.get_bot_settings()
            mode = settings["mode"]
            if mode != self._last_mode:
                self._last_mode = mode
                self._warmup_complete = False
                store.set_state("bot_warmup_complete", False)

            if mode == "off":
                self._set_runtime(next_scan_at=None)
                trigger = "scheduled"
                market_change = None
                sequence = int(market_stream.status().get("sequence") or sequence)
                await asyncio.sleep(1)
                continue

            await self.scan_once(trigger, market_change=market_change)
            interval = max(1.0, float(settings.get("scan_interval_seconds") or 5))
            next_scan_at = datetime.now(timezone.utc) + timedelta(seconds=interval)
            self._set_runtime(next_scan_at=next_scan_at.isoformat())
            if settings.get("event_driven", True):
                change = await market_stream.wait_for_change_after(sequence, timeout=interval)
                sequence = int(change.get("sequence") or sequence)
                if change.get("changed"):
                    debounce = max(0.0, float(settings.get("event_debounce_ms") or 0) / 1000.0)
                    if debounce > 0:
                        await asyncio.sleep(debounce)
                        extra = await market_stream.wait_for_change_after(sequence, timeout=0)
                        if extra.get("changed"):
                            change = self._merge_market_changes(change, extra)
                            sequence = int(change.get("sequence") or sequence)
                    trigger = "market_update"
                    market_change = change
                else:
                    trigger = "scheduled"
                    market_change = None
            else:
                await asyncio.sleep(interval)
                sequence = int(market_stream.status().get("sequence") or sequence)
                trigger = "scheduled"
                market_change = None

    async def _run_scan(
        self,
        settings: dict[str, Any],
        *,
        allow_execute: bool,
        trigger: str,
        market_change: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        started_at = utc_now()
        mode = settings["mode"]
        summary: dict[str, Any] = {
            "trigger": trigger,
            "mode": mode,
            "allowExecute": allow_execute,
            "pairsScanned": 0,
            "eligibleCount": 0,
            "rejectedCount": 0,
            "openedCount": 0,
            "closedCount": 0,
            "errorCount": 0,
            "openPositions": 0,
            "rejections": [],
            "eligible": [],
            "executions": [],
            "errors": [],
        }

        all_pairs = store.list_whitelisted_pairs()
        all_open_positions = store.list_positions("open")
        pairs, positions_to_close, targeted = self._scan_scope(all_pairs, all_open_positions, market_change)
        summary["pairsScanned"] = len(pairs)
        summary["totalPairs"] = len(all_pairs)
        summary["targeted"] = targeted
        summary["marketSequence"] = int((market_change or {}).get("sequence") or market_stream.status().get("sequence") or 0)
        summary["openPositions"] = len(all_open_positions)
        if targeted:
            summary["changedPolymarketMarkets"] = len(market_change.get("polyIds", []) if market_change else [])
            summary["changedKalshiMarkets"] = len(market_change.get("kalshiIds", []) if market_change else [])

        if await self._circuit_breaker_hit(settings, summary):
            self._finish_scan(started_at, summary)
            return summary

        if not pairs and not positions_to_close:
            self._finish_scan(started_at, summary)
            return summary

        poly_ids = sorted({p["polyId"] for p in pairs} | {p["polyId"] for p in positions_to_close})
        kalshi_ids = sorted({p["kalshiId"] for p in pairs} | {p["kalshiId"] for p in positions_to_close})

        try:
            poly_markets, kalshi_markets = await market_stream.get_pair_markets(poly_ids, kalshi_ids)
        except Exception as exc:
            await self._record_error(
                settings,
                summary,
                "market_fetch_failed",
                self._exception_message(exc, "Market fetch failed while refreshing live pair prices"),
                {
                    "exceptionType": exc.__class__.__name__,
                    "polyIds": len(poly_ids),
                    "kalshiIds": len(kalshi_ids),
                },
            )
            self._finish_scan(started_at, summary)
            return summary

        poly_by_id = {m["id"]: m for m in poly_markets}
        kalshi_by_id = {m["id"]: m for m in kalshi_markets}

        await self._evaluate_recoveries(settings, summary, positions_to_close, poly_by_id, kalshi_by_id, allow_execute)
        positions_to_close = self._scope_positions_for_market_change(store.list_positions("open"), market_change)
        await self._evaluate_closes(settings, summary, positions_to_close, poly_by_id, kalshi_by_id, allow_execute)
        all_open_positions = store.list_positions("open")
        await self._evaluate_analog_recoveries(settings, summary, pairs, all_open_positions, poly_by_id, kalshi_by_id, allow_execute)
        all_open_positions = store.list_positions("open")
        await self._evaluate_opens(settings, summary, pairs, all_open_positions, poly_by_id, kalshi_by_id, allow_execute)

        self._finish_scan(started_at, summary)
        return summary

    async def _evaluate_opens(
        self,
        settings: dict[str, Any],
        summary: dict[str, Any],
        pairs: list[dict[str, Any]],
        open_positions: list[dict[str, Any]],
        poly_by_id: dict[str, dict[str, Any]],
        kalshi_by_id: dict[str, dict[str, Any]],
        allow_execute: bool,
    ) -> None:
        if not settings.get("open_enabled", True):
            return

        health = self._execution_health(settings)
        summary["executionHealth"] = health
        if settings["mode"] == "on" and not health["canOpenLiveTrades"]:
            self._reject(
                summary,
                "execution_health",
                "execution_health_block",
                self._execution_health_block_message(health),
                health,
            )
            return

        balances = await self._fetch_balances(settings, summary) if settings["mode"] == "on" else None
        if settings["mode"] == "on" and balances is None:
            return
        capital_positions = [p for p in open_positions if self._counts_toward_capital_limit(settings, p)]
        open_slot_positions = [p for p in open_positions if self._counts_toward_open_position_limit(settings, p)]
        duplicate_positions = [p for p in open_positions if self._blocks_duplicate_pair_open(settings, p)]
        current_capital = sum(float(p.get("totalCapital") or 0) for p in capital_positions)
        open_count = len(open_slot_positions)

        pairs = sorted(
            pairs,
            key=lambda pair: self._candidate_net_edge(settings, pair, poly_by_id, kalshi_by_id),
            reverse=True,
        )
        for pair in pairs:
            pair_id = pair["id"]
            cooldown = self._open_pair_cooldown(pair_id)
            if cooldown:
                self._reject(
                    summary,
                    pair_id,
                    "execution_cooldown",
                    "Pair is cooling down after a recoverable live entry miss",
                    cooldown,
                )
                continue
            poly = poly_by_id.get(pair["polyId"])
            kalshi = kalshi_by_id.get(pair["kalshiId"])
            if not poly or not kalshi:
                self._reject(summary, pair_id, "missing_live_market", "Live market data unavailable")
                continue
            if any(p.get("polyId") == pair["polyId"] and p.get("kalshiId") == pair["kalshiId"] for p in duplicate_positions):
                self._reject(summary, pair_id, "already_open", "Pair already has an open dashboard position")
                continue
            if self._too_close_to_expiry(settings, poly, kalshi):
                self._reject(summary, pair_id, "near_expiry", "Market closes inside the configured minimum window")
                continue
            if open_count >= int(settings.get("max_open_positions") or 0):
                self._reject(summary, pair_id, "max_open_positions", "Maximum open position count reached")
                continue
            if current_capital + float(settings["fixed_trade_dollars"]) > float(settings["max_total_capital"]):
                self._reject(summary, pair_id, "max_total_capital", "Maximum deployed capital reached")
                continue

            trade = calc_trade(
                poly,
                kalshi,
                float(settings["fixed_trade_dollars"]),
                float(settings["poly_fee"]),
                float(settings["kalshi_fee"]),
                pair.get("yesMapping"),
            )
            if not trade:
                self._reject(summary, pair_id, "missing_prices", "Both directions lack complete ask prices")
                continue
            if trade["netEdge"] < float(settings["min_net_edge"]):
                self._reject(
                    summary,
                    pair_id,
                    "edge_below_threshold",
                    f"Best net edge {trade['netEdge'] * 100:.2f}% is below threshold",
                    {"netEdge": trade["netEdge"], "grossEdge": trade["grossEdge"]},
                )
                continue

            contracts = math.floor(float(trade["contracts"]))
            if contracts < 1:
                self._reject(summary, pair_id, "size_below_one_contract", "Fixed trade size rounds below 1 contract")
                continue
            min_poly_contracts = int(min_poly_market_buy_contracts(Decimal(str(trade["polyAsk"]))))
            if contracts < min_poly_contracts:
                if settings.get("dynamic_minimum_sizing", True):
                    contracts = min_poly_contracts
                else:
                    self._reject(
                        summary,
                        pair_id,
                        "size_below_polymarket_minimum",
                        (
                            "Fixed trade size is below the Polymarket $1 market-buy minimum "
                            f"({contracts} contracts, needs {min_poly_contracts})"
                        ),
                        {"contracts": contracts, "minContracts": min_poly_contracts, "polyAsk": trade["polyAsk"]},
                    )
                    continue

            depth_info = await self._depth_ok(settings, pair, trade, summary)
            if not depth_info:
                continue

            sized_trade = calc_trade_for_contracts(
                trade["direction"],
                trade["polyAsk"],
                trade["kalshiAsk"],
                contracts,
                float(settings["poly_fee"]),
                float(settings["kalshi_fee"]),
                pair.get("yesMapping"),
                poly_market=poly,
            )
            if not sized_trade:
                self._reject(summary, pair_id, "sizing_failed", "Could not calculate whole-contract trade")
                continue
            if current_capital + float(sized_trade["totalCost"]) > float(settings["max_total_capital"]):
                self._reject(summary, pair_id, "max_total_capital", "Dynamically sized trade exceeds maximum deployed capital")
                continue
            if balances and not self._balances_cover(balances, sized_trade):
                self._reject(summary, pair_id, "insufficient_balance", "Available balances cannot cover both legs")
                continue

            eligible = {
                "pairId": pair_id,
                "polyTitle": pair["polyTitle"],
                "kalshiTitle": pair["kalshiTitle"],
                "direction": sized_trade["direction"],
                "netEdgePct": sized_trade["netEdge"] * 100,
                "grossEdgePct": sized_trade["grossEdge"] * 100,
                "contracts": contracts,
                "depthMode": depth_info["mode"],
                "polyAsk": sized_trade["polyAsk"],
                "kalshiAsk": sized_trade["kalshiAsk"],
                "polyUpdatedAt": poly.get("live_updated_at"),
                "kalshiUpdatedAt": kalshi.get("live_updated_at"),
                "polySource": poly.get("live_source"),
                "kalshiSource": kalshi.get("live_source"),
                "marketSequence": summary.get("marketSequence"),
            }
            if depth_info["mode"] == "partial":
                eligible["partialDepthContracts"] = depth_info["bufferedContracts"]
            summary["eligible"].append(eligible)
            summary["eligibleCount"] += 1

            if not allow_execute:
                continue

            scan_sequence = int(summary.get("marketSequence") or 0)
            current_sequence = int(market_stream.status().get("sequence") or 0)
            if scan_sequence and current_sequence > scan_sequence:
                self._reject(
                    summary,
                    pair_id,
                    "candidate_obsolete",
                    "A newer order-book sequence arrived before submission; rescheduling from the latest books",
                    {"candidateSequence": scan_sequence, "currentSequence": current_sequence},
                )
                break

            try:
                position = await self._open_position(settings, pair, poly, kalshi, sized_trade)
                open_positions.append(position)
                capital_positions.append(position)
                open_slot_positions.append(position)
                duplicate_positions.append(position)
                open_count += 1
                current_capital += float(position.get("totalCapital") or 0)
                summary["openedCount"] += 1
                execution_type = "one_sided_recovery_open" if self._is_one_sided_recovery(position) else "open"
                summary["executions"].append(
                    {
                        "type": execution_type,
                        "pairId": pair_id,
                        "positionId": position["id"],
                        "contracts": position.get("contracts"),
                        "requestedContracts": position.get("requestedContracts", position.get("contracts")),
                        "remainingContracts": position.get("remainingContracts", 0),
                        **({"missingVenue": position.get("missingVenue")} if self._is_one_sided_recovery(position) else {}),
                    }
                )
                store.set_state("bot_consecutive_failures", 0)
            except Exception as exc:
                if self._is_recoverable_open_miss(exc):
                    self._record_recoverable_open_miss(summary, pair_id, exc)
                    continue
                await self._record_error(settings, summary, "trade_open_failed", str(exc), {"pairId": pair_id})

    @staticmethod
    def _candidate_net_edge(
        settings: dict[str, Any],
        pair: dict[str, Any],
        poly_by_id: dict[str, dict[str, Any]],
        kalshi_by_id: dict[str, dict[str, Any]],
    ) -> float:
        poly = poly_by_id.get(pair.get("polyId"))
        kalshi = kalshi_by_id.get(pair.get("kalshiId"))
        if not poly or not kalshi:
            return float("-inf")
        trade = calc_trade(
            poly,
            kalshi,
            float(settings["fixed_trade_dollars"]),
            float(settings["poly_fee"]),
            float(settings["kalshi_fee"]),
            pair.get("yesMapping"),
        )
        if not trade or trade.get("netEdge") is None:
            return float("-inf")
        return float(trade["netEdge"])

    async def _evaluate_recoveries(
        self,
        settings: dict[str, Any],
        summary: dict[str, Any],
        open_positions: list[dict[str, Any]],
        poly_by_id: dict[str, dict[str, Any]],
        kalshi_by_id: dict[str, dict[str, Any]],
        allow_execute: bool,
    ) -> None:
        for position in open_positions:
            if not self._is_one_sided_recovery(position):
                continue
            position_id = position.get("id", "")
            poly = poly_by_id.get(position.get("polyId"))
            kalshi = kalshi_by_id.get(position.get("kalshiId"))
            stop_eval = self._recovery_stop_eval(position, poly, kalshi)
            if stop_eval.get("stop"):
                if allow_execute:
                    if stop_eval.get("settlementTerminal"):
                        saved = self._mark_one_sided_terminal(position, stop_eval)
                    else:
                        saved = self._mark_one_sided_recovery_stopped(position, stop_eval)
                    summary["executions"].append(
                        {
                            "type": "one_sided_recovery_stopped",
                            "positionId": saved["id"],
                            "pairId": saved.get("pairId") or self._position_pair_id(saved),
                            "missingVenue": saved.get("missingVenue"),
                            "reason": stop_eval.get("reason"),
                        }
                    )
                else:
                    self._reject(
                        summary,
                        position_id,
                        "recovery_counterpart_terminal",
                        "Missing counterpart is no longer tradeable; recovery would stop",
                        stop_eval,
                    )
                continue
            if not poly or not kalshi:
                self._reject(summary, position_id, "missing_recovery_market", "Recovery market data unavailable")
                continue

            recovery_eval = self._counterpart_recovery_eval(settings, position, poly, kalshi)
            if not recovery_eval.get("ok"):
                self._reject(
                    summary,
                    position_id,
                    recovery_eval["code"],
                    recovery_eval["message"],
                    recovery_eval.get("data", {}),
                )
                continue

            summary["eligible"].append(
                {
                    "type": "counterpart_fill",
                    "positionId": position_id,
                    "pairId": position.get("pairId") or self._position_pair_id(position),
                    "missingVenue": position.get("missingVenue"),
                    "contracts": position.get("contracts"),
                    "netEdgePct": recovery_eval["trade"]["netEdge"] * 100,
                    "grossEdgePct": recovery_eval["trade"]["grossEdge"] * 100,
                }
            )
            summary["eligibleCount"] += 1
            if not allow_execute:
                continue

            try:
                completed = await self._fill_missing_counterpart(settings, position, poly, kalshi, recovery_eval)
                summary["openedCount"] += 1
                summary["executions"].append(
                    {
                        "type": "counterpart_fill",
                        "positionId": completed["id"],
                        "pairId": completed.get("pairId") or self._position_pair_id(completed),
                        "contracts": completed.get("contracts"),
                        "missingVenue": position.get("missingVenue"),
                    }
                )
                store.set_state("bot_consecutive_failures", 0)
            except Exception as exc:
                self._record_recoverable_counterpart_miss(summary, position_id, exc)

    async def _evaluate_analog_recoveries(
        self,
        settings: dict[str, Any],
        summary: dict[str, Any],
        pairs: list[dict[str, Any]],
        open_positions: list[dict[str, Any]],
        poly_by_id: dict[str, dict[str, Any]],
        kalshi_by_id: dict[str, dict[str, Any]],
        allow_execute: bool,
    ) -> None:
        if not settings.get("open_enabled", True):
            return

        for position in open_positions:
            if not self._is_analog_recovery_candidate(position):
                continue
            candidates: list[dict[str, Any]] = []
            for pair in pairs:
                poly = poly_by_id.get(pair.get("polyId"))
                kalshi = kalshi_by_id.get(pair.get("kalshiId"))
                if not poly or not kalshi:
                    continue
                if self._analog_pair_already_open(position, pair, open_positions):
                    continue
                analog_position = self._analog_recovery_position(position, pair, poly, kalshi)
                if not analog_position:
                    continue
                recovery_eval = self._counterpart_recovery_eval(settings, analog_position, poly, kalshi)
                if not recovery_eval.get("ok"):
                    continue
                candidates.append(
                    {
                        "pair": pair,
                        "position": analog_position,
                        "poly": poly,
                        "kalshi": kalshi,
                        "recovery": recovery_eval,
                        "netEdge": float(recovery_eval["trade"]["netEdge"]),
                    }
                )

            if not candidates:
                continue

            candidates.sort(key=lambda item: item["netEdge"], reverse=True)
            best = candidates[0]
            analog_position = best["position"]
            recovery_eval = best["recovery"]
            summary["eligible"].append(
                {
                    "type": "analog_counterpart_fill",
                    "positionId": position.get("id"),
                    "fromPairId": position.get("pairId") or self._position_pair_id(position),
                    "pairId": best["pair"].get("id"),
                    "missingVenue": position.get("missingVenue"),
                    "contracts": analog_position.get("contracts"),
                    "netEdgePct": recovery_eval["trade"]["netEdge"] * 100,
                    "grossEdgePct": recovery_eval["trade"]["grossEdge"] * 100,
                }
            )
            summary["eligibleCount"] += 1

            if not allow_execute:
                continue

            try:
                completed = await self._fill_missing_counterpart(
                    settings,
                    analog_position,
                    best["poly"],
                    best["kalshi"],
                    recovery_eval,
                )
                summary["openedCount"] += 1
                summary["executions"].append(
                    {
                        "type": "analog_counterpart_fill",
                        "positionId": completed["id"],
                        "fromPairId": position.get("pairId") or self._position_pair_id(position),
                        "pairId": completed.get("pairId") or self._position_pair_id(completed),
                        "contracts": completed.get("contracts"),
                        "missingVenue": position.get("missingVenue"),
                    }
                )
                open_positions.append(completed)
                store.set_state("bot_consecutive_failures", 0)
            except Exception as exc:
                self._record_recoverable_counterpart_miss(summary, str(position.get("id") or ""), exc)

    async def _evaluate_closes(
        self,
        settings: dict[str, Any],
        summary: dict[str, Any],
        open_positions: list[dict[str, Any]],
        poly_by_id: dict[str, dict[str, Any]],
        kalshi_by_id: dict[str, dict[str, Any]],
        allow_execute: bool,
    ) -> None:
        for position in open_positions:
            if self._is_unpaired_one_sided(position):
                continue
            poly = poly_by_id.get(position.get("polyId"))
            kalshi = kalshi_by_id.get(position.get("kalshiId"))
            if not poly or not kalshi:
                self._reject(summary, position.get("id", ""), "missing_position_market", "Position live data unavailable")
                continue
            if not settings.get("close_enabled", True):
                continue
            close_eval = self._close_reason(settings, position, poly, kalshi)
            if not close_eval:
                continue
            summary["eligible"].append(
                {
                    "type": "close",
                    "positionId": position["id"],
                    "reason": close_eval["reason"],
                    "unrealizedPct": close_eval["unrealized"]["pct"],
                    **({"spreadMultiple": close_eval["spreadMultiple"]} if "spreadMultiple" in close_eval else {}),
                }
            )
            summary["eligibleCount"] += 1
            if not allow_execute:
                continue
            try:
                closed = await self._close_position(settings, position, poly, kalshi, close_eval)
                summary["closedCount"] += 1
                summary["executions"].append({"type": "close", "positionId": closed["id"], "reason": close_eval["reason"]})
                store.set_state("bot_consecutive_failures", 0)
            except Exception as exc:
                if self._is_recoverable_close_miss(exc):
                    self._record_recoverable_close_miss(summary, position.get("id", ""), exc)
                    continue
                await self._record_error(
                    settings,
                    summary,
                    "trade_close_failed",
                    str(exc),
                    {"positionId": position.get("id")},
                )

    def _blocks_duplicate_pair_open(self, settings: dict[str, Any], position: dict[str, Any]) -> bool:
        if settings.get("mode") == "on" and position.get("executionMode") == "paper":
            return False
        return True

    def _counts_toward_capital_limit(self, settings: dict[str, Any], position: dict[str, Any]) -> bool:
        if settings.get("mode") == "on" and position.get("executionMode") == "paper":
            return False
        return position.get("status") == "open"

    def _counts_toward_open_position_limit(self, settings: dict[str, Any], position: dict[str, Any]) -> bool:
        if not self._counts_toward_capital_limit(settings, position):
            return False
        return not self._is_unpaired_one_sided(position)

    def _execution_health(self, settings: dict[str, Any]) -> dict[str, Any]:
        mode_blockers: list[str] = []
        open_blockers: list[str] = []
        warnings: list[str] = []
        if not is_primary_node():
            mode_blockers.append(primary_required_message("Live bot mode"))

        open_live = [
            position
            for position in store.list_positions("open")
            if position.get("executionMode") == "live"
        ]
        one_sided = [
            position
            for position in open_live
            if position.get("recoveryState") in {"one_sided", "recovery_stopped", "terminal_one_sided"}
        ]
        pending_orders = (
            store.list_pending_execution_orders("polymarket")
            if hasattr(store, "list_pending_execution_orders")
            else []
        )
        if pending_orders:
            pending_message = f"{len(pending_orders)} unresolved Polymarket order(s) require reconciliation"
            warnings.append(pending_message)
            mode_blockers.append(pending_message)
        if one_sided:
            one_sided_message = (
                f"{len(one_sided)} one-sided live position(s) require recovery, settlement, or manual intervention"
            )
            warnings.append(one_sided_message)
            if settings.get("block_live_trading_on_one_sided", False):
                open_blockers.append(one_sided_message)

        poly_blocker = polymarket_open_blocker()
        if poly_blocker:
            warnings.append(poly_blocker["message"])
            open_blockers.append(poly_blocker["message"])

        critical = self._latest_critical_execution_failure()
        smoke = store.get_state("live_execution_smoke", {}) or {}
        smoke_passed_at = str(smoke.get("passedAt") or "")
        if settings.get("require_execution_smoke_test", True):
            if critical and not self._first_timestamp_after_second(smoke_passed_at, critical.get("createdAt")):
                mode_blockers.append(f"critical execution failure after last smoke test: {critical.get('message')}")
            elif not smoke_passed_at:
                mode_blockers.append("live execution smoke test has not been marked passed")

        blockers = mode_blockers + open_blockers

        return {
            "canEnterLiveMode": not mode_blockers,
            "canOpenLiveTrades": not blockers,
            "blockers": blockers,
            "modeBlockers": mode_blockers,
            "openBlockers": open_blockers,
            "warnings": warnings,
            "openLivePositions": len(open_live),
            "oneSidedLivePositions": len(one_sided),
            "lastCriticalFailure": critical,
            "smokeTest": smoke,
        }

    @staticmethod
    def _execution_health_block_message(health: dict[str, Any]) -> str:
        blockers = health.get("blockers") or health.get("openBlockers") or health.get("modeBlockers") or []
        if blockers:
            return "New live opens blocked: " + "; ".join(str(blocker) for blocker in blockers if blocker)
        return "New live opens are blocked by execution health gate"

    def _latest_critical_execution_failure(self) -> dict[str, Any] | None:
        critical_events = {
            "trade_open_failed",
            "trade_close_failed",
            "trade_open_orphaned",
            "trade_close_execution_miss",
            "counterpart_fill_miss",
        }
        critical_markers = (
            "invalid order version",
            "trading restricted",
            "geoblock",
            "geographic eligibility",
            "polymarket live opens are blocked",
            "after polymarket fill",
            "after kalshi fill",
            "unwind",
            "concurrent open failed",
            "concurrent close failed",
        )
        for log in store.list_logs(limit=300):
            if log.get("eventType") not in critical_events:
                continue
            message = str(log.get("message") or "").lower()
            data = str(log.get("data") or "").lower()
            if any(marker in message or marker in data for marker in critical_markers):
                failure = {
                    "createdAt": log.get("createdAt"),
                    "eventType": log.get("eventType"),
                    "message": log.get("message"),
                    "data": log.get("data"),
                }
                if self._critical_failure_resolution(failure):
                    continue
                return failure
        return None

    def _critical_failure_resolution(self, failure: dict[str, Any]) -> dict[str, Any] | None:
        data = failure.get("data") if isinstance(failure.get("data"), dict) else {}
        position_id = str(data.get("positionId") or "")
        if not position_id:
            return None

        position = store.get_position(position_id)
        if not position:
            return {"reason": "position_not_found", "positionId": position_id}

        event_type = str(failure.get("eventType") or "")
        status = str(position.get("status") or "")
        recovery_state = str(position.get("recoveryState") or "")
        if status == "closed":
            return {
                "reason": "position_closed",
                "positionId": position_id,
                "closedAt": position.get("closedAt"),
                "closeReason": position.get("closeReason"),
            }

        if event_type in {"trade_open_orphaned", "counterpart_fill_miss"} and recovery_state in {
            "one_sided",
            "recovery_stopped",
            "terminal_one_sided",
        }:
            return {
                "reason": "tracked_one_sided_exposure",
                "positionId": position_id,
                "recoveryState": recovery_state,
            }

        if event_type in {"trade_open_orphaned", "counterpart_fill_miss"} and recovery_state not in {
            "one_sided",
            "recovery_stopped",
            "terminal_one_sided",
        }:
            return {
                "reason": "orphan_recovered",
                "positionId": position_id,
                "recoveryState": recovery_state,
            }

        return None

    @staticmethod
    def _first_timestamp_after_second(first: str | None, second: str | None) -> bool:
        if not first or not second:
            return False
        try:
            first_dt = datetime.fromisoformat(first.replace("Z", "+00:00"))
            second_dt = datetime.fromisoformat(second.replace("Z", "+00:00"))
        except ValueError:
            return False
        if first_dt.tzinfo is None:
            first_dt = first_dt.replace(tzinfo=timezone.utc)
        if second_dt.tzinfo is None:
            second_dt = second_dt.replace(tzinfo=timezone.utc)
        return first_dt > second_dt

    async def _open_position(
        self,
        settings: dict[str, Any],
        pair: dict[str, Any],
        poly: dict[str, Any],
        kalshi: dict[str, Any],
        trade: dict[str, Any],
    ) -> dict[str, Any]:
        mode = settings["mode"]
        open_meta: dict[str, Any] = {}
        if mode == "on":
            claimed, claim_reason, claim_owner = store.try_claim_live_pair(pair["polyId"], pair["kalshiId"])
            if not claimed:
                raise RuntimeError(f"Pair already has a live open position or in-flight open claim ({claim_reason})")
            try:
                live_trade, open_meta = await self._execute_live_open_with_follow_up(settings, pair, poly, kalshi, trade)
            except OneSidedOpenError as exc:
                position = self._record_one_sided_position(settings, pair, poly, kalshi, trade, exc)
                return position
            except PendingPolymarketOrderError as exc:
                store.log(
                    "error", "polymarket_order_pending",
                    f"Polymarket order remains unresolved for {pair['polyTitle']} / {pair['kalshiTitle']}",
                    {"intentId": exc.intent_id, "orderId": exc.order_id, "marketId": exc.market_id},
                )
                # Keep the durable pair claim. Releasing it would permit a
                # duplicate order while the first can still materialize.
                raise
            except Exception:
                store.release_live_pair_claim(pair["polyId"], pair["kalshiId"], claim_owner)
                raise
            position = position_from_trade(pair, poly, kalshi, live_trade, source="bot", execution_mode="live")
            position.update(open_meta)
            position = store.upsert_position(position)
            log_type = "trade_opened"
        else:
            position = position_from_trade(pair, poly, kalshi, trade, source="bot", execution_mode="paper")
            position = store.upsert_position(position)
            log_type = "paper_trade_opened"

        net_edge_pct = float(open_meta.get("openNetEdgePct", trade["netEdge"] * 100))
        gross_edge_pct = float(open_meta.get("openGrossEdgePct", trade["grossEdge"] * 100))
        store.log(
            "info",
            log_type,
            f"Opened {mode.upper()} bot position: {pair['polyTitle']} / {pair['kalshiTitle']}",
            {
                "positionId": position["id"],
                "pairId": pair["id"],
                "netEdgePct": net_edge_pct,
                "grossEdgePct": gross_edge_pct,
                "contracts": position["contracts"],
                "requestedContracts": open_meta.get("requestedContracts", trade["contracts"]),
                "remainingContracts": open_meta.get("remainingContracts", 0),
            },
        )
        await self._notify(
            settings,
            "notify_trade_opened",
            (
                f"Opened {mode.upper()} position\n"
                f"{pair['polyTitle']} / {pair['kalshiTitle']}\n"
                f"Net edge: {net_edge_pct:.2f}% | Contracts: {position['contracts']:.0f}"
            ),
        )
        return position

    def _record_one_sided_position(
        self,
        settings: dict[str, Any],
        pair: dict[str, Any],
        poly: dict[str, Any],
        kalshi: dict[str, Any],
        trade: dict[str, Any],
        exc: OneSidedOpenError,
    ) -> dict[str, Any]:
        filled = exc.filled_leg
        missing = exc.missing_leg
        filled_venue = str(filled.get("venue") or "")
        missing_venue = str(missing.get("venue") or "")
        contracts = math.floor(float(filled.get("contracts") or trade.get("contracts") or 0))
        poly_price = float(filled.get("price") or 0) if filled_venue == "polymarket" else 0.0
        kalshi_price = float(filled.get("price") or 0) if filled_venue == "kalshi" else 0.0
        poly_fees_paid = (
            contracts * poly_fee_per_contract(poly_price, float(settings["poly_fee"]), poly)
            if filled_venue == "polymarket"
            else 0.0
        )
        kalshi_fees_paid = (
            contracts * kalshi_fee(kalshi_price, float(settings["kalshi_fee"]))
            if filled_venue == "kalshi"
            else 0.0
        )
        poly_capital = contracts * poly_price + poly_fees_paid if filled_venue == "polymarket" else 0.0
        kalshi_capital = contracts * kalshi_price + kalshi_fees_paid if filled_venue == "kalshi" else 0.0
        total_capital = poly_capital + kalshi_capital
        now = utc_now()
        position = {
            "polyId": pair["polyId"],
            "polyTitle": pair["polyTitle"],
            "polyEndDate": poly.get("end_date") or "",
            "kalshiId": pair["kalshiId"],
            "kalshiTitle": pair["kalshiTitle"],
            "kalshiEndDate": kalshi.get("end_date") or "",
            "direction": trade["direction"],
            "yesMapping": trade.get("yesMapping") or pair.get("yesMapping") or "kalshi_yes",
            "polyAction": trade["polyAction"],
            "kalshiAction": trade["kalshiAction"],
            "polyEntryAsk": poly_price,
            "kalshiEntryAsk": kalshi_price,
            "contracts": float(contracts),
            "polyCapital": poly_capital,
            "kalshiCapital": kalshi_capital,
            "totalCapital": total_capital,
            "polyFeesPaid": poly_fees_paid,
            "kalshiFeesPaid": kalshi_fees_paid,
            "totalFeesPaid": poly_fees_paid + kalshi_fees_paid,
            "lockedProfit": 0.0,
            "lockedProfitPct": 0.0,
            "source": "bot",
            "executionMode": "live",
            "status": "open",
            "pairId": pair.get("id") or f"{pair['polyId']}::{pair['kalshiId']}",
            "recoveryState": "one_sided",
            "filledVenue": filled_venue,
            "missingVenue": missing_venue,
            "orphanOpenedAt": now,
            "recoveryAttempts": 0,
            "requestedContracts": float(contracts),
            "remainingContracts": float(contracts),
            "partialOpen": True,
            "followUpStatus": "one_sided_recovery",
            "lastRecoveryError": str(exc),
            "orphanError": exc.to_dict(),
            "openChunks": [
                {
                    "attempt": 1,
                    "type": "one_sided",
                    "filledVenue": filled_venue,
                    "missingVenue": missing_venue,
                    "contracts": float(contracts),
                    "polyPrice": poly_price,
                    "kalshiPrice": kalshi_price,
                    "filledLeg": filled,
                    "missingLeg": missing,
                    "unwind": exc.unwind,
                }
            ],
        }
        saved = store.upsert_position(position)
        store.log(
            "warning",
            "trade_open_orphaned",
            (
                f"Recorded one-sided bot fill: {pair['polyTitle']} / {pair['kalshiTitle']}. "
                f"Missing {self._venue_label(missing_venue)} counterpart will be retried on future scans."
            ),
            {
                "positionId": saved["id"],
                "pairId": saved.get("pairId"),
                "filledVenue": filled_venue,
                "missingVenue": missing_venue,
                "contracts": saved.get("contracts"),
                "error": str(exc),
            },
        )
        self._balance_cache = None
        return saved

    async def _execute_live_open_with_follow_up(
        self,
        settings: dict[str, Any],
        pair: dict[str, Any],
        poly: dict[str, Any],
        kalshi: dict[str, Any],
        trade: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        requested_contracts = math.floor(float(trade["contracts"]))
        if requested_contracts < 1:
            raise RuntimeError("Live open size rounds below 1 contract")
        initial_min_poly_contracts = int(min_poly_market_buy_contracts(Decimal(str(trade["polyAsk"]))))
        if requested_contracts < initial_min_poly_contracts:
            raise RuntimeError(
                "Live open size is below the Polymarket $1 market-buy minimum "
                f"({requested_contracts} contracts, needs {initial_min_poly_contracts})"
            )

        remaining_contracts = requested_contracts
        chunks: list[dict[str, Any]] = []
        chunk_meta: list[dict[str, Any]] = []
        follow_up_status = "not_needed"
        current_poly = poly
        current_kalshi = kalshi

        for attempt in range(1, BOT_OPEN_MAX_ATTEMPTS + 1):
            if remaining_contracts < 1:
                follow_up_status = "completed" if len(chunks) > 1 else "not_needed"
                break

            if attempt > 1:
                fresh_markets = await self._fresh_open_markets(pair)
                if not fresh_markets:
                    follow_up_status = "skipped: fresh_market_data_unavailable"
                    break
                current_poly, current_kalshi = fresh_markets
                if self._too_close_to_expiry(settings, current_poly, current_kalshi):
                    follow_up_status = "skipped: near_expiry"
                    break

            poly_ask = side_ask(current_poly, trade["polyAction"])
            kalshi_ask = side_ask(current_kalshi, trade["kalshiAction"])
            min_poly_contracts = int(min_poly_market_buy_contracts(Decimal(str(poly_ask))))
            if remaining_contracts < min_poly_contracts:
                if not chunks:
                    raise RuntimeError(
                        "Live open size is below the Polymarket $1 market-buy minimum "
                        f"({remaining_contracts} contracts, needs {min_poly_contracts})"
                    )
                follow_up_status = (
                    "skipped: remaining below Polymarket $1 minimum "
                    f"({remaining_contracts} < {min_poly_contracts})"
                )
                break

            attempt_trade = calc_trade_for_contracts(
                trade["direction"],
                poly_ask,
                kalshi_ask,
                remaining_contracts,
                float(settings["poly_fee"]),
                float(settings["kalshi_fee"]),
                pair.get("yesMapping"),
                poly_market=current_poly,
            )
            if not attempt_trade:
                follow_up_status = "skipped: missing_prices"
                break
            if float(attempt_trade["netEdge"]) < float(settings["min_net_edge"]):
                follow_up_status = "skipped: edge_below_threshold"
                break
            if attempt > 1:
                balances_ok, balance_reason = await self._fresh_balances_cover_trade(attempt_trade)
                if not balances_ok:
                    follow_up_status = f"skipped: {balance_reason}"
                    break

            try:
                result = await execute_open_trade(
                    OpenTradeRequest(
                        poly_id=pair["polyId"],
                        kalshi_id=pair["kalshiId"],
                        poly_action=trade["polyAction"],
                        kalshi_action=trade["kalshiAction"],
                        contracts=Decimal(str(remaining_contracts)),
                        max_poly_price=Decimal(str(attempt_trade["polyAsk"])),
                        max_kalshi_price=Decimal(str(attempt_trade["kalshiAsk"])),
                        max_total_cost=Decimal(str(attempt_trade["totalCost"])),
                        first_venue="auto",
                        market_data_max_age_ms=int(settings.get("market_data_max_age_ms") or 1000),
                        max_book_skew_ms=int(settings.get("execution_max_book_skew_ms", 250)),
                        exact_book_fallback=bool(settings.get("execution_exact_book_fallback", True)),
                        execution_strategy=settings.get("execution_strategy", "sequential"),
                        max_leg_slippage=Decimal(str(settings.get("max_leg_slippage") or 0.01)),
                        liquidity_buffer=BOT_OPEN_LIQUIDITY_BUFFER,
                        allow_shrink=True,
                        poly_fee=Decimal(str(settings.get("poly_fee") or 0)),
                        kalshi_fee=Decimal(str(settings.get("kalshi_fee") or 0)),
                        min_net_edge=Decimal(str(settings.get("min_net_edge") or 0)),
                        skip_liquidity_guard=False,
                        allow_edge_aware_caps=True,
                    )
                )
            except OneSidedOpenError as exc:
                if not chunks:
                    raise
                orphan = self._record_one_sided_position(settings, pair, current_poly, current_kalshi, attempt_trade, exc)
                follow_up_status = f"one_sided_recovery: {orphan['id']}"
                break
            except Exception as exc:
                if not chunks:
                    raise
                follow_up_status = f"failed: {exc}"
                store.log(
                    "warning",
                    "trade_open_follow_up_failed",
                    f"Follow-up open failed after partial fill: {exc}",
                    {"pairId": pair["id"], "remainingContracts": remaining_contracts},
                )
                break

            filled_contracts = math.floor(float(result.get("contracts") or 0))
            if filled_contracts < 1:
                if not chunks:
                    raise RuntimeError("Live open returned zero filled contracts")
                follow_up_status = "failed: zero_contract_fill"
                break

            filled_trade = calc_trade_for_contracts(
                trade["direction"],
                float(result.get("poly", {}).get("price") or attempt_trade["polyAsk"]),
                float(result.get("kalshi", {}).get("price") or attempt_trade["kalshiAsk"]),
                filled_contracts,
                float(settings["poly_fee"]),
                float(settings["kalshi_fee"]),
                pair.get("yesMapping"),
                poly_market=current_poly,
            )
            if not filled_trade:
                if not chunks:
                    raise RuntimeError("Live open fill could not be converted into a position")
                follow_up_status = "failed: fill_accounting_failed"
                break

            remaining_contracts = max(0, remaining_contracts - filled_contracts)
            chunks.append({"trade": filled_trade, "result": result, "attempt": attempt})
            chunk_meta.append(
                {
                    "attempt": attempt,
                    "requestedContracts": result.get("requested_contracts", str(filled_contracts + remaining_contracts)),
                    "contracts": filled_contracts,
                    "remainingContracts": remaining_contracts,
                    "polyPrice": filled_trade["polyAsk"],
                    "kalshiPrice": filled_trade["kalshiAsk"],
                    "grossSpend": result.get("gross_spend"),
                    "shrinkApplied": bool(result.get("shrink_applied")),
                    "liquidityGuard": result.get("liquidity_guard", {}),
                    "timing": result.get("timing", {}),
                }
            )
            self._balance_cache = None

            if remaining_contracts > 0 and attempt == 1:
                follow_up_status = "pending"
                store.log(
                    "info",
                    "trade_open_partial",
                    (
                        f"Opened {filled_contracts} of {requested_contracts} requested contracts; "
                        f"trying follow-up for {remaining_contracts}."
                    ),
                    {
                        "pairId": pair["id"],
                        "filledContracts": filled_contracts,
                        "requestedContracts": requested_contracts,
                        "remainingContracts": remaining_contracts,
                    },
                )

        if not chunks:
            raise RuntimeError(f"Live open skipped before any fill ({follow_up_status})")

        aggregate = self._aggregate_open_chunks(trade, chunks)
        partial_open = int(round(float(aggregate["contracts"]))) < requested_contracts
        if not partial_open and follow_up_status == "pending":
            follow_up_status = "completed"
        if partial_open and follow_up_status in {"not_needed", "pending"}:
            follow_up_status = "partial_remaining"
        open_latency = self._summarize_open_latency(chunk_meta)
        if open_latency:
            latency_level = (
                "warning"
                if float(open_latency.get("totalMs") or 0) > float(settings.get("execution_latency_warn_ms") or 400)
                else "info"
            )
            store.log(
                latency_level,
                "trade_open_latency_budget_exceeded" if latency_level == "warning" else "trade_open_latency",
                (
                    f"Live open latency: {open_latency['totalMs']:.1f} ms total "
                    f"(poly {open_latency['polyOrderMs']:.1f} ms, kalshi {open_latency['kalshiOrderMs']:.1f} ms)"
                ),
                {"pairId": pair["id"], **open_latency},
            )
        return aggregate, {
            "requestedContracts": requested_contracts,
            "remainingContracts": max(0, requested_contracts - int(round(float(aggregate["contracts"])))),
            "partialOpen": partial_open,
            "followUpStatus": follow_up_status,
            "openChunks": chunk_meta,
            "openLatency": open_latency,
            "openNetEdgePct": aggregate["netEdge"] * 100,
            "openGrossEdgePct": aggregate["grossEdge"] * 100,
        }

    @staticmethod
    def _summarize_open_latency(chunks: list[dict[str, Any]]) -> dict[str, Any]:
        timings = [chunk.get("timing") for chunk in chunks if isinstance(chunk.get("timing"), dict)]
        if not timings:
            return {}

        def total(key: str) -> float:
            values: list[float] = []
            for timing in timings:
                try:
                    values.append(float(timing.get(key) or 0))
                except (TypeError, ValueError):
                    continue
            return round(sum(values), 3)

        last = timings[-1]
        summary = {
            "chunks": len(timings),
            "totalMs": total("totalMs"),
            "freshMarketFetchMs": total("freshMarketFetchMs"),
            "liquidityGuardMs": total("liquidityGuardMs"),
            "edgeAwareCapsMs": total("edgeAwareCapsMs"),
            "executeOpenMs": total("executeOpenMs"),
            "syncTotalMs": total("syncTotalMs"),
            "preSubmitValidationMs": total("preSubmitValidationMs"),
            "polyOrderMs": total("polyOrderMs"),
            "kalshiOrderMs": total("kalshiOrderMs"),
            "retryMs": total("retryMs"),
            "retried": any(bool(timing.get("retried")) for timing in timings),
            "executionStrategy": str(last.get("executionStrategy") or ""),
            "firstVenue": str(last.get("firstVenue") or ""),
        }
        snapshot = last.get("executionSnapshot")
        if isinstance(snapshot, dict):
            summary["executionSnapshot"] = snapshot
        return summary

    async def _fresh_open_markets(self, pair: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]] | None:
        poly_markets, kalshi_markets = await market_stream.get_pair_markets(
            [pair["polyId"]],
            [pair["kalshiId"]],
            wait_timeout=0.2,
        )
        poly = next((market for market in poly_markets if market.get("id") == pair["polyId"]), None)
        kalshi = next((market for market in kalshi_markets if market.get("id") == pair["kalshiId"]), None)
        if not poly or not kalshi:
            return None
        return poly, kalshi

    async def _fresh_balances_cover_trade(self, trade: dict[str, Any]) -> tuple[bool, str]:
        try:
            poly_balance, kalshi_balance = await asyncio.gather(poly_data.fetch_balance(), kalshi_data.fetch_balance())
        except Exception as exc:
            return False, f"balance_check_failed ({exc})"
        balances = {"polymarket": poly_balance, "kalshi": kalshi_balance}
        if poly_balance.get("error") or kalshi_balance.get("error"):
            return False, "balance_check_failed"
        if not self._balances_cover(balances, trade):
            return False, "insufficient_balance"
        return True, "ok"

    async def _fresh_balance_covers_counterpart(
        self,
        missing_venue: str,
        spend: float,
    ) -> tuple[bool, str]:
        try:
            if missing_venue == "polymarket":
                balance = await poly_data.fetch_balance()
            else:
                balance = await kalshi_data.fetch_balance()
        except Exception as exc:
            return False, f"balance_check_failed ({exc})"
        if balance.get("error"):
            return False, "balance_check_failed"
        available = float(balance.get("available") or 0)
        if available < spend:
            return False, "insufficient_balance"
        return True, "ok"

    def _counterpart_recovery_eval(
        self,
        settings: dict[str, Any],
        position: dict[str, Any],
        poly: dict[str, Any],
        kalshi: dict[str, Any],
    ) -> dict[str, Any]:
        missing_venue = str(position.get("missingVenue") or "")
        contracts = math.floor(float(position.get("contracts") or 0))
        if missing_venue not in {"polymarket", "kalshi"}:
            return {"ok": False, "code": "recovery_missing_venue_unknown", "message": "Recovery position has no missing venue"}
        if contracts < 1:
            return {"ok": False, "code": "recovery_size_below_one", "message": "Recovery position rounds below 1 contract"}

        poly_price = float(position.get("polyEntryAsk") or 0)
        kalshi_price = float(position.get("kalshiEntryAsk") or 0)
        if missing_venue == "polymarket":
            poly_price = side_ask(poly, position.get("polyAction", "YES"))
            if poly_price <= 0:
                return {"ok": False, "code": "recovery_missing_price", "message": "Polymarket counterpart ask is unavailable"}
            min_poly_contracts = int(min_poly_market_buy_contracts(Decimal(str(poly_price))))
            if contracts < min_poly_contracts:
                return {
                    "ok": False,
                    "code": "recovery_below_polymarket_minimum",
                    "message": (
                        "Polymarket counterpart is below the $1 market-buy minimum "
                        f"({contracts} contracts, needs {min_poly_contracts})"
                    ),
                    "data": {
                        "contracts": contracts,
                        "minContracts": min_poly_contracts,
                        "polyAsk": poly_price,
                    },
                }
        else:
            kalshi_price = side_ask(kalshi, position.get("kalshiAction", "YES"))
            if kalshi_price <= 0:
                return {"ok": False, "code": "recovery_missing_price", "message": "Kalshi counterpart ask is unavailable"}

        trade = calc_trade_for_contracts(
            position.get("direction", "A"),
            poly_price,
            kalshi_price,
            contracts,
            float(settings["poly_fee"]),
            float(settings["kalshi_fee"]),
            position.get("yesMapping"),
            poly_market=poly,
        )
        if not trade:
            return {"ok": False, "code": "recovery_trade_calc_failed", "message": "Could not calculate recovered pair"}
        if float(trade["netEdge"]) < float(settings["min_net_edge"]):
            return {
                "ok": False,
                "code": "recovery_edge_below_threshold",
                "message": f"Recovered net edge {trade['netEdge'] * 100:.2f}% is below threshold",
                "data": {"netEdge": trade["netEdge"], "grossEdge": trade["grossEdge"]},
            }
        missing_spend = float(trade["polySpend"] if missing_venue == "polymarket" else trade["kalshiSpend"])
        return {
            "ok": True,
            "trade": trade,
            "missingSpend": missing_spend,
            "maxPolyPrice": poly_price,
            "maxKalshiPrice": kalshi_price,
        }

    def _recovery_stop_eval(
        self,
        position: dict[str, Any],
        poly: dict[str, Any] | None,
        kalshi: dict[str, Any] | None,
    ) -> dict[str, Any]:
        missing_venue = str(position.get("missingVenue") or "")
        if missing_venue not in {"polymarket", "kalshi"}:
            return {"stop": False}

        missing_market = poly if missing_venue == "polymarket" else kalshi
        filled_venue = "kalshi" if missing_venue == "polymarket" else "polymarket"
        filled_market = kalshi if filled_venue == "kalshi" else poly
        missing_end = self._venue_end_date(position, missing_market, missing_venue)
        filled_end = self._venue_end_date(position, filled_market, filled_venue)
        resolution_signal = self._market_resolution_signal(missing_market)
        trade_closed_signal = resolution_signal or self._market_trade_closed_signal(missing_market, missing_end)
        if not trade_closed_signal:
            return {"stop": False}

        return {
            "stop": True,
            "settlementTerminal": bool(resolution_signal),
            "reason": trade_closed_signal["reason"],
            "missingVenue": missing_venue,
            "filledVenue": filled_venue,
            "missingStatus": self._market_status(missing_market),
            "filledStatus": self._market_status(filled_market),
            "missingResult": self._market_result(missing_market),
            "filledResult": self._market_result(filled_market),
            "missingEndDate": missing_end,
            "filledEndDate": filled_end,
            "fullResolutionDate": self._latest_date(missing_end, filled_end),
        }

    def _mark_one_sided_recovery_stopped(self, position: dict[str, Any], stop_eval: dict[str, Any]) -> dict[str, Any]:
        now = utc_now()
        updated = dict(position)
        unresolved_contracts = float(updated.get("remainingContracts") or updated.get("contracts") or 0)
        updated.update(
            {
                "recoveryState": "recovery_stopped",
                "recoveryStoppedAt": now,
                "recoveryStopReason": stop_eval.get("reason") or "missing_counterpart_not_tradeable",
                "terminalMissingVenue": stop_eval.get("missingVenue"),
                "terminalFilledVenue": stop_eval.get("filledVenue"),
                "terminalMissingStatus": stop_eval.get("missingStatus"),
                "terminalFilledStatus": stop_eval.get("filledStatus"),
                "terminalMissingResult": stop_eval.get("missingResult"),
                "terminalFilledResult": stop_eval.get("filledResult"),
                "terminalMissingEndDate": stop_eval.get("missingEndDate"),
                "terminalFilledEndDate": stop_eval.get("filledEndDate"),
                "terminalFullResolutionDate": stop_eval.get("fullResolutionDate"),
                "unrecoverableContracts": unresolved_contracts,
                "remainingContracts": 0,
                "partialOpen": True,
                "followUpStatus": "one_sided_recovery_stopped",
            }
        )
        saved = store.upsert_position(updated)
        store.log(
            "warning",
            "one_sided_recovery_stopped",
            "One-sided recovery stopped because the missing counterpart is no longer tradeable",
            {
                "positionId": saved["id"],
                "pairId": saved.get("pairId") or self._position_pair_id(saved),
                "missingVenue": stop_eval.get("missingVenue"),
                "reason": stop_eval.get("reason"),
                "missingStatus": stop_eval.get("missingStatus"),
                "missingResult": stop_eval.get("missingResult"),
                "filledStatus": stop_eval.get("filledStatus"),
                "filledResult": stop_eval.get("filledResult"),
                "fullResolutionDate": stop_eval.get("fullResolutionDate"),
            },
        )
        return saved

    def _mark_one_sided_terminal(self, position: dict[str, Any], terminal_eval: dict[str, Any]) -> dict[str, Any]:
        now = utc_now()
        updated = dict(position)
        unresolved_contracts = float(updated.get("remainingContracts") or updated.get("contracts") or 0)
        updated.update(
            {
                "recoveryState": "terminal_one_sided",
                "recoveryStoppedAt": now,
                "recoveryStopReason": terminal_eval.get("reason") or "missing_counterpart_terminal",
                "terminalMissingVenue": terminal_eval.get("missingVenue"),
                "terminalFilledVenue": terminal_eval.get("filledVenue"),
                "terminalMissingStatus": terminal_eval.get("missingStatus"),
                "terminalFilledStatus": terminal_eval.get("filledStatus"),
                "terminalMissingResult": terminal_eval.get("missingResult"),
                "terminalFilledResult": terminal_eval.get("filledResult"),
                "terminalMissingEndDate": terminal_eval.get("missingEndDate"),
                "terminalFilledEndDate": terminal_eval.get("filledEndDate"),
                "terminalFullResolutionDate": terminal_eval.get("fullResolutionDate"),
                "unrecoverableContracts": unresolved_contracts,
                "remainingContracts": 0,
                "partialOpen": True,
                "followUpStatus": "terminal_one_sided_settling",
            }
        )
        saved = store.upsert_position(updated)
        store.log(
            "warning",
            "one_sided_recovery_stopped",
            "One-sided recovery stopped because the missing counterpart is no longer tradeable",
            {
                "positionId": saved["id"],
                "pairId": saved.get("pairId") or self._position_pair_id(saved),
                "missingVenue": terminal_eval.get("missingVenue"),
                "reason": terminal_eval.get("reason"),
                "missingStatus": terminal_eval.get("missingStatus"),
                "missingResult": terminal_eval.get("missingResult"),
                "filledStatus": terminal_eval.get("filledStatus"),
                "filledResult": terminal_eval.get("filledResult"),
                "fullResolutionDate": terminal_eval.get("fullResolutionDate"),
            },
        )
        return saved

    async def _fill_missing_counterpart(
        self,
        settings: dict[str, Any],
        position: dict[str, Any],
        poly: dict[str, Any],
        kalshi: dict[str, Any],
        recovery_eval: dict[str, Any],
    ) -> dict[str, Any]:
        missing_venue = str(position.get("missingVenue") or "")
        if settings.get("mode") == "on":
            balances_ok, balance_reason = await self._fresh_balance_covers_counterpart(
                missing_venue,
                float(recovery_eval["missingSpend"]),
            )
            if not balances_ok:
                raise RuntimeError(balance_reason)

            result = await execute_counterpart_fill(
                CounterpartFillRequest(
                    poly_id=position["polyId"],
                    kalshi_id=position["kalshiId"],
                    poly_action=position["polyAction"],
                    kalshi_action=position["kalshiAction"],
                    missing_venue=missing_venue,
                    contracts=Decimal(str(position["contracts"])),
                    max_poly_price=Decimal(str(recovery_eval["maxPolyPrice"])),
                    max_kalshi_price=Decimal(str(recovery_eval["maxKalshiPrice"])),
                    market_data_max_age_ms=int(settings.get("market_data_max_age_ms") or 1000),
                )
            )
        else:
            result = {"status": "paper_counterpart_filled", "contracts": str(position.get("contracts") or 0)}

        trade = recovery_eval["trade"]
        if missing_venue == "polymarket":
            poly_price = float(result.get("poly", {}).get("price") or trade["polyAsk"])
            kalshi_price = float(position.get("kalshiEntryAsk") or trade["kalshiAsk"])
        else:
            poly_price = float(position.get("polyEntryAsk") or trade["polyAsk"])
            kalshi_price = float(result.get("kalshi", {}).get("price") or trade["kalshiAsk"])

        completed_trade = calc_trade_for_contracts(
            position.get("direction", "A"),
            poly_price,
            kalshi_price,
            float(position.get("contracts") or 0),
            float(settings["poly_fee"]),
            float(settings["kalshi_fee"]),
            position.get("yesMapping"),
            poly_market=poly,
        )
        if not completed_trade:
            raise RuntimeError("Counterpart fill succeeded but recovered accounting failed")

        pair = self._pair_from_position(position)
        completed = position_from_trade(pair, poly, kalshi, completed_trade, source="bot", execution_mode="live")
        attempts = int(position.get("recoveryAttempts") or 0) + 1
        now = utc_now()
        completed.update(
            {
                "id": position["id"],
                "addedAt": position.get("addedAt") or now,
                "status": "open",
                "pairId": position.get("pairId") or self._position_pair_id(position),
                "recoveryState": "paired_after_recovery",
                "recoveryCompletedAt": now,
                "recoveryAttempts": attempts,
                "orphanFilledVenue": position.get("filledVenue"),
                "orphanMissingVenue": missing_venue,
                "orphanOpenedAt": position.get("orphanOpenedAt") or position.get("addedAt"),
                "counterpartResult": result,
                "requestedContracts": position.get("requestedContracts", position.get("contracts")),
                "remainingContracts": 0,
                "partialOpen": False,
                "followUpStatus": "recovered_one_sided",
                "openNetEdgePct": completed_trade["netEdge"] * 100,
                "openGrossEdgePct": completed_trade["grossEdge"] * 100,
            }
        )
        if position.get("analogRecoveryFromPairId"):
            completed.update(
                {
                    "analogRecoveryFromPairId": position.get("analogRecoveryFromPairId"),
                    "analogRecoveryFromPolyId": position.get("analogRecoveryFromPolyId"),
                    "analogRecoveryFromKalshiId": position.get("analogRecoveryFromKalshiId"),
                    "followUpStatus": "recovered_one_sided_analog",
                }
            )
        existing_chunks = list(position.get("openChunks") or [])
        existing_chunks.append(
            {
                "attempt": attempts,
                "type": "analog_counterpart_fill" if position.get("analogRecoveryFromPairId") else "counterpart_fill",
                "missingVenue": missing_venue,
                "contracts": completed["contracts"],
                "polyPrice": completed["polyEntryAsk"],
                "kalshiPrice": completed["kalshiEntryAsk"],
                "result": result,
            }
        )
        completed["openChunks"] = existing_chunks
        saved = store.upsert_position(completed)
        old_poly_id = str(position.get("analogRecoveryFromPolyId") or "")
        old_kalshi_id = str(position.get("analogRecoveryFromKalshiId") or "")
        if old_poly_id and old_kalshi_id and (
            old_poly_id != str(saved.get("polyId") or "") or old_kalshi_id != str(saved.get("kalshiId") or "")
        ):
            store.release_live_pair_claim(old_poly_id, old_kalshi_id)
        self._balance_cache = None
        store.log(
            "info",
            "trade_opened",
            f"Recovered one-sided bot position: {saved['polyTitle']} / {saved['kalshiTitle']}",
            {
                "positionId": saved["id"],
                "pairId": saved.get("pairId") or self._position_pair_id(saved),
                "analogRecoveryFromPairId": saved.get("analogRecoveryFromPairId"),
                "missingVenue": missing_venue,
                "contracts": saved.get("contracts"),
                "netEdgePct": saved.get("openNetEdgePct", completed_trade["netEdge"] * 100),
                "grossEdgePct": saved.get("openGrossEdgePct", completed_trade["grossEdge"] * 100),
            },
        )
        await self._notify(
            settings,
            "notify_trade_opened",
            (
                f"Recovered one-sided position\n"
                f"{saved['polyTitle']} / {saved['kalshiTitle']}\n"
                f"Filled missing {self._venue_label(missing_venue)} leg | Contracts: {float(saved['contracts']):.0f}"
            ),
        )
        return saved

    @staticmethod
    def _aggregate_open_chunks(base_trade: dict[str, Any], chunks: list[dict[str, Any]]) -> dict[str, Any]:
        trades = [chunk["trade"] for chunk in chunks]
        contracts = sum(float(trade["contracts"]) for trade in trades)
        if contracts <= 0:
            return base_trade

        poly_ask = sum(float(trade["polyAsk"]) * float(trade["contracts"]) for trade in trades) / contracts
        kalshi_ask = sum(float(trade["kalshiAsk"]) * float(trade["contracts"]) for trade in trades) / contracts
        poly_spend = sum(float(trade["polySpend"]) for trade in trades)
        kalshi_spend = sum(float(trade["kalshiSpend"]) for trade in trades)
        total_cost = sum(float(trade["totalCost"]) for trade in trades)
        poly_fees_paid = sum(float(trade["polyFeesPaid"]) for trade in trades)
        kalshi_fees_paid = sum(float(trade["kalshiFeesPaid"]) for trade in trades)
        total_fees = poly_fees_paid + kalshi_fees_paid
        gross_profit = sum(float(trade["grossProfit"]) for trade in trades)
        net_profit = sum(float(trade["netProfit"]) for trade in trades)
        return {
            "direction": base_trade["direction"],
            "polyAction": base_trade["polyAction"],
            "kalshiAction": base_trade["kalshiAction"],
            "polyAsk": poly_ask,
            "kalshiAsk": kalshi_ask,
            "grossEdge": gross_profit / contracts,
            "netEdge": net_profit / contracts,
            "contracts": contracts,
            "polySpend": poly_spend,
            "kalshiSpend": kalshi_spend,
            "totalCost": total_cost,
            "polyFeesPaid": poly_fees_paid,
            "kalshiFeesPaid": kalshi_fees_paid,
            "totalFees": total_fees,
            "grossProfit": gross_profit,
            "grossProfitPct": (gross_profit / total_cost) * 100 if total_cost > 0 else 0,
            "netProfit": net_profit,
            "netProfitPct": (net_profit / total_cost) * 100 if total_cost > 0 else 0,
        }

    async def _close_position(
        self,
        settings: dict[str, Any],
        position: dict[str, Any],
        poly: dict[str, Any],
        kalshi: dict[str, Any],
        close_eval: dict[str, Any],
    ) -> dict[str, Any]:
        unrealized = close_eval["unrealized"]
        mode = settings["mode"]
        poly_bid = unrealized["polyBid"]
        kalshi_bid = unrealized["kalshiBid"]
        if mode == "on":
            await execute_close_trade(
                CloseTradeRequest(
                    poly_id=position["polyId"],
                    kalshi_id=position["kalshiId"],
                    poly_action=position["polyAction"],
                    kalshi_action=position["kalshiAction"],
                    contracts=Decimal(str(position["contracts"])),
                    min_poly_price=Decimal(str(poly_bid)),
                    min_kalshi_price=Decimal(str(kalshi_bid)),
                    min_total_proceeds=Decimal("0"),
                    first_venue="auto",
                    market_data_max_age_ms=int(settings.get("market_data_max_age_ms") or 1000),
                    execution_strategy=settings.get("execution_strategy", "sequential"),
                )
            )
            log_type = "trade_closed"
        else:
            log_type = "paper_trade_closed"

        closed = store.close_position(position["id"], float(unrealized["pnl"]), close_eval["reason"])
        if not closed:
            raise RuntimeError(f"Position not found: {position['id']}")
        store.log(
            "info",
            log_type,
            f"Closed {mode.upper()} bot position: {close_eval['reason']}",
            {
                "positionId": position["id"],
                "realizedPnl": unrealized["pnl"],
                "realizedPct": unrealized["pct"],
            },
        )
        await self._notify(
            settings,
            "notify_trade_closed",
            (
                f"Closed {mode.upper()} position\n"
                f"Reason: {close_eval['reason']}\n"
                f"P&L: {unrealized['pnl']:.2f} ({unrealized['pct']:.2f}%)"
            ),
        )
        return closed

    def _close_reason(
        self,
        settings: dict[str, Any],
        position: dict[str, Any],
        poly: dict[str, Any],
        kalshi: dict[str, Any],
    ) -> dict[str, Any] | None:
        unrealized = calc_unrealized_pnl(
            position,
            poly,
            kalshi,
            float(settings["poly_fee"]),
            float(settings["kalshi_fee"]),
        )
        if unrealized["polyBid"] <= 0 or unrealized["kalshiBid"] <= 0:
            return None
        pct = unrealized["pct"]
        if settings.get("take_profit_enabled") and pct >= float(settings["take_profit_pct"]):
            return {"reason": "take_profit", "unrealized": unrealized}
        if settings.get("stop_loss_enabled") and pct <= float(settings["stop_loss_pct"]):
            return {"reason": "stop_loss", "unrealized": unrealized}
        spread_multiple = self._close_spread_multiple(position, unrealized)
        if (
            settings.get("spread_multiple_close_enabled")
            and spread_multiple is not None
            and spread_multiple >= float(settings["spread_multiple_close"])
        ):
            return {
                "reason": "spread_multiple",
                "unrealized": unrealized,
                "spreadMultiple": spread_multiple,
            }
        hours = hours_to_earliest_close(poly, kalshi)
        if (
            settings.get("close_before_close_enabled")
            and hours is not None
            and hours <= float(settings["close_before_close_hours"])
        ):
            return {"reason": "close_before_expiry", "unrealized": unrealized}
        if settings.get("edge_reversion_enabled") and pct >= float(settings["min_close_profit_pct"]):
            edges = compute_edges(
                poly,
                kalshi,
                float(settings["poly_fee"]),
                float(settings["kalshi_fee"]),
                position.get("yesMapping"),
            )
            current = next((edge for edge in edges if edge["direction"] == position.get("direction")), None)
            if current and current["netEdge"] * 100 <= float(settings["close_edge_below_pct"]):
                return {"reason": "edge_reversion", "unrealized": unrealized}
        return None

    @staticmethod
    def _close_spread_multiple(position: dict[str, Any], unrealized: dict[str, float]) -> float | None:
        contracts = float(position.get("contracts") or 0)
        if contracts <= 0:
            return None
        initial_spread = float(position.get("lockedProfit") or 0) / contracts
        if initial_spread <= 0:
            return None
        current_close_spread = float(unrealized.get("pnl") or 0) / contracts
        return current_close_spread / initial_spread

    async def _depth_ok(
        self,
        settings: dict[str, Any],
        pair: dict[str, Any],
        trade: dict[str, Any],
        summary: dict[str, Any],
    ) -> dict[str, Any] | None:
        try:
            depth = await market_stream.analyse_depth(
                pair["polyId"],
                pair["kalshiId"],
                edge_threshold=float(settings["min_net_edge"]),
                max_leg_slippage=float(settings["max_leg_slippage"]),
                max_bet_dollars=float(settings["fixed_trade_dollars"]),
                poly_fee=float(settings["poly_fee"]),
                kalshi_fee=float(settings["kalshi_fee"]),
                yes_mapping=pair.get("yesMapping") or "kalshi_yes",
            )
        except Exception as exc:
            self._reject(summary, pair["id"], "depth_failed", f"Depth scan failed: {exc}")
            return None

        direction_depth = depth.get(trade["direction"]) or {}
        ideal_bet = float(direction_depth.get("ideal_bet") or 0)
        max_shares = float(direction_depth.get("max_shares") or 0)
        buffered_contracts = math.floor(max_shares * float(BOT_OPEN_LIQUIDITY_BUFFER))
        min_contracts = int(min_poly_market_buy_contracts(Decimal(str(trade["polyAsk"]))))
        if ideal_bet >= float(settings["fixed_trade_dollars"]):
            return {
                "mode": "full",
                "idealBet": ideal_bet,
                "bufferedContracts": buffered_contracts,
                "minContracts": min_contracts,
            }
        if buffered_contracts >= min_contracts:
            return {
                "mode": "partial",
                "idealBet": ideal_bet,
                "bufferedContracts": buffered_contracts,
                "minContracts": min_contracts,
            }

        if max_shares > 0:
            message = (
                "Order-book depth can only support a partial size below the Polymarket minimum "
                f"({buffered_contracts} buffered contracts, needs {min_contracts})"
            )
        else:
            message = "Order-book depth is below the fixed trade size at configured slippage"
        self._reject(
            summary,
            pair["id"],
            "insufficient_depth",
            message,
            {"depth": depth, "bufferedContracts": buffered_contracts, "minContracts": min_contracts},
        )
        return None

    async def _fetch_balances(self, settings: dict[str, Any], summary: dict[str, Any]) -> dict[str, Any] | None:
        ttl = float(settings.get("balance_cache_seconds") or 0)
        now = asyncio.get_running_loop().time()
        if ttl > 0 and self._balance_cache:
            cached_at, cached_balances = self._balance_cache
            if now - cached_at <= ttl:
                return cached_balances
        try:
            poly, kalshi = await asyncio.gather(poly_data.fetch_balance(), kalshi_data.fetch_balance())
        except Exception as exc:
            await self._record_error(
                settings,
                summary,
                "balance_check_failed",
                str(exc),
                count_failure=False,
                trip_on_api_error=False,
                log_level="warning",
                notify=False,
            )
            return None
        balances = {"polymarket": poly, "kalshi": kalshi}
        if poly.get("error") or kalshi.get("error"):
            await self._record_error(
                settings,
                summary,
                "balance_check_failed",
                "One or both balances returned errors",
                balances,
                count_failure=False,
                trip_on_api_error=False,
                log_level="warning",
                notify=False,
            )
            return None
        if ttl > 0:
            self._balance_cache = (now, balances)
        return balances

    def _balances_cover(self, balances: dict[str, Any], trade: dict[str, Any]) -> bool:
        poly_available = float(balances.get("polymarket", {}).get("available") or 0)
        kalshi_available = float(balances.get("kalshi", {}).get("available") or 0)
        return poly_available >= float(trade["polySpend"]) and kalshi_available >= float(trade["kalshiSpend"])

    def _too_close_to_expiry(self, settings: dict[str, Any], poly: dict[str, Any], kalshi: dict[str, Any]) -> bool:
        min_hours = float(settings["min_hours_to_close"])
        if min_hours <= 0:
            return False
        hours = hours_to_earliest_close(poly, kalshi)
        return hours is not None and hours < min_hours

    def _open_pair_cooldown(self, pair_id: str) -> dict[str, Any] | None:
        cooldowns = store.get_state(BOT_OPEN_COOLDOWNS_STATE_KEY, {}) or {}
        if not isinstance(cooldowns, dict):
            store.set_state(BOT_OPEN_COOLDOWNS_STATE_KEY, {})
            return None

        now = datetime.now(timezone.utc)
        changed = False
        active: dict[str, Any] | None = None
        for key, raw in list(cooldowns.items()):
            entry = raw if isinstance(raw, dict) else {"until": raw}
            until = self._parse_state_datetime(entry.get("until"))
            if until is None or until <= now:
                cooldowns.pop(key, None)
                changed = True
                continue
            if key == pair_id:
                active = {**entry, "until": until.isoformat()}

        if changed:
            store.set_state(BOT_OPEN_COOLDOWNS_STATE_KEY, cooldowns)
        return active

    def _set_open_pair_cooldown(self, pair_id: str, exc: Exception) -> dict[str, Any]:
        cooldowns = store.get_state(BOT_OPEN_COOLDOWNS_STATE_KEY, {}) or {}
        if not isinstance(cooldowns, dict):
            cooldowns = {}
        now = datetime.now(timezone.utc)
        until = now + timedelta(seconds=BOT_OPEN_MISS_COOLDOWN_SECONDS)
        entry = {
            "until": until.isoformat(),
            "seconds": BOT_OPEN_MISS_COOLDOWN_SECONDS,
            "reason": exc.__class__.__name__,
            "message": str(exc),
        }
        cooldowns[pair_id] = entry
        store.set_state(BOT_OPEN_COOLDOWNS_STATE_KEY, cooldowns)
        return entry

    @staticmethod
    def _parse_state_datetime(value: Any) -> datetime | None:
        raw = str(value or "").strip()
        if not raw:
            return None
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed

    async def _circuit_breaker_hit(self, settings: dict[str, Any], summary: dict[str, Any]) -> bool:
        max_daily_trades = int(settings.get("max_daily_trades") or 0)
        if max_daily_trades > 0 and store.daily_trade_count() >= max_daily_trades:
            await self._trip(settings, summary, "max_daily_trades", "Daily trade limit reached")
            return True
        max_daily_loss = float(settings.get("max_daily_loss") or 0)
        if max_daily_loss > 0 and store.daily_realized_pnl() <= -max_daily_loss:
            await self._trip(settings, summary, "max_daily_loss", "Daily realized loss limit reached")
            return True
        max_failures = int(settings.get("max_consecutive_failures") or 0)
        failures = int(store.get_state("bot_consecutive_failures", 0) or 0)
        if max_failures > 0 and failures >= max_failures:
            await self._trip(settings, summary, "max_consecutive_failures", "Consecutive failure limit reached")
            return True
        return False

    async def _record_error(
        self,
        settings: dict[str, Any],
        summary: dict[str, Any],
        event_type: str,
        message: str,
        data: dict[str, Any] | None = None,
        *,
        count_failure: bool = True,
        trip_on_api_error: bool = True,
        log_level: str = "error",
        notify: bool = True,
    ) -> None:
        message = self._event_message(event_type, message, data)
        summary["errorCount"] += 1
        summary["errors"].append({"eventType": event_type, "message": message, "data": data or {}})
        failures = int(store.get_state("bot_consecutive_failures", 0) or 0)
        if count_failure:
            failures += 1
            store.set_state("bot_consecutive_failures", failures)
        store.log(log_level, event_type, message, data or {})
        if notify:
            await self._notify(settings, "notify_trade_failed", f"Bot error: {message}")
        max_failures = int(settings.get("max_consecutive_failures") or 0)
        if count_failure and max_failures > 0 and failures >= max_failures:
            await self._trip(settings, summary, "max_consecutive_failures", "Consecutive failure limit reached")
        elif trip_on_api_error and settings.get("stop_on_api_error") and event_type in {"market_fetch_failed", "balance_check_failed"}:
            await self._trip(settings, summary, event_type, message)

    def _record_recoverable_open_miss(self, summary: dict[str, Any], pair_id: str, exc: Exception) -> None:
        message = str(exc)
        cooldown = self._set_open_pair_cooldown(pair_id, exc)
        timing = getattr(exc, "timing", {}) if isinstance(getattr(exc, "timing", None), dict) else {}
        data = {"error": message, "cooldown": cooldown, **({"timing": timing} if timing else {})}
        self._reject(
            summary,
            pair_id,
            "execution_liquidity_miss",
            "Live entry was skipped because the order book moved or thinned before execution",
            data,
        )
        store.log(
            "warning",
            "trade_open_liquidity_miss",
            "Live entry skipped; pair remains eligible for future scans if conditions return",
            {"pairId": pair_id, **data},
        )

    def _record_recoverable_close_miss(self, summary: dict[str, Any], position_id: str, exc: Exception) -> None:
        message = str(exc)
        self._reject(
            summary,
            position_id,
            "close_execution_miss",
            "Live close was skipped because the exit order was rejected before any paired fill",
            {"error": message},
        )
        store.log(
            "warning",
            "trade_close_execution_miss",
            "Live close skipped; position remains open for future reconciliation or close attempts",
            {"positionId": position_id, "error": message},
        )

    def _record_recoverable_counterpart_miss(self, summary: dict[str, Any], position_id: str, exc: Exception) -> None:
        message = str(exc)
        self._reject(
            summary,
            position_id,
            "counterpart_fill_miss",
            "Missing counterpart was not filled; recovery will keep retrying while conditions hold",
            {"error": message},
        )
        store.log(
            "warning",
            "counterpart_fill_miss",
            "One-sided recovery attempt missed; position remains queued for future scans",
            {"positionId": position_id, "error": message},
        )

    @staticmethod
    def _is_recoverable_open_miss(exc: Exception) -> bool:
        if isinstance(exc, RecoverableExecutionMiss):
            return True
        message = str(exc).lower()
        if any(marker in message for marker in ("after polymarket fill", "after kalshi fill", "unwind", "concurrent open failed")):
            return False
        return any(
            marker in message
            for marker in (
                "fresh order-book depth is too thin",
                "buffered executable size",
                "insufficient liquidity",
                "insufficient depth",
                "resting volume",
                "fill_or_kill",
                "fok",
                "liquidity vanished",
                "ask moved",
                "latency budget",
                "execution snapshot",
                "below the polymarket minimum",
            )
        )

    @staticmethod
    def _is_recoverable_close_miss(exc: Exception) -> bool:
        if isinstance(exc, (LiquidityMiss, ExecutionSnapshotMiss)):
            return True
        message = str(exc).lower()
        if any(marker in message for marker in ("after polymarket close fill", "after kalshi close fill", "concurrent close failed")):
            return False
        return any(
            marker in message
            for marker in (
                "invalid_order",
                "bid is unavailable",
                "bid moved",
                "resting volume",
                "fill_or_kill",
                "fok",
                "could not fill",
                "insufficient liquidity",
                "insufficient depth",
            )
        )

    async def _trip(self, settings: dict[str, Any], summary: dict[str, Any], reason: str, message: str) -> None:
        message = self._event_message("circuit_breaker", message, {"reason": reason})
        if settings.get("mode") != "off":
            store.set_bot_mode("off")
        summary["errors"].append({"eventType": "circuit_breaker", "message": message, "data": {"reason": reason}})
        store.log("error", "circuit_breaker", message, {"reason": reason})
        await self._notify(settings, "notify_circuit_breaker", f"Circuit breaker: {message}")

    @staticmethod
    def _exception_message(exc: Exception, fallback: str) -> str:
        message = str(exc).strip()
        if message:
            return message
        return f"{fallback} ({exc.__class__.__name__})"

    @staticmethod
    def _event_message(event_type: str, message: str, data: dict[str, Any] | None = None) -> str:
        clean = str(message or "").strip()
        if clean:
            return clean

        reason = str((data or {}).get("reason") or "").strip()
        exception_type = str((data or {}).get("exceptionType") or "").strip()
        if event_type == "market_fetch_failed":
            suffix = f" ({exception_type})" if exception_type else ""
            return f"Market fetch failed while refreshing live pair prices{suffix}"
        if event_type == "circuit_breaker":
            suffix = f": {reason.replace('_', ' ')}" if reason else ""
            return f"Circuit breaker stopped the bot{suffix}"
        return event_type.replace("_", " ") or "Bot error"

    def _reject(
        self,
        summary: dict[str, Any],
        item_id: str,
        code: str,
        message: str,
        data: dict[str, Any] | None = None,
    ) -> None:
        summary["rejectedCount"] += 1
        summary["rejections"].append(
            {
                "id": item_id,
                "code": code,
                "message": message,
                "data": data or {},
            }
        )

    def _finish_scan(self, started_at: str, summary: dict[str, Any]) -> None:
        finished_at = utc_now()
        summary["startedAt"] = started_at
        summary["finishedAt"] = finished_at
        self._set_runtime(last_scan_at=finished_at, last_summary=summary)
        store.log(
            "info",
            "scan_completed",
            (
                f"Scan completed: {summary['eligibleCount']} eligible, "
                f"{summary['openedCount']} opened, {summary['closedCount']} closed, "
                f"{summary['rejectedCount']} rejected"
            ),
            {
                "eligibleCount": summary["eligibleCount"],
                "openedCount": summary["openedCount"],
                "closedCount": summary["closedCount"],
                "rejectedCount": summary["rejectedCount"],
                "errorCount": summary["errorCount"],
                "marketSequence": summary.get("marketSequence"),
                "eligible": summary.get("eligible", [])[:10],
                "executionRejections": [
                    rejection
                    for rejection in summary.get("rejections", [])
                    if rejection.get("code") in {
                        "candidate_obsolete",
                        "execution_liquidity_miss",
                        "size_below_polymarket_minimum",
                    }
                ][:10],
            },
        )

    def _set_runtime(
        self,
        *,
        last_scan_at: str | None = None,
        next_scan_at: str | None | object = _UNSET,
        last_summary: dict[str, Any] | None = None,
    ) -> None:
        state = store.get_state("bot_runtime", {}) or {}
        if last_scan_at is not None:
            state["lastScanAt"] = last_scan_at
        if next_scan_at is not _UNSET:
            state["nextScanAt"] = next_scan_at
        if last_summary is not None:
            state["lastSummary"] = last_summary
        store.set_state("bot_runtime", state)

    async def _notify(self, settings: dict[str, Any], flag: str, message: str) -> None:
        if not settings.get(flag, True):
            return
        await self._send_telegram(settings, message)

    async def _send_telegram(self, settings: dict[str, Any], message: str) -> None:
        if not settings.get("telegram_enabled"):
            return
        token = str(settings.get("telegram_bot_token") or "").strip()
        chat_id = str(settings.get("telegram_chat_id") or "").strip()
        if not token or not chat_id:
            return
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    json={"chat_id": chat_id, "text": message},
                )
                resp.raise_for_status()
        except Exception as exc:
            store.log("warning", "telegram_failed", f"Telegram notification failed: {exc}", {})

    @staticmethod
    def _scan_scope(
        pairs: list[dict[str, Any]],
        open_positions: list[dict[str, Any]],
        market_change: dict[str, Any] | None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
        if not market_change or market_change.get("all"):
            return pairs, open_positions, False
        changed_poly = {str(item) for item in market_change.get("polyIds", [])}
        changed_kalshi = {str(item) for item in market_change.get("kalshiIds", [])}
        if not changed_poly and not changed_kalshi:
            return pairs, open_positions, False

        def touched(item: dict[str, Any]) -> bool:
            return str(item.get("polyId")) in changed_poly or str(item.get("kalshiId")) in changed_kalshi

        return (
            [pair for pair in pairs if touched(pair)],
            BotController._scope_positions_for_market_change(open_positions, market_change),
            True,
        )

    @staticmethod
    def _scope_positions_for_market_change(
        open_positions: list[dict[str, Any]],
        market_change: dict[str, Any] | None,
    ) -> list[dict[str, Any]]:
        if not market_change or market_change.get("all"):
            return open_positions
        changed_poly = {str(item) for item in market_change.get("polyIds", [])}
        changed_kalshi = {str(item) for item in market_change.get("kalshiIds", [])}
        if not changed_poly and not changed_kalshi:
            return open_positions
        return [
            position
            for position in open_positions
            if str(position.get("polyId")) in changed_poly or str(position.get("kalshiId")) in changed_kalshi
        ]

    @staticmethod
    def _is_one_sided_recovery(position: dict[str, Any]) -> bool:
        return position.get("status") == "open" and position.get("recoveryState") == "one_sided"

    @staticmethod
    def _is_analog_recovery_candidate(position: dict[str, Any]) -> bool:
        return position.get("status") == "open" and position.get("recoveryState") in {"one_sided", "recovery_stopped"}

    @staticmethod
    def _is_unpaired_one_sided(position: dict[str, Any]) -> bool:
        return position.get("status") == "open" and position.get("recoveryState") in {
            "one_sided",
            "recovery_stopped",
            "terminal_one_sided",
        }

    @staticmethod
    def _analog_pair_already_open(
        position: dict[str, Any],
        pair: dict[str, Any],
        open_positions: list[dict[str, Any]],
    ) -> bool:
        pair_poly = str(pair.get("polyId") or "")
        pair_kalshi = str(pair.get("kalshiId") or "")
        for other in open_positions:
            if str(other.get("id") or "") == str(position.get("id") or ""):
                continue
            if other.get("status") != "open":
                continue
            if str(other.get("polyId") or "") == pair_poly and str(other.get("kalshiId") or "") == pair_kalshi:
                return True
        return False

    def _analog_recovery_position(
        self,
        position: dict[str, Any],
        pair: dict[str, Any],
        poly: dict[str, Any],
        kalshi: dict[str, Any],
    ) -> dict[str, Any] | None:
        missing_venue = str(position.get("missingVenue") or "")
        filled_venue = str(position.get("filledVenue") or "")
        yes_mapping = str(pair.get("yesMapping") or pair.get("yes_mapping") or "kalshi_yes")

        if missing_venue == "polymarket":
            if filled_venue != "kalshi":
                return None
            if str(pair.get("kalshiId") or "") != str(position.get("kalshiId") or ""):
                return None
            if str(pair.get("polyId") or "") == str(position.get("polyId") or ""):
                return None
            derived = self._actions_for_filled_leg("kalshi", str(position.get("kalshiAction") or ""), yes_mapping)
        elif missing_venue == "kalshi":
            if filled_venue != "polymarket":
                return None
            if str(pair.get("polyId") or "") != str(position.get("polyId") or ""):
                return None
            if str(pair.get("kalshiId") or "") == str(position.get("kalshiId") or ""):
                return None
            derived = self._actions_for_filled_leg("polymarket", str(position.get("polyAction") or ""), yes_mapping)
        else:
            return None

        if not derived:
            return None
        direction, poly_action, kalshi_action = derived
        analog = dict(position)
        analog.update(
            {
                "polyId": pair["polyId"],
                "polyTitle": pair["polyTitle"],
                "polyEndDate": poly.get("end_date") or "",
                "kalshiId": pair["kalshiId"],
                "kalshiTitle": pair["kalshiTitle"],
                "kalshiEndDate": kalshi.get("end_date") or "",
                "pairId": pair.get("id") or f"{pair['polyId']}::{pair['kalshiId']}",
                "direction": direction,
                "yesMapping": yes_mapping,
                "polyAction": poly_action,
                "kalshiAction": kalshi_action,
                "analogRecoveryFromPairId": position.get("pairId") or self._position_pair_id(position),
                "analogRecoveryFromPolyId": position.get("polyId"),
                "analogRecoveryFromKalshiId": position.get("kalshiId"),
            }
        )
        return analog

    @staticmethod
    def _actions_for_filled_leg(
        filled_venue: str,
        filled_action: str,
        yes_mapping: str,
    ) -> tuple[str, str, str] | None:
        action = filled_action.upper()
        for direction in ("A", "B"):
            poly_action, kalshi_action = direction_actions(direction, yes_mapping)  # type: ignore[arg-type]
            if filled_venue == "polymarket" and poly_action == action:
                return direction, poly_action, kalshi_action
            if filled_venue == "kalshi" and kalshi_action == action:
                return direction, poly_action, kalshi_action
        return None

    @staticmethod
    def _position_pair_id(position: dict[str, Any]) -> str:
        return f"{position.get('polyId')}::{position.get('kalshiId')}"

    @staticmethod
    def _pair_from_position(position: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": position.get("pairId") or BotController._position_pair_id(position),
            "polyId": position["polyId"],
            "polyTitle": position["polyTitle"],
            "kalshiId": position["kalshiId"],
            "kalshiTitle": position["kalshiTitle"],
            "yesMapping": position.get("yesMapping") or "kalshi_yes",
        }

    @staticmethod
    def _venue_label(venue: str) -> str:
        return "Polymarket" if venue == "polymarket" else "Kalshi"

    @staticmethod
    def _venue_end_date(position: dict[str, Any], market: dict[str, Any] | None, venue: str) -> str:
        market = market or {}
        if venue == "polymarket":
            return str(market.get("end_date") or position.get("polyEndDate") or "")
        return str(
            market.get("expiration_time")
            or market.get("latest_expiration_time")
            or market.get("end_date")
            or position.get("kalshiEndDate")
            or ""
        )

    @staticmethod
    def _market_status(market: dict[str, Any] | None) -> str:
        return str((market or {}).get("status") or "")

    @staticmethod
    def _market_result(market: dict[str, Any] | None) -> str:
        return str((market or {}).get("result") or "")

    @classmethod
    def _market_resolution_signal(cls, market: dict[str, Any] | None) -> dict[str, str] | None:
        market = market or {}
        status = cls._market_status(market).strip().lower()
        if status in {"settled", "determined", "resolved", "finalized"}:
            return {"reason": f"market_status_{status}"}
        if cls._market_result(market):
            return {"reason": "market_result_available"}
        if market.get("resolved") is True:
            return {"reason": "market_marked_resolved"}
        return None

    @classmethod
    def _market_trade_closed_signal(cls, market: dict[str, Any] | None, end_date: str) -> dict[str, str] | None:
        market = market or {}
        status = cls._market_status(market).strip().lower()
        if status in {"closed", "expired"}:
            return {"reason": f"market_status_{status}"}
        if market.get("closed") is True or market.get("archived") is True:
            return {"reason": "market_marked_closed"}
        if market.get("active") is False and status not in {"open", "active", "unopened"}:
            return {"reason": "market_inactive"}
        end_dt = cls._parse_market_datetime(end_date)
        if end_dt and end_dt <= datetime.now(timezone.utc):
            return {"reason": "market_end_time_elapsed"}
        return None

    @staticmethod
    def _parse_market_datetime(value: str | None) -> datetime | None:
        if not value:
            return None
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            return None

    @classmethod
    def _latest_date(cls, first: str | None, second: str | None) -> str:
        first_dt = cls._parse_market_datetime(first)
        second_dt = cls._parse_market_datetime(second)
        if first_dt and second_dt:
            return (first if first_dt >= second_dt else second) or ""
        return first or second or ""

    @staticmethod
    def _merge_market_changes(first: dict[str, Any], second: dict[str, Any]) -> dict[str, Any]:
        return {
            "changed": bool(first.get("changed") or second.get("changed")),
            "sequence": max(int(first.get("sequence") or 0), int(second.get("sequence") or 0)),
            "all": bool(first.get("all") or second.get("all")),
            "polyIds": sorted({*(first.get("polyIds") or []), *(second.get("polyIds") or [])}),
            "kalshiIds": sorted({*(first.get("kalshiIds") or []), *(second.get("kalshiIds") or [])}),
        }

    @staticmethod
    def _public_settings(settings: dict[str, Any]) -> dict[str, Any]:
        public = dict(settings)
        public["telegramConfigured"] = bool(public.get("telegram_bot_token") and public.get("telegram_chat_id"))
        public["telegram_bot_token"] = ""
        return public


bot_controller = BotController()
