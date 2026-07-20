import asyncio
import json
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_DOWN
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field

import kalshi as kalshi_data
import polymarket_data as poly_data
from arb_math import poly_fee_per_contract, poly_fee_source
from market_stream import market_stream
from store import store

EXECUTION_VERSION = "low-latency-ack-v2"
ExecutionStrategy = Literal["sequential", "concurrent_fok"]
_POLY_TOKEN_CACHE: dict[tuple[str, str], str] = {}
_POLY_CLIENT_LOCK = threading.RLock()
_POLY_CLIENT_CACHE: dict[str, Any] = {"key": None, "client": None}
_KALSHI_CLIENT_LOCK = threading.RLock()
_KALSHI_CLIENT: httpx.Client | None = None
_POLY_VERIFY_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="poly-inventory-verify")
DEFAULT_OPEN_MAX_LEG_SLIPPAGE = Decimal("0.01")
DEFAULT_OPEN_LIQUIDITY_BUFFER = Decimal("0.85")
POLY_MIN_MARKET_BUY_DOLLARS = Decimal("1")
POLY_GEOBLOCK_URL = os.getenv("POLYMARKET_GEOBLOCK_URL", "https://polymarket.com/api/geoblock")
POLY_GEOBLOCK_CACHE_SECONDS = float(os.getenv("POLYMARKET_GEOBLOCK_CACHE_SECONDS", "300") or 300)
_POLY_GEOBLOCK_LOCK = threading.RLock()
_POLY_GEOBLOCK_CACHE: dict[str, Any] = {"checked_at": 0.0, "status": None}


class RecoverableExecutionMiss(RuntimeError):
    """Recoverable execution skip that should not trip fatal bot breakers."""


class PreTradeOpenMiss(RecoverableExecutionMiss):
    """Recoverable open skip before either venue receives an order."""


class ExecutionSnapshotMiss(RecoverableExecutionMiss):
    """Required synchronized books were unavailable inside the latency budget."""


class LiquidityMiss(RecoverableExecutionMiss):
    """Exchange/order-book liquidity vanished before a full paired fill."""


class PreTradePriceMoveError(PreTradeOpenMiss):
    def __init__(
        self,
        venue: str,
        action: str,
        current_price: Decimal,
        limit_price: Decimal,
        *,
        detail: str = "",
    ) -> None:
        message = f"{venue} {action} ask moved to {current_price}, above max {limit_price}"
        if detail:
            message = f"{message}. {detail}"
        super().__init__(message)
        self.venue = venue
        self.action = action
        self.current_price = current_price
        self.limit_price = limit_price


class PolymarketTradingRestricted(RuntimeError):
    """Polymarket rejected or would reject new orders from this execution region."""


class PendingPolymarketOrderError(RuntimeError):
    """An accepted Polymarket order has no conclusive terminal state yet."""

    def __init__(self, message: str, *, intent_id: str, order_id: str, market_id: str) -> None:
        super().__init__(message)
        self.intent_id = intent_id
        self.order_id = order_id
        self.market_id = market_id


class OneSidedOpenError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        filled_leg: dict[str, Any],
        missing_leg: dict[str, Any],
        unwind: dict[str, Any],
    ) -> None:
        super().__init__(message)
        self.filled_leg = filled_leg
        self.missing_leg = missing_leg
        self.unwind = unwind

    def to_dict(self) -> dict[str, Any]:
        return {
            "message": str(self),
            "filledLeg": self.filled_leg,
            "missingLeg": self.missing_leg,
            "unwind": self.unwind,
        }


class OpenTradeRequest(BaseModel):
    poly_id: str
    kalshi_id: str
    poly_action: Literal["YES", "NO"]
    kalshi_action: Literal["YES", "NO"]
    contracts: Decimal = Field(gt=0)
    max_poly_price: Decimal = Field(gt=0, lt=1)
    max_kalshi_price: Decimal = Field(gt=0, lt=1)
    max_total_cost: Decimal = Field(gt=0)
    first_venue: Literal["auto", "polymarket", "kalshi"] = "auto"
    market_data_max_age_ms: int = Field(default=1000, ge=100, le=60_000)
    max_book_skew_ms: int = Field(default=250, ge=0, le=60_000)
    exact_book_fallback: bool = True
    execution_strategy: ExecutionStrategy = "sequential"
    max_leg_slippage: Decimal = Field(default=DEFAULT_OPEN_MAX_LEG_SLIPPAGE, ge=0, le=Decimal("0.5"))
    liquidity_buffer: Decimal = Field(default=DEFAULT_OPEN_LIQUIDITY_BUFFER, ge=Decimal("0.1"), le=Decimal("1"))
    allow_shrink: bool = False
    poly_fee: Decimal = Field(default=Decimal("0"), ge=0, le=Decimal("1"))
    kalshi_fee: Decimal = Field(default=Decimal("0"), ge=0, le=Decimal("1"))
    min_net_edge: Decimal = Field(default=Decimal("0"), ge=0, le=Decimal("1"))
    skip_liquidity_guard: bool = False
    allow_edge_aware_caps: bool = False


class CloseTradeRequest(BaseModel):
    poly_id: str
    kalshi_id: str
    poly_action: Literal["YES", "NO"]
    kalshi_action: Literal["YES", "NO"]
    contracts: Decimal = Field(gt=0)
    min_poly_price: Decimal = Field(gt=0, lt=1)
    min_kalshi_price: Decimal = Field(gt=0, lt=1)
    min_total_proceeds: Decimal = Field(ge=0)
    first_venue: Literal["auto", "polymarket", "kalshi"] = "auto"
    market_data_max_age_ms: int = Field(default=1000, ge=100, le=60_000)
    execution_strategy: ExecutionStrategy = "sequential"


class CounterpartFillRequest(BaseModel):
    poly_id: str
    kalshi_id: str
    poly_action: Literal["YES", "NO"]
    kalshi_action: Literal["YES", "NO"]
    missing_venue: Literal["polymarket", "kalshi"]
    contracts: Decimal = Field(gt=0)
    max_poly_price: Decimal = Field(gt=0, lt=1)
    max_kalshi_price: Decimal = Field(gt=0, lt=1)
    market_data_max_age_ms: int = Field(default=1000, ge=100, le=60_000)


def _money(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.000001"))


def _count(value: Decimal) -> Decimal:
    return value.quantize(Decimal("1"), rounding=ROUND_DOWN)


def _ceil_count(value: Decimal) -> Decimal:
    return value.quantize(Decimal("1"), rounding=ROUND_CEILING)


def _price(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.0001"))


def _poly_exact_share_limit_price(
    displayed_ask: Decimal,
    contracts: Decimal,
    max_spend: Decimal,
) -> Decimal:
    """Return a marketable price whose exact-share maker amount has cent precision."""
    tick = Decimal("0.001")
    candidate = displayed_ask.quantize(tick, rounding=ROUND_CEILING)
    max_price = max_spend / contracts
    while candidate <= max_price and candidate < Decimal("1"):
        cost = contracts * candidate
        if cost == cost.quantize(Decimal("0.01")):
            return candidate
        candidate += tick
    raise LiquidityMiss(
        "Polymarket exact-share order has no marketable cent-precise price "
        "inside the edge-aware spend cap"
    )


def _elapsed_ms(start: float) -> float:
    return round((time.perf_counter() - start) * 1000, 3)


def _finish_timing(timing: dict[str, Any], started_at: float) -> dict[str, Any]:
    finished = dict(timing)
    finished["totalMs"] = _elapsed_ms(started_at)
    return finished


def _attach_timing(exc: Exception, timing: dict[str, Any]) -> Exception:
    try:
        setattr(exc, "timing", dict(timing))
    except Exception:
        pass
    return exc


def _timed_call(fn, *args, **kwargs) -> tuple[Any, float]:
    started_at = time.perf_counter()
    try:
        return fn(*args, **kwargs), _elapsed_ms(started_at)
    except Exception as exc:
        _attach_timing(exc, {"callMs": _elapsed_ms(started_at)})
        raise


def min_poly_market_buy_contracts(poly_price: Decimal | float | str) -> Decimal:
    price = Decimal(str(poly_price or "0"))
    if price <= 0:
        return Decimal("1")
    return _ceil_count(POLY_MIN_MARKET_BUY_DOLLARS / price)


def _poly_minimum_message(contracts: Decimal, poly_ask: Decimal, min_contracts: Decimal) -> str:
    poly_spend = _money(contracts * poly_ask)
    min_total = _money(min_contracts * poly_ask)
    return (
        f"Polymarket market buy notional {poly_spend} is below the $1 minimum. "
        f"At the current Polymarket ask {poly_ask}, use at least {min_contracts} contracts "
        f"(about ${min_total} on the Polymarket leg)."
    )


async def execute_open_trade(req: OpenTradeRequest) -> dict:
    started_at = time.perf_counter()
    timing: dict[str, Any] = {
        "executionStrategy": req.execution_strategy,
        "skipLiquidityGuard": bool(req.skip_liquidity_guard),
        "allowEdgeAwareCaps": bool(req.allow_edge_aware_caps),
        "retried": False,
    }
    requested_contracts = _count(req.contracts)
    try:
        fetch_started = time.perf_counter()
        poly_markets, kalshi_markets, snapshot_meta = await _fresh_pair_markets(
            req.poly_id,
            req.kalshi_id,
            req.market_data_max_age_ms,
            req.max_book_skew_ms,
            req.exact_book_fallback,
        )
        timing["freshMarketFetchMs"] = _elapsed_ms(fetch_started)
        timing["executionSnapshot"] = snapshot_meta
        if not poly_markets:
            raise ValueError(f"Polymarket market not found: {req.poly_id}")
        if not kalshi_markets:
            raise ValueError(f"Kalshi market not found: {req.kalshi_id}")
        guarded_req = req
        liquidity_guard = None
        if not req.skip_liquidity_guard:
            guard_started = time.perf_counter()
            guarded_req, liquidity_guard = await _guard_open_trade_liquidity(req, poly_markets[0], kalshi_markets[0])
            timing["liquidityGuardMs"] = _elapsed_ms(guard_started)
        else:
            timing["liquidityGuardMs"] = 0.0
        cap_started = time.perf_counter()
        guarded_req, cap_guard = _apply_edge_aware_open_caps(guarded_req, poly_markets[0], kalshi_markets[0])
        timing["edgeAwareCapsMs"] = _elapsed_ms(cap_started)
        timing["edgeAwareCapsAdjusted"] = bool(cap_guard)
        if cap_guard:
            liquidity_guard = {
                **(liquidity_guard or {}),
                "edgeAwareCaps": cap_guard,
            }
        try:
            execute_started = time.perf_counter()
            result = await asyncio.to_thread(_execute_open_trade_sync, guarded_req, poly_markets[0], kalshi_markets[0])
            timing["executeOpenMs"] = _elapsed_ms(execute_started)
        except Exception as exc:
            timing["executeOpenMs"] = _elapsed_ms(execute_started)
            if isinstance(getattr(exc, "timing", None), dict):
                timing.update(getattr(exc, "timing"))
            if not _can_retry_open_after_liquidity_rejection(exc, guarded_req):
                raise
            timing["retried"] = True
            timing["initialOpenError"] = str(exc)
            retry_started = time.perf_counter()
            retry_req, retry_guard = await _build_liquidity_retry_request(guarded_req, poly_markets[0], kalshi_markets[0])
            try:
                result = await asyncio.to_thread(_execute_open_trade_sync, retry_req, poly_markets[0], kalshi_markets[0])
            except Exception as retry_exc:
                timing["retryMs"] = _elapsed_ms(retry_started)
                if isinstance(getattr(retry_exc, "timing", None), dict):
                    timing.update({f"retry{key[0].upper()}{key[1:]}": value for key, value in getattr(retry_exc, "timing").items()})
                raise RuntimeError(f"{exc}. Smaller retry also failed: {retry_exc}") from retry_exc
            timing["retryMs"] = _elapsed_ms(retry_started)
            liquidity_guard = {
                **(liquidity_guard or {}),
                "retry": retry_guard,
            }
        filled_contracts = _count(Decimal(str(result.get("contracts") or "0")))
        remaining_contracts = max(Decimal("0"), requested_contracts - filled_contracts)
        result["requested_contracts"] = str(requested_contracts)
        result["remaining_contracts"] = str(remaining_contracts)
        result["shrink_applied"] = remaining_contracts > 0
        if liquidity_guard:
            result["liquidity_guard"] = liquidity_guard
        sync_timing = result.get("timing") if isinstance(result.get("timing"), dict) else {}
        result["timing"] = _finish_timing({**timing, **sync_timing}, started_at)
        return result
    except Exception as exc:
        if isinstance(getattr(exc, "timing", None), dict):
            timing.update(getattr(exc, "timing"))
        _attach_timing(exc, _finish_timing(timing, started_at))
        raise


async def execute_close_trade(req: CloseTradeRequest) -> dict:
    poly_markets, kalshi_markets, _ = await _fresh_pair_markets(
        req.poly_id,
        req.kalshi_id,
        req.market_data_max_age_ms,
    )
    if not poly_markets:
        raise ValueError(f"Polymarket market not found: {req.poly_id}")
    if not kalshi_markets:
        raise ValueError(f"Kalshi market not found: {req.kalshi_id}")
    return await asyncio.to_thread(_execute_close_trade_sync, req, poly_markets[0], kalshi_markets[0])


async def execute_counterpart_fill(req: CounterpartFillRequest) -> dict:
    poly_markets, kalshi_markets, _ = await _fresh_pair_markets(
        req.poly_id,
        req.kalshi_id,
        req.market_data_max_age_ms,
    )
    if not poly_markets:
        raise ValueError(f"Polymarket market not found: {req.poly_id}")
    if not kalshi_markets:
        raise ValueError(f"Kalshi market not found: {req.kalshi_id}")
    return await asyncio.to_thread(_execute_counterpart_fill_sync, req, poly_markets[0], kalshi_markets[0])


def _apply_edge_aware_open_caps(
    req: OpenTradeRequest,
    poly_market: dict,
    kalshi_market: dict,
) -> tuple[OpenTradeRequest, dict[str, Any] | None]:
    if not req.allow_edge_aware_caps:
        return req, None

    contracts = _count(req.contracts)
    poly_ask = _side_ask(poly_market, req.poly_action)
    kalshi_ask = _side_ask(kalshi_market, req.kalshi_action)
    if poly_ask <= 0 or kalshi_ask <= 0:
        return req, None

    original_poly_cap = req.max_poly_price
    poly_moved = poly_ask > original_poly_cap
    kalshi_moved = kalshi_ask > req.max_kalshi_price
    max_poly_edge_price = original_poly_cap + req.max_leg_slippage
    max_kalshi_edge_price = req.max_kalshi_price + req.max_leg_slippage
    if poly_ask >= Decimal("1") or kalshi_ask >= Decimal("1"):
        raise PreTradeOpenMiss(
            "Live ask moved before entry and cannot be used as an edge-aware cap: "
            f"Polymarket {req.poly_action} {poly_ask}, Kalshi {req.kalshi_action} {kalshi_ask}."
        )
    if poly_ask > max_poly_edge_price:
        raise PreTradePriceMoveError(
            "Polymarket",
            req.poly_action,
            poly_ask,
            req.max_poly_price,
            detail=f"Move exceeds max slippage cap {max_poly_edge_price}.",
        )
    if kalshi_ask > max_kalshi_edge_price:
        raise PreTradePriceMoveError(
            "Kalshi",
            req.kalshi_action,
            kalshi_ask,
            req.max_kalshi_price,
            detail=f"Move exceeds max slippage cap {max_kalshi_edge_price}.",
        )

    poly_cap = _max_poly_price_for_edge(req, poly_market, kalshi_ask, max_poly_edge_price)
    if poly_ask > poly_cap:
        raise PreTradePriceMoveError(
            "Polymarket",
            req.poly_action,
            poly_ask,
            original_poly_cap,
            detail=f"Fresh price exceeds the fee-adjusted edge cap {poly_cap}.",
        )

    poly_fee_amount = Decimal(str(poly_fee_per_contract(float(poly_ask), float(req.poly_fee), poly_market)))
    poly_fees = contracts * poly_fee_amount
    kalshi_fees = contracts * req.kalshi_fee * kalshi_ask * (Decimal("1") - kalshi_ask)
    total_cost = (contracts * poly_ask) + poly_fees + (contracts * kalshi_ask) + kalshi_fees
    net_edge = ((contracts - total_cost) / contracts) if contracts > 0 else Decimal("-1")
    gross_edge = Decimal("1") - poly_ask - kalshi_ask
    if net_edge < req.min_net_edge:
        details = (
            f"Fresh net edge {(net_edge * 100):.2f}% is below "
            f"threshold {(req.min_net_edge * 100):.2f}%."
        )
        if kalshi_moved:
            raise PreTradePriceMoveError("Kalshi", req.kalshi_action, kalshi_ask, req.max_kalshi_price, detail=details)
        raise PreTradePriceMoveError("Polymarket", req.poly_action, poly_ask, req.max_poly_price, detail=details)

    cap_poly_fee = Decimal(str(poly_fee_per_contract(float(poly_cap), float(req.poly_fee), poly_market)))
    cap_total_cost = contracts * (
        poly_cap + cap_poly_fee + kalshi_ask + (req.kalshi_fee * kalshi_ask * (Decimal("1") - kalshi_ask))
    )
    adjusted = req.model_copy(
        update={
            "max_poly_price": poly_cap,
            "max_kalshi_price": kalshi_ask,
            "max_total_cost": _money(cap_total_cost),
        }
    )
    return adjusted, {
        "reason": "edge_aware_cap_adjustment",
        "contracts": str(contracts),
        "polyAction": req.poly_action,
        "kalshiAction": req.kalshi_action,
        "previousMaxPolyPrice": str(req.max_poly_price),
        "previousMaxKalshiPrice": str(req.max_kalshi_price),
        "adjustedMaxPolyPrice": str(poly_cap),
        "adjustedMaxKalshiPrice": str(kalshi_ask),
        "previousMaxTotalCost": str(req.max_total_cost),
        "adjustedMaxTotalCost": str(_money(cap_total_cost)),
        "grossEdge": str(gross_edge),
        "netEdge": str(net_edge),
        "minNetEdge": str(req.min_net_edge),
        "maxLegSlippage": str(req.max_leg_slippage),
        "polyFeePerContract": str(poly_fee_amount),
        "polyFeeSource": poly_fee_source(poly_market),
    }


def _max_poly_price_for_edge(
    req: OpenTradeRequest,
    poly_market: dict,
    kalshi_ask: Decimal,
    slippage_cap: Decimal,
) -> Decimal:
    current = _side_ask(poly_market, req.poly_action)
    upper = min(slippage_cap, Decimal("0.999"))
    tick = Decimal("0.001")
    best = current
    candidate = current
    kalshi_cost = kalshi_ask + (req.kalshi_fee * kalshi_ask * (Decimal("1") - kalshi_ask))
    while candidate <= upper:
        poly_fee = Decimal(str(poly_fee_per_contract(float(candidate), float(req.poly_fee), poly_market)))
        net_edge = Decimal("1") - candidate - poly_fee - kalshi_cost
        if net_edge < req.min_net_edge:
            break
        best = candidate
        candidate += tick
    return best


def _execute_open_trade_sync(req: OpenTradeRequest, poly_market: dict, kalshi_market: dict) -> dict:
    sync_started = time.perf_counter()
    validation_started = time.perf_counter()
    timing: dict[str, Any] = {
        "executionStrategy": req.execution_strategy,
    }
    _remember_poly_market_tokens(poly_market)
    contracts = _count(req.contracts)
    if contracts <= 0:
        raise ValueError("Trade size rounds below 1 whole contract")

    poly_ask = _side_ask(poly_market, req.poly_action)
    kalshi_ask = _side_ask(kalshi_market, req.kalshi_action)
    if poly_ask <= 0:
        raise ValueError(f"Polymarket {req.poly_action} ask is unavailable")
    if kalshi_ask <= 0:
        raise ValueError(f"Kalshi {req.kalshi_action} ask is unavailable")
    if poly_ask > req.max_poly_price:
        raise PreTradePriceMoveError("Polymarket", req.poly_action, poly_ask, req.max_poly_price)
    if kalshi_ask > req.max_kalshi_price:
        raise PreTradePriceMoveError("Kalshi", req.kalshi_action, kalshi_ask, req.max_kalshi_price)

    poly_spend = _money(contracts * poly_ask)
    kalshi_spend = _money(contracts * kalshi_ask)
    total_spend = poly_spend + kalshi_spend
    min_poly_contracts = min_poly_market_buy_contracts(poly_ask)
    if contracts < min_poly_contracts or poly_spend < POLY_MIN_MARKET_BUY_DOLLARS:
        raise ValueError(_poly_minimum_message(contracts, poly_ask, min_poly_contracts))
    if total_spend > req.max_total_cost:
        raise ValueError(f"Current gross spend {total_spend} exceeds max {req.max_total_cost}")

    max_poly_spend = _money(req.max_total_cost - kalshi_spend)
    if max_poly_spend < poly_spend:
        raise ValueError(f"Polymarket spend cap {max_poly_spend} is below required spend {poly_spend}")

    geo_started = time.perf_counter()
    try:
        _ensure_polymarket_open_allowed()
    except Exception as exc:
        timing["polyGeoblockCheckMs"] = _elapsed_ms(geo_started)
        timing["syncTotalMs"] = _elapsed_ms(sync_started)
        _attach_timing(exc, timing)
        raise
    timing["polyGeoblockCheckMs"] = _elapsed_ms(geo_started)

    first_venue = _resolve_open_first_venue(req.first_venue, poly_market, kalshi_market)
    if req.execution_strategy == "concurrent_fok":
        # Concurrent submission is unsafe while Polymarket can acknowledge an
        # order as delayed. A Kalshi unwind can race a late Polymarket fill.
        first_venue = "polymarket"
        timing["strategyOverride"] = "polymarket_first_sequential"
    timing["firstVenue"] = first_venue
    timing["preSubmitValidationMs"] = _elapsed_ms(validation_started)

    if req.execution_strategy == "concurrent_fok" and "strategyOverride" not in timing:
        poly_result, kalshi_result, concurrent_timing = _execute_concurrent_open(
            req,
            contracts,
            poly_spend,
            poly_ask,
            kalshi_spend,
            kalshi_ask,
            max_poly_spend,
        )
        first_venue = "concurrent_fok"
        timing["firstVenue"] = first_venue
        timing.update(concurrent_timing)
    elif first_venue == "polymarket":
        order_started = time.perf_counter()
        try:
            poly_result = _place_poly_buy(
                req.poly_id,
                req.poly_action,
                contracts,
                poly_spend,
                poly_ask,
                max_poly_spend,
            )
        except Exception as exc:
            timing["polyOrderMs"] = _elapsed_ms(order_started)
            timing["syncTotalMs"] = _elapsed_ms(sync_started)
            _attach_timing(exc, timing)
            raise
        timing["polyOrderMs"] = _elapsed_ms(order_started)

        order_started = time.perf_counter()
        try:
            kalshi_result = _place_kalshi_buy(
                req.kalshi_id,
                req.kalshi_action,
                contracts,
                req.max_kalshi_price,
            )
        except Exception as exc:
            timing["kalshiOrderMs"] = _elapsed_ms(order_started)
            timing["syncTotalMs"] = _elapsed_ms(sync_started)
            _attach_timing(exc, timing)
            unwind = _try_unwind_poly(req.poly_id, req.poly_action, contracts)
            message = (
                f"Kalshi leg failed after Polymarket fill: {exc}. "
                f"Polymarket unwind attempted: {unwind}"
            )
            if not unwind.get("ok"):
                error = OneSidedOpenError(
                    message,
                    filled_leg=_open_leg(
                        "polymarket",
                        req.poly_id,
                        req.poly_action,
                        contracts,
                        poly_ask,
                        poly_spend,
                        poly_result,
                    ),
                    missing_leg=_open_leg(
                        "kalshi",
                        req.kalshi_id,
                        req.kalshi_action,
                        contracts,
                        kalshi_ask,
                        kalshi_spend,
                        {"error": str(exc)},
                    ),
                    unwind=unwind,
                )
                _attach_timing(error, timing)
                raise error from exc
            error = RuntimeError(message)
            _attach_timing(error, timing)
            raise error from exc
        timing["kalshiOrderMs"] = _elapsed_ms(order_started)
    else:
        order_started = time.perf_counter()
        try:
            kalshi_result = _place_kalshi_buy(
                req.kalshi_id,
                req.kalshi_action,
                contracts,
                req.max_kalshi_price,
            )
        except Exception as exc:
            timing["kalshiOrderMs"] = _elapsed_ms(order_started)
            timing["syncTotalMs"] = _elapsed_ms(sync_started)
            _attach_timing(exc, timing)
            raise
        timing["kalshiOrderMs"] = _elapsed_ms(order_started)

        order_started = time.perf_counter()
        try:
            poly_result = _place_poly_buy(
                req.poly_id,
                req.poly_action,
                contracts,
                poly_spend,
                poly_ask,
                max_poly_spend,
            )
        except Exception as exc:
            timing["polyOrderMs"] = _elapsed_ms(order_started)
            timing["syncTotalMs"] = _elapsed_ms(sync_started)
            _attach_timing(exc, timing)
            unwind = _try_unwind_kalshi(req.kalshi_id, req.kalshi_action, contracts)
            message = (
                f"Polymarket leg failed after Kalshi fill: {exc}. "
                f"Kalshi unwind attempted: {unwind}"
            )
            if not unwind.get("ok"):
                error = OneSidedOpenError(
                    message,
                    filled_leg=_open_leg(
                        "kalshi",
                        req.kalshi_id,
                        req.kalshi_action,
                        contracts,
                        kalshi_ask,
                        kalshi_spend,
                        kalshi_result,
                    ),
                    missing_leg=_open_leg(
                        "polymarket",
                        req.poly_id,
                        req.poly_action,
                        contracts,
                        poly_ask,
                        poly_spend,
                        {"error": str(exc)},
                    ),
                    unwind=unwind,
                )
                _attach_timing(error, timing)
                raise error from exc
            error = RuntimeError(message)
            _attach_timing(error, timing)
            raise error from exc
        timing["polyOrderMs"] = _elapsed_ms(order_started)

    timing["syncTotalMs"] = _elapsed_ms(sync_started)
    actual_poly_spend = Decimal(str(poly_result.get("filled_cost") or poly_spend))
    actual_poly_price = _money(actual_poly_spend / contracts)
    actual_total_spend = actual_poly_spend + kalshi_spend
    if actual_total_spend > req.max_total_cost:
        raise RuntimeError(
            f"Confirmed gross spend {actual_total_spend} exceeds max {req.max_total_cost}"
        )

    return {
        "status": "opened",
        "execution_version": EXECUTION_VERSION,
        "first_venue": first_venue,
        "contracts": str(contracts),
        "poly": {
            "market_id": req.poly_id,
            "action": req.poly_action,
            "price": str(actual_poly_price),
            "spend": str(actual_poly_spend),
            "order": poly_result,
        },
        "kalshi": {
            "ticker": req.kalshi_id,
            "action": req.kalshi_action,
            "price": str(kalshi_ask),
            "spend": str(kalshi_spend),
            "order": kalshi_result,
        },
        "gross_spend": str(actual_total_spend),
        "timing": timing,
    }


def _execute_close_trade_sync(req: CloseTradeRequest, poly_market: dict, kalshi_market: dict) -> dict:
    _remember_poly_market_tokens(poly_market)
    contracts = _count(req.contracts)
    if contracts <= 0:
        raise ValueError("Trade size rounds below 1 whole contract")

    poly_bid = _side_bid(poly_market, req.poly_action)
    kalshi_bid = _side_bid(kalshi_market, req.kalshi_action)
    if poly_bid <= 0:
        raise ValueError(f"Polymarket {req.poly_action} bid is unavailable")
    if kalshi_bid <= 0:
        raise ValueError(f"Kalshi {req.kalshi_action} bid is unavailable")
    if poly_bid < req.min_poly_price:
        raise ValueError(f"Polymarket {req.poly_action} bid moved to {poly_bid}, below min {req.min_poly_price}")
    if kalshi_bid < req.min_kalshi_price:
        raise ValueError(f"Kalshi {req.kalshi_action} bid moved to {kalshi_bid}, below min {req.min_kalshi_price}")

    poly_proceeds = _money(contracts * poly_bid)
    kalshi_proceeds = _money(contracts * kalshi_bid)
    total_proceeds = poly_proceeds + kalshi_proceeds
    if total_proceeds < req.min_total_proceeds:
        raise ValueError(f"Current gross proceeds {total_proceeds} below min {req.min_total_proceeds}")

    _verify_close_inventory(req, contracts)

    first_venue = _resolve_first_venue(req.first_venue, poly_market, kalshi_market)
    if req.execution_strategy == "concurrent_fok":
        first_venue = "polymarket"

    if req.execution_strategy == "concurrent_fok" and first_venue == "concurrent_fok":
        poly_result, kalshi_result = _execute_concurrent_close(req, contracts, poly_bid, kalshi_bid)
        first_venue = "concurrent_fok"
    elif first_venue == "polymarket":
        poly_result = _place_poly_sell(req.poly_id, req.poly_action, contracts, req.min_poly_price)
        try:
            kalshi_result = _place_kalshi_sell_with_verified_fallback(
                req.kalshi_id, req.kalshi_action, contracts, req.min_kalshi_price
            )
        except Exception as exc:
            raise RuntimeError(f"Kalshi close leg failed after Polymarket close fill: {exc}") from exc
    else:
        kalshi_result = _place_kalshi_sell_with_verified_fallback(
            req.kalshi_id, req.kalshi_action, contracts, req.min_kalshi_price
        )
        try:
            poly_result = _place_poly_sell(req.poly_id, req.poly_action, contracts, req.min_poly_price)
        except Exception as exc:
            raise RuntimeError(f"Polymarket close leg failed after Kalshi close fill: {exc}") from exc

    return {
        "status": "closed",
        "execution_version": EXECUTION_VERSION,
        "first_venue": first_venue,
        "contracts": str(contracts),
        "poly": {
            "market_id": req.poly_id,
            "action": req.poly_action,
            "price": str(poly_bid),
            "gross_proceeds": str(poly_proceeds),
            "order": poly_result,
        },
        "kalshi": {
            "ticker": req.kalshi_id,
            "action": req.kalshi_action,
            "price": str(kalshi_bid),
            "gross_proceeds": str(kalshi_proceeds),
            "order": kalshi_result,
        },
        "gross_proceeds": str(total_proceeds),
    }


def _execute_counterpart_fill_sync(req: CounterpartFillRequest, poly_market: dict, kalshi_market: dict) -> dict:
    _remember_poly_market_tokens(poly_market)
    contracts = _count(req.contracts)
    if contracts <= 0:
        raise ValueError("Counterpart size rounds below 1 whole contract")

    if req.missing_venue == "polymarket":
        _ensure_polymarket_open_allowed()
        poly_ask = _side_ask(poly_market, req.poly_action)
        if poly_ask <= 0:
            raise ValueError(f"Polymarket {req.poly_action} ask is unavailable")
        if poly_ask > req.max_poly_price:
            raise PreTradePriceMoveError("Polymarket", req.poly_action, poly_ask, req.max_poly_price)
        poly_spend = _money(contracts * poly_ask)
        min_poly_contracts = min_poly_market_buy_contracts(poly_ask)
        if contracts < min_poly_contracts or poly_spend < POLY_MIN_MARKET_BUY_DOLLARS:
            raise ValueError(_poly_minimum_message(contracts, poly_ask, min_poly_contracts))
        max_poly_spend = _money(contracts * req.max_poly_price)
        poly_result = _place_poly_buy(
            req.poly_id,
            req.poly_action,
            contracts,
            poly_spend,
            poly_ask,
            max_poly_spend,
        )
        return {
            "status": "counterpart_filled",
            "execution_version": EXECUTION_VERSION,
            "missing_venue": "polymarket",
            "contracts": str(contracts),
            "poly": {
                "market_id": req.poly_id,
                "action": req.poly_action,
                "price": str(poly_ask),
                "spend": str(poly_spend),
                "order": poly_result,
            },
            "gross_spend": str(poly_spend),
        }

    kalshi_ask = _side_ask(kalshi_market, req.kalshi_action)
    if kalshi_ask <= 0:
        raise ValueError(f"Kalshi {req.kalshi_action} ask is unavailable")
    if kalshi_ask > req.max_kalshi_price:
        raise PreTradePriceMoveError("Kalshi", req.kalshi_action, kalshi_ask, req.max_kalshi_price)
    kalshi_spend = _money(contracts * kalshi_ask)
    kalshi_result = _place_kalshi_buy(
        req.kalshi_id,
        req.kalshi_action,
        contracts,
        req.max_kalshi_price,
    )
    return {
        "status": "counterpart_filled",
        "execution_version": EXECUTION_VERSION,
        "missing_venue": "kalshi",
        "contracts": str(contracts),
        "kalshi": {
            "ticker": req.kalshi_id,
            "action": req.kalshi_action,
            "price": str(kalshi_ask),
            "spend": str(kalshi_spend),
            "order": kalshi_result,
        },
        "gross_spend": str(kalshi_spend),
    }


def _open_leg(
    venue: str,
    market_id: str,
    action: str,
    contracts: Decimal,
    price: Decimal,
    spend: Decimal,
    order: dict[str, Any],
) -> dict[str, Any]:
    return {
        "venue": venue,
        "marketId": market_id,
        "action": action,
        "contracts": str(contracts),
        "price": str(price),
        "spend": str(spend),
        "order": order,
    }


def _resolve_first_venue(first_venue: str, poly_market: dict, kalshi_market: dict) -> str:
    if first_venue in ("polymarket", "kalshi"):
        return first_venue
    poly_liq = Decimal(str(poly_market.get("liquidity") or "0"))
    kalshi_liq = Decimal(str(kalshi_market.get("liquidity") or "0"))
    if poly_liq <= 0 and kalshi_liq <= 0:
        return "polymarket"
    if poly_liq <= 0:
        return "polymarket"
    if kalshi_liq <= 0:
        return "kalshi"
    return "polymarket" if poly_liq <= kalshi_liq else "kalshi"


def _resolve_open_first_venue(first_venue: str, poly_market: dict, kalshi_market: dict) -> str:
    if first_venue in ("polymarket", "kalshi"):
        return first_venue
    return _resolve_first_venue(first_venue, poly_market, kalshi_market)


def _side_ask(market: dict, action: str) -> Decimal:
    key = "yes_ask" if action == "YES" else "no_ask"
    return Decimal(str(market.get(key) or "0"))


def _side_bid(market: dict, action: str) -> Decimal:
    key = "yes_bid" if action == "YES" else "no_bid"
    return Decimal(str(market.get(key) or "0"))


async def _guard_open_trade_liquidity(
    req: OpenTradeRequest,
    poly_market: dict,
    kalshi_market: dict,
) -> tuple[OpenTradeRequest, dict[str, Any] | None]:
    requested_contracts = _count(req.contracts)
    direction_info = _direction_from_actions(req.poly_action, req.kalshi_action)
    if not direction_info or requested_contracts <= 0:
        return req, None
    direction, yes_mapping = direction_info

    depth = await market_stream.analyse_depth(
        req.poly_id,
        req.kalshi_id,
        edge_threshold=float(req.min_net_edge),
        max_leg_slippage=float(req.max_leg_slippage),
        max_bet_dollars=float(req.max_total_cost / req.liquidity_buffer),
        poly_fee=float(req.poly_fee),
        kalshi_fee=float(req.kalshi_fee),
        yes_mapping=yes_mapping,
        allow_rest_fallback=False,
    )
    direction_depth = depth.get(direction) or {}
    max_shares = Decimal(str(direction_depth.get("max_shares") or "0"))
    fresh_whole_contracts = _count(max_shares)
    buffered_contracts = _count(max_shares * req.liquidity_buffer)
    poly_ask = _side_ask(poly_market, req.poly_action)
    min_poly_contracts = min_poly_market_buy_contracts(poly_ask)
    poly_fee_source_value = str(depth.get("poly_fee_source") or poly_fee_source(poly_market))

    guard = {
        "direction": direction,
        "yesMapping": yes_mapping,
        "source": depth.get("source", ""),
        "requestedContracts": str(requested_contracts),
        "freshWholeContracts": str(fresh_whole_contracts),
        "bufferedContracts": str(buffered_contracts),
        "liquidityBuffer": str(req.liquidity_buffer),
        "maxLegSlippage": str(req.max_leg_slippage),
        "minPolyContracts": str(min_poly_contracts),
        "polyFee": str(req.poly_fee),
        "polyFeeSource": poly_fee_source_value,
        "kalshiFee": str(req.kalshi_fee),
        "minNetEdge": str(req.min_net_edge),
        "feeAdjusted": bool(
            req.poly_fee > 0 or req.kalshi_fee > 0 or poly_fee_source_value != "fallback"
        ),
    }
    preferred_first_venue = _preferred_first_venue_from_depth(direction_depth)
    if preferred_first_venue:
        guard["preferredFirstVenue"] = preferred_first_venue
        if req.first_venue == "auto":
            req = req.model_copy(update={"first_venue": preferred_first_venue})

    if poly_ask > 0 and requested_contracts < min_poly_contracts:
        guard["reason"] = "below_polymarket_minimum"
        raise ValueError(_poly_minimum_message(requested_contracts, poly_ask, min_poly_contracts))

    if fresh_whole_contracts < requested_contracts:
        guard["reason"] = "fresh_depth_below_requested"
    elif buffered_contracts < requested_contracts:
        guard["reason"] = "liquidity_buffer_applied"
    else:
        return req, guard

    if not req.allow_shrink:
        raise ValueError(
            "Fresh order-book depth is too thin for this FOK size: "
            f"requested {requested_contracts} contracts, buffered executable size is {buffered_contracts}. "
            "Refresh depth or use a smaller size."
        )

    adjusted_contracts = min(requested_contracts, buffered_contracts)
    if adjusted_contracts < min_poly_contracts:
        raise LiquidityMiss(
            "Fresh order-book depth is too thin after the volatility buffer: "
            f"buffered executable size is {buffered_contracts} contracts, "
            f"below the Polymarket $1 minimum of {min_poly_contracts} contracts."
        )

    guard["adjustedContracts"] = str(adjusted_contracts)
    return req.model_copy(update={"contracts": adjusted_contracts}), guard


def _preferred_first_venue_from_depth(direction_depth: dict[str, Any]) -> str | None:
    thin_leg = str(direction_depth.get("thin_leg") or "")
    if thin_leg.startswith("poly_"):
        return "polymarket"
    if thin_leg.startswith("kalshi_"):
        return "kalshi"
    leg_a = str(direction_depth.get("leg_a") or "")
    leg_b = str(direction_depth.get("leg_b") or "")
    try:
        leg_a_available = Decimal(str(direction_depth.get("leg_a_available") or "0"))
        leg_b_available = Decimal(str(direction_depth.get("leg_b_available") or "0"))
    except Exception:
        return None
    if leg_a_available <= 0 or leg_b_available <= 0:
        return None
    thin = leg_a if leg_a_available <= leg_b_available else leg_b
    if thin.startswith("poly_"):
        return "polymarket"
    if thin.startswith("kalshi_"):
        return "kalshi"
    return None


def _direction_from_actions(poly_action: str, kalshi_action: str) -> tuple[str, str] | None:
    if poly_action == "YES" and kalshi_action == "NO":
        return "A", "kalshi_yes"
    if poly_action == "NO" and kalshi_action == "YES":
        return "B", "kalshi_yes"
    if poly_action == "YES" and kalshi_action == "YES":
        return "A", "kalshi_no"
    if poly_action == "NO" and kalshi_action == "NO":
        return "B", "kalshi_no"
    return None


def _can_retry_open_after_liquidity_rejection(exc: Exception, req: OpenTradeRequest) -> bool:
    if not req.allow_shrink:
        return False
    return isinstance(exc, LiquidityMiss)


async def _build_liquidity_retry_request(
    req: OpenTradeRequest,
    poly_market: dict,
    kalshi_market: dict,
) -> tuple[OpenTradeRequest, dict[str, Any]]:
    current_contracts = _count(req.contracts)
    min_poly_contracts = min_poly_market_buy_contracts(_side_ask(poly_market, req.poly_action))
    retry_contracts = current_contracts - Decimal("1")
    if retry_contracts < min_poly_contracts:
        raise LiquidityMiss(
            "FOK liquidity vanished and the next smaller size would be below "
            f"the Polymarket $1 minimum of {min_poly_contracts} contracts."
        )
    retry_base = req.model_copy(update={"contracts": retry_contracts})
    guarded_retry, retry_guard = await _guard_open_trade_liquidity(retry_base, poly_market, kalshi_market)
    retry_guard = dict(retry_guard or {})
    retry_guard["retryFromContracts"] = str(current_contracts)
    retry_guard["retryContracts"] = str(_count(guarded_retry.contracts))
    return guarded_retry, retry_guard


async def _fresh_pair_markets(
    poly_id: str,
    kalshi_id: str,
    max_age_ms: int,
    max_skew_ms: int = 250,
    exact_fallback: bool = True,
) -> tuple[list[dict], list[dict], dict[str, Any]]:
    try:
        poly, kalshi, meta = await market_stream.execution_pair_snapshot(
            poly_id,
            kalshi_id,
            max_age_ms=max_age_ms,
            max_skew_ms=max_skew_ms,
            exact_fallback=exact_fallback,
        )
    except ValueError as exc:
        raise ExecutionSnapshotMiss(str(exc)) from exc
    return [poly], [kalshi], meta


def _market_is_fresh(market: dict, max_age_ms: int) -> bool:
    updated_at = str(market.get("live_updated_at") or "")
    if not updated_at:
        return False
    try:
        parsed = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
    except ValueError:
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    age_ms = (datetime.now(timezone.utc) - parsed).total_seconds() * 1000
    return age_ms <= max_age_ms


def _remember_poly_market_tokens(market: dict) -> None:
    market_id = str(market.get("id") or "")
    if not market_id:
        return
    token_ids = market.get("clobTokenIds") or []
    if isinstance(token_ids, str):
        import json

        try:
            token_ids = json.loads(token_ids)
        except Exception:
            token_ids = []
    if len(token_ids) >= 2:
        _POLY_TOKEN_CACHE[(market_id, "YES")] = str(token_ids[0])
        _POLY_TOKEN_CACHE[(market_id, "NO")] = str(token_ids[1])
    if market.get("yes_token_id"):
        _POLY_TOKEN_CACHE[(market_id, "YES")] = str(market["yes_token_id"])
    if market.get("no_token_id"):
        _POLY_TOKEN_CACHE[(market_id, "NO")] = str(market["no_token_id"])


def _poly_credentials() -> tuple[str, str | None]:
    private_key = os.getenv("POLYMARKET_PRIVATE_KEY", "").strip()
    wallet = os.getenv("POLYMARKET_FUNDER_ADDRESS", "").strip() or None
    if not private_key:
        raise RuntimeError("POLYMARKET_PRIVATE_KEY is not configured")
    return private_key, wallet


def _poly_secure_client():
    try:
        from polymarket import SecureClient
        from polymarket.models.clob import ApiKeyCreds
    except Exception as exc:
        raise RuntimeError("polymarket-client>=0.1.0b12 is not installed") from exc

    private_key, wallet = _poly_credentials()
    api_key = os.getenv("POLYMARKET_CLOB_API_KEY") or os.getenv("POLYMARKET_API_KEY")
    secret = os.getenv("POLYMARKET_CLOB_SECRET") or os.getenv("POLYMARKET_SECRET")
    passphrase = os.getenv("POLYMARKET_CLOB_PASSPHRASE") or os.getenv("POLYMARKET_PASSPHRASE")
    credentials = None
    if api_key and secret and passphrase:
        credentials = ApiKeyCreds(apiKey=api_key, secret=secret, passphrase=passphrase)
    cache_key = (private_key, wallet, api_key or "", secret or "", passphrase or "")
    with _POLY_CLIENT_LOCK:
        if _POLY_CLIENT_CACHE.get("key") != cache_key or _POLY_CLIENT_CACHE.get("client") is None:
            old_client = _POLY_CLIENT_CACHE.get("client")
            if old_client is not None:
                try:
                    old_client.close()
                except Exception:
                    pass
            _POLY_CLIENT_CACHE["key"] = cache_key
            _POLY_CLIENT_CACHE["client"] = SecureClient.create(
                private_key=private_key,
                wallet=wallet,
                credentials=credentials,
            )
        return _POLY_CLIENT_CACHE["client"]


def _poly_token_id(market_id: str, action: str) -> str:
    action = action.upper()
    cached = _POLY_TOKEN_CACHE.get((market_id, action)) or market_stream.poly_token_id(market_id, action)
    if cached:
        _POLY_TOKEN_CACHE[(market_id, action)] = cached
        return cached

    raw = httpx.get(f"https://gamma-api.polymarket.com/markets/{market_id}", timeout=20).json()
    token_ids = raw.get("clobTokenIds")
    if isinstance(token_ids, str):
        import json

        token_ids = json.loads(token_ids)
    if not token_ids or len(token_ids) < 2:
        raise RuntimeError(f"Polymarket {market_id} did not expose CLOB token ids")
    yes_token = str(token_ids[0])
    no_token = str(token_ids[1])
    _POLY_TOKEN_CACHE[(market_id, "YES")] = yes_token
    _POLY_TOKEN_CACHE[(market_id, "NO")] = no_token
    return yes_token if action == "YES" else no_token


def _polymarket_geoblock_status() -> dict[str, Any]:
    now = time.time()
    with _POLY_GEOBLOCK_LOCK:
        cached = _POLY_GEOBLOCK_CACHE.get("status")
        checked_at = float(_POLY_GEOBLOCK_CACHE.get("checked_at") or 0)
        if isinstance(cached, dict) and now - checked_at <= POLY_GEOBLOCK_CACHE_SECONDS:
            return dict(cached)

    try:
        resp = httpx.get(POLY_GEOBLOCK_URL, timeout=5)
        resp.raise_for_status()
        data = resp.json()
        status = {
            "blocked": bool(data.get("blocked")),
            "country": str(data.get("country") or ""),
            "region": str(data.get("region") or ""),
            "ip": str(data.get("ip") or ""),
        }
    except Exception as exc:
        status = {
            "blocked": True,
            "error": f"{exc.__class__.__name__}: {str(exc)[:160]}",
        }

    with _POLY_GEOBLOCK_LOCK:
        _POLY_GEOBLOCK_CACHE["checked_at"] = now
        _POLY_GEOBLOCK_CACHE["status"] = dict(status)
    return status


def _ensure_polymarket_open_allowed() -> None:
    status = _polymarket_geoblock_status()
    if not status.get("blocked"):
        return

    error = str(status.get("error") or "")
    if error:
        raise PolymarketTradingRestricted(
            "Could not verify Polymarket geographic eligibility before live open; "
            f"blocking new Polymarket orders. Geoblock check failed: {error}"
        )

    location = "/".join(part for part in (str(status.get("country") or ""), str(status.get("region") or "")) if part)
    if not location:
        location = "this server region"
    raise PolymarketTradingRestricted(
        "Polymarket live opens are blocked from "
        f"{location}. New paired opens are disabled before submitting either venue. "
        "See https://docs.polymarket.com/api-reference/geoblock"
    )


def polymarket_open_blocker() -> dict[str, Any] | None:
    try:
        _ensure_polymarket_open_allowed()
        return None
    except PolymarketTradingRestricted as exc:
        status = _polymarket_geoblock_status()
        return {
            "reason": "polymarket_geoblock",
            "message": str(exc),
            "country": str(status.get("country") or ""),
            "region": str(status.get("region") or ""),
            "error": str(status.get("error") or ""),
        }


def _execute_concurrent_open(
    req: OpenTradeRequest,
    contracts: Decimal,
    poly_spend: Decimal,
    poly_ask: Decimal,
    kalshi_spend: Decimal,
    kalshi_ask: Decimal,
    max_poly_spend: Decimal,
) -> tuple[dict, dict, dict[str, Any]]:
    concurrent_started = time.perf_counter()
    timings: dict[str, Any] = {}
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = {
            "poly": executor.submit(
                _timed_call,
                _place_poly_buy,
                req.poly_id,
                req.poly_action,
                contracts,
                poly_spend,
                poly_ask,
                max_poly_spend,
            ),
            "kalshi": executor.submit(
                _timed_call,
                _place_kalshi_buy,
                req.kalshi_id,
                req.kalshi_action,
                contracts,
                req.max_kalshi_price,
            ),
        }
        results: dict[str, dict] = {}
        errors: dict[str, Exception] = {}
        for venue, future in futures.items():
            try:
                result, elapsed_ms = future.result()
                results[venue] = result
                timings[f"{venue}OrderMs"] = elapsed_ms
            except Exception as exc:
                errors[venue] = exc
                exc_timing = getattr(exc, "timing", {}) if isinstance(getattr(exc, "timing", None), dict) else {}
                if "callMs" in exc_timing:
                    timings[f"{venue}OrderMs"] = exc_timing["callMs"]

    timings["concurrentOpenMs"] = _elapsed_ms(concurrent_started)

    if errors:
        unwind: dict[str, Any] = {}
        if "poly" in results and "kalshi" in errors:
            unwind["poly"] = _try_unwind_poly(req.poly_id, req.poly_action, contracts)
        if "kalshi" in results and "poly" in errors:
            unwind["kalshi"] = _try_unwind_kalshi(req.kalshi_id, req.kalshi_action, contracts)
        details = "; ".join(f"{venue}: {error}" for venue, error in errors.items())
        if "poly" in results and "kalshi" in errors and not unwind.get("poly", {}).get("ok"):
            error = OneSidedOpenError(
                f"Concurrent open failed ({details}). Unwind attempted: {unwind}",
                filled_leg=_open_leg(
                    "polymarket",
                    req.poly_id,
                    req.poly_action,
                    contracts,
                    poly_ask,
                    poly_spend,
                    results["poly"],
                ),
                missing_leg=_open_leg(
                    "kalshi",
                    req.kalshi_id,
                    req.kalshi_action,
                    contracts,
                    kalshi_ask,
                    kalshi_spend,
                    {"error": str(errors["kalshi"])},
                ),
                unwind=unwind,
            )
            _attach_timing(error, timings)
            raise error
        if "kalshi" in results and "poly" in errors and not unwind.get("kalshi", {}).get("ok"):
            error = OneSidedOpenError(
                f"Concurrent open failed ({details}). Unwind attempted: {unwind}",
                filled_leg=_open_leg(
                    "kalshi",
                    req.kalshi_id,
                    req.kalshi_action,
                    contracts,
                    kalshi_ask,
                    kalshi_spend,
                    results["kalshi"],
                ),
                missing_leg=_open_leg(
                    "polymarket",
                    req.poly_id,
                    req.poly_action,
                    contracts,
                    poly_ask,
                    poly_spend,
                    {"error": str(errors["poly"])},
                ),
                unwind=unwind,
            )
            _attach_timing(error, timings)
            raise error
        if all(bool(result.get("ok")) for result in unwind.values()) and len(unwind) == len(results):
            error = LiquidityMiss(f"Concurrent open missed and filled venue was fully unwound ({details}). Unwind: {unwind}")
            _attach_timing(error, timings)
            raise error
        error = RuntimeError(f"Concurrent open failed ({details}). Unwind attempted: {unwind}")
        _attach_timing(error, timings)
        raise error
    return results["poly"], results["kalshi"], timings


def _execute_concurrent_close(
    req: CloseTradeRequest,
    contracts: Decimal,
    poly_bid: Decimal,
    kalshi_bid: Decimal,
) -> tuple[dict, dict]:
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = {
            "poly": executor.submit(_place_poly_sell, req.poly_id, req.poly_action, contracts, poly_bid),
            "kalshi": executor.submit(
                _place_kalshi_sell_with_verified_fallback,
                req.kalshi_id,
                req.kalshi_action,
                contracts,
                kalshi_bid,
            ),
        }
        results: dict[str, dict] = {}
        errors: dict[str, Exception] = {}
        for venue, future in futures.items():
            try:
                results[venue] = future.result()
            except Exception as exc:
                errors[venue] = exc

    if errors:
        details = "; ".join(f"{venue}: {error}" for venue, error in errors.items())
        filled = sorted(results.keys())
        raise RuntimeError(f"Concurrent close failed ({details}). Filled venues: {filled}")
    return results["poly"], results["kalshi"]


def _verify_close_inventory(req: CloseTradeRequest, contracts: Decimal) -> None:
    poly_inventory = _poly_token_balance(req.poly_id, req.poly_action)
    if poly_inventory < contracts:
        raise RuntimeError(
            f"Close preflight blocked: Polymarket inventory {poly_inventory} "
            f"is below requested {contracts} {req.poly_action} contracts"
        )
    kalshi_inventory = _kalshi_position_contracts(req.kalshi_id)
    expected_sign = Decimal("1") if req.kalshi_action == "YES" else Decimal("-1")
    if kalshi_inventory * expected_sign < contracts:
        raise RuntimeError(
            f"Close preflight blocked: Kalshi inventory {kalshi_inventory} "
            f"does not cover {contracts} {req.kalshi_action} contracts"
        )


def _place_poly_buy(
    market_id: str,
    action: str,
    contracts: Decimal,
    spend: Decimal,
    max_price: Decimal,
    max_spend: Decimal,
) -> dict:
    _ensure_polymarket_open_allowed()
    token_id = _poly_token_id(market_id, action)
    _assert_no_pending_poly_order(token_id)
    order_price = _poly_exact_share_limit_price(max_price, contracts, max_spend)
    limit_cost = _money(contracts * order_price)
    if limit_cost > max_spend:
        raise RuntimeError(f"Polymarket exact-share buy cost {limit_cost} exceeds max spend {max_spend}")
    if spend < POLY_MIN_MARKET_BUY_DOLLARS:
        min_contracts = min_poly_market_buy_contracts(max_price)
        raise RuntimeError(_poly_minimum_message(contracts, max_price, min_contracts))
    client = _poly_secure_client()
    intent_id = uuid.uuid4().hex
    store.create_execution_order({
        "intentId": intent_id, "venue": "polymarket", "marketId": market_id,
        "tokenId": token_id, "side": "BUY", "orderType": "FOK",
        "requestedSize": str(contracts), "limitPrice": str(order_price), "state": "created",
    })
    with _POLY_CLIENT_LOCK:
        signed = client.create_limit_order(
            token_id=token_id,
            price=str(_price(order_price)),
            size=str(contracts),
            side="BUY",
        )
        signed = replace(signed, order_type="FOK")
        store.update_execution_order(intent_id, state="submitting")
        try:
            result = client.post_order(signed)
        except Exception as exc:
            store.update_execution_order(intent_id, state="rejected", details={"error": str(exc)})
            if _is_liquidity_rejection_text(str(exc)):
                raise LiquidityMiss(f"Polymarket exact-share FOK did not fill: {exc}") from exc
            raise
        response = _poly_sdk_order_response(result, filled_shares=contracts, price=order_price, action="buy")
        response = _resolve_poly_order(client, response, intent_id, market_id, contracts)
    # A conclusive matched order acknowledgement is the authoritative fill
    # boundary. Conditional-token inventory is eventually consistent and must
    # not add two balance round trips to every successful open.
    response["verified_filled_shares"] = str(contracts)
    response["verified_from"] = response.get("resolved_from") or "order_response"
    response["intent_id"] = intent_id
    _POLY_VERIFY_EXECUTOR.submit(
        _verify_poly_buy_inventory,
        client,
        token_id,
        contracts,
        intent_id,
    )
    return response


def _verify_poly_buy_inventory(
    client: Any,
    token_id: str,
    expected_shares: Decimal,
    intent_id: str,
) -> None:
    """Verify eventual token inventory without delaying a conclusive fill."""
    latest = Decimal("0")
    last_error = ""
    for attempt in range(20):
        try:
            with _POLY_CLIENT_LOCK:
                latest = _poly_token_balance_with_client(client, token_id)
            if latest >= expected_shares:
                store.update_execution_order(
                    intent_id,
                    state="matched",
                    details={
                        "inventoryVerified": True,
                        "inventoryVerificationPending": False,
                        "inventoryBalance": str(latest),
                        "inventoryVerificationAttempts": attempt + 1,
                    },
                )
                return
        except Exception as exc:
            last_error = str(exc)
        if attempt < 19:
            time.sleep(0.1)
    # A matched venue acknowledgement is terminal. Inventory indexing is
    # eventually consistent, so record lag as verification metadata without
    # converting a conclusive fill into an ambiguous order or global block.
    store.update_execution_order(
        intent_id,
        state="matched",
        details={
            "inventoryVerified": False,
            "inventoryVerificationPending": True,
            "inventoryBalance": str(latest),
            "inventoryVerificationAttempts": 20,
            "inventoryVerificationError": last_error,
        },
    )


def _poly_token_balance(market_id: str, action: str) -> Decimal:
    token_id = _poly_token_id(market_id, action)
    client = _poly_secure_client()
    with _POLY_CLIENT_LOCK:
        return _poly_token_balance_with_client(client, token_id)


def _poly_token_balance_with_client(client: Any, token_id: str) -> Decimal:
    balance = client.get_balance_allowance(asset_type="CONDITIONAL", token_id=token_id).balance
    return Decimal(str(balance)) / Decimal("1000000")


def _wait_for_poly_balance(client: Any, token_id: str, minimum: Decimal) -> Decimal:
    latest = Decimal("0")
    for attempt in range(5):
        latest = _poly_token_balance_with_client(client, token_id)
        if latest >= minimum:
            return latest
        if attempt < 4:
            time.sleep(0.2)
    return latest


def _try_unwind_poly(market_id: str, action: str, contracts: Decimal) -> dict:
    try:
        market = asyncio.run(poly_data.fetch_markets_by_ids([market_id]))[0]
        min_price = _side_bid(market, action)
        if min_price <= 0:
            return {"ok": False, "error": "no bid available"}
        return _place_poly_sell(market_id, action, contracts, min_price)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _try_unwind_kalshi(ticker: str, action: str, contracts: Decimal) -> dict:
    try:
        market = asyncio.run(kalshi_data.fetch_markets_by_tickers([ticker]))[0]
        min_price = _side_bid(market, action)
        if min_price <= 0:
            return {"ok": False, "error": "no bid available"}
        return {"ok": True, **_place_kalshi_sell_with_verified_fallback(ticker, action, contracts, min_price)}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _place_kalshi_sell_with_verified_fallback(
    ticker: str,
    action: str,
    contracts: Decimal,
    min_price: Decimal,
) -> dict:
    try:
        return _place_kalshi_sell(ticker, action, contracts, min_price)
    except Exception as exc:
        if "invalid_order" not in str(exc).lower():
            raise
        exposure = _kalshi_position_contracts(ticker)
        expected_sign = Decimal("1") if action == "YES" else Decimal("-1")
        if exposure * expected_sign < contracts:
            raise RuntimeError(
                f"reduce-only rejected and verified exposure {exposure} "
                f"does not cover {contracts} {action}"
            ) from exc
        result = _place_kalshi_offset(ticker, action, contracts, min_price)
        return {
            **result,
            "fallback": "verified_exact_opposite_fok",
            "verifiedExposureBefore": str(exposure),
            "reduceOnlyError": str(exc),
        }


def _kalshi_position_contracts(ticker: str) -> Decimal:
    path = "/trade-api/v2/portfolio/positions"
    headers = kalshi_data._build_auth_headers("GET", path)
    if not headers:
        raise RuntimeError("Kalshi credentials are not configured")
    resp = _kalshi_client().get(
        f"{kalshi_data.BASE_URL}/portfolio/positions",
        headers=headers,
        params={"ticker": ticker},
    )
    if resp.status_code >= 400:
        raise RuntimeError(f"Kalshi position verification failed with HTTP {resp.status_code}")
    positions = resp.json().get("market_positions") or []
    for position in positions:
        if position.get("ticker") == ticker:
            return Decimal(str(position.get("position_fp") or "0"))
    return Decimal("0")


def _place_poly_sell(market_id: str, action: str, contracts: Decimal, min_price: Decimal) -> dict:
    token_id = _poly_token_id(market_id, action)
    _assert_no_pending_poly_order(token_id)
    client = _poly_secure_client()
    intent_id = uuid.uuid4().hex
    store.create_execution_order({
        "intentId": intent_id, "venue": "polymarket", "marketId": market_id,
        "tokenId": token_id, "side": "SELL", "orderType": "FOK",
        "requestedSize": str(contracts), "limitPrice": str(min_price), "state": "created",
    })
    with _POLY_CLIENT_LOCK:
        balance_before = _poly_token_balance_with_client(client, token_id)
        signed = client.create_market_order(
            token_id=token_id,
            side="SELL",
            shares=str(contracts),
            min_price=str(_price(min_price)),
            order_type="FOK",
        )
        store.update_execution_order(intent_id, state="submitting", details={"balanceBefore": str(balance_before)})
        try:
            result = client.post_order(signed)
        except Exception as exc:
            store.update_execution_order(intent_id, state="rejected", details={"error": str(exc)})
            raise
        response = _poly_sdk_order_response(result, filled_shares=contracts, price=min_price, action="sell")
        response = _resolve_poly_order(client, response, intent_id, market_id, contracts)
        balance_after = _wait_for_poly_balance_at_most(client, token_id, balance_before - contracts)
    if balance_after > balance_before - contracts:
        store.update_execution_order(intent_id, state="pending_inventory", details={"balanceAfter": str(balance_after)})
        raise PendingPolymarketOrderError(
            f"Polymarket sell matched but inventory reduction is not visible yet (before {balance_before}, after {balance_after})",
            intent_id=intent_id, order_id=response["order_id"], market_id=market_id,
        )
    response.update({"intent_id": intent_id, "verified_balance_before": str(balance_before), "verified_balance_after": str(balance_after)})
    return response


def _resolve_poly_order(
    client: Any,
    response: dict[str, Any],
    intent_id: str,
    market_id: str,
    expected_shares: Decimal,
) -> dict[str, Any]:
    order_id = str(response.get("order_id") or "")
    status = str(response.get("status") or "").lower()
    store.update_execution_order(intent_id, state=status or "accepted", order_id=order_id, details={"response": response})
    if status == "matched":
        store.update_execution_order(intent_id, state="matched", matched_size=str(expected_shares))
        return response
    if status != "delayed":
        raise RuntimeError(f"Polymarket returned non-terminal order status {status or 'unknown'} for {order_id}")

    deadline = time.monotonic() + float(os.getenv("POLYMARKET_DELAYED_ORDER_TIMEOUT_SECONDS", "30") or 30)
    last_error = ""
    while time.monotonic() < deadline:
        try:
            order = client.get_order(order_id=order_id)
            matched = Decimal(str(getattr(order, "size_matched", "0") or "0"))
            order_status = str(getattr(order, "status", "")).upper()
            store.update_execution_order(
                intent_id, state="resolving", matched_size=str(matched),
                details={"orderStatus": order_status},
            )
            if matched >= expected_shares:
                store.update_execution_order(intent_id, state="matched", matched_size=str(matched))
                response.update({"status": "matched", "filled_shares": str(matched), "resolved_from": "order_status"})
                return response
            if order_status in {"CANCELLED", "CANCELED", "FAILED", "EXPIRED"}:
                store.update_execution_order(intent_id, state="cancelled", matched_size=str(matched))
                if matched <= 0:
                    raise LiquidityMiss(f"Polymarket FOK {order_id} cancelled without a fill")
                break
        except LiquidityMiss:
            raise
        except Exception as exc:
            last_error = str(exc)
        time.sleep(0.1)

    store.update_execution_order(intent_id, state="pending", details={"lastResolveError": last_error})
    raise PendingPolymarketOrderError(
        f"Polymarket order {order_id} remains delayed; retry and unwind are locked until reconciled",
        intent_id=intent_id, order_id=order_id, market_id=market_id,
    )


def _wait_for_poly_balance_at_most(client: Any, token_id: str, maximum: Decimal) -> Decimal:
    latest = _poly_token_balance_with_client(client, token_id)
    for attempt in range(20):
        if latest <= maximum:
            return latest
        if attempt < 19:
            time.sleep(0.1)
            latest = _poly_token_balance_with_client(client, token_id)
    return latest


def _assert_no_pending_poly_order(token_id: str) -> None:
    pending = [
        order for order in store.list_pending_execution_orders("polymarket")
        if str(order.get("tokenId") or "") == str(token_id)
    ]
    if pending:
        order = pending[0]
        raise PendingPolymarketOrderError(
            f"Polymarket token has unresolved order {order.get('orderId') or order.get('intentId')}; duplicate submission blocked",
            intent_id=str(order.get("intentId") or ""),
            order_id=str(order.get("orderId") or ""),
            market_id=str(order.get("marketId") or ""),
        )


def _poly_order_response(
    result,
    filled_shares: Decimal | None = None,
    filled_cost: Decimal | None = None,
) -> dict:
    if not result.ok:
        return {"ok": False, "code": result.code, "message": result.message}
    return {
        "ok": True,
        "order_id": result.order_id,
        "status": result.status,
        "making_amount": str(result.making_amount),
        "taking_amount": str(result.taking_amount),
        "filled_shares": str(filled_shares) if filled_shares is not None else "",
        "filled_cost": str(filled_cost) if filled_cost is not None else "",
        "trade_ids": list(result.trade_ids),
    }


def _poly_sdk_order_response(
    result: Any,
    *,
    filled_shares: Decimal,
    price: Decimal,
    action: str,
) -> dict:
    if not bool(getattr(result, "ok", False)):
        code = str(getattr(result, "code", "rejected"))
        message = str(getattr(result, "message", result))
        error_message = f"Polymarket {action} rejected: {code} {message}"
        if _is_liquidity_rejection_text(error_message):
            raise LiquidityMiss(error_message)
        raise RuntimeError(error_message)
    raw = result.model_dump(mode="json") if hasattr(result, "model_dump") else repr(result)
    return {
        "ok": True,
        "order_id": str(getattr(result, "order_id", "")),
        "status": str(getattr(result, "status", "matched")),
        "making_amount": str(getattr(result, "making_amount", "")),
        "taking_amount": str(getattr(result, "taking_amount", "")),
        "filled_shares": str(filled_shares),
        "filled_cost": str(_money(filled_shares * price)),
        "trade_ids": list(getattr(result, "trade_ids", ()) or ()),
        "transactions_hashes": list(getattr(result, "transactions_hashes", ()) or ()),
        "raw": raw,
    }


def _place_kalshi_buy(ticker: str, action: str, contracts: Decimal, limit_price: Decimal) -> dict:
    if action == "YES":
        side = "bid"
        price = limit_price
    else:
        side = "ask"
        price = Decimal("1") - limit_price

    payload = {
        "ticker": ticker,
        "client_order_id": str(uuid.uuid4()),
        "side": side,
        "count": str(contracts),
        "price": str(_price(price)),
        "time_in_force": "fill_or_kill",
        "self_trade_prevention_type": "taker_at_cross",
        "post_only": False,
        "reduce_only": False,
    }
    result = _kalshi_order(payload)
    verified = _verify_kalshi_fill(result, contracts)
    fill_count = _kalshi_fill_count(verified) or Decimal("0")
    if fill_count < contracts:
        raise LiquidityMiss(f"Kalshi FOK did not fully fill: {verified}")
    return verified


def _place_kalshi_sell(ticker: str, action: str, contracts: Decimal, min_price: Decimal) -> dict:
    return _place_kalshi_offset(ticker, action, contracts, min_price, reduce_only=True)


def _place_kalshi_offset(
    ticker: str,
    action: str,
    contracts: Decimal,
    min_price: Decimal,
    *,
    reduce_only: bool = False,
) -> dict:
    if action == "YES":
        side = "ask"
        price = min_price
    else:
        side = "bid"
        price = Decimal("1") - min_price

    payload = {
        "ticker": ticker,
        "client_order_id": str(uuid.uuid4()),
        "side": side,
        "count": str(contracts),
        "price": str(_price(price)),
        "time_in_force": "fill_or_kill",
        "self_trade_prevention_type": "taker_at_cross",
        "post_only": False,
        "reduce_only": reduce_only,
    }
    result = _kalshi_order(payload)
    verified = _verify_kalshi_fill(result, contracts)
    fill_count = _kalshi_fill_count(verified) or Decimal("0")
    if fill_count < contracts:
        raise LiquidityMiss(f"Kalshi FOK sell did not fully fill: {verified}")
    return verified


def _kalshi_client() -> httpx.Client:
    global _KALSHI_CLIENT
    with _KALSHI_CLIENT_LOCK:
        if _KALSHI_CLIENT is None or _KALSHI_CLIENT.is_closed:
            _KALSHI_CLIENT = httpx.Client(timeout=20)
        return _KALSHI_CLIENT


def _kalshi_order(payload: dict) -> dict:
    path = "/trade-api/v2/portfolio/events/orders"
    headers = kalshi_data._build_auth_headers("POST", path)
    if not headers:
        raise RuntimeError("Kalshi credentials are not configured")
    resp = _kalshi_client().post(f"{kalshi_data.BASE_URL}/portfolio/events/orders", headers=headers, json=payload)
    if resp.status_code >= 400:
        raise _kalshi_exception_from_response(resp.status_code, resp.text)
    return resp.json()


def _is_liquidity_rejection_text(message: str) -> bool:
    text = str(message or "").lower()
    return any(
        marker in text
        for marker in (
            "resting volume",
            "insufficient liquidity",
            "insufficient depth",
            "fill_or_kill",
            "fill or kill",
            "fok",
            "could not fill",
            "liquidity vanished",
        )
    )


def _kalshi_exception_from_response(status_code: int, response_text: str) -> Exception:
    message = _format_kalshi_error(status_code, response_text)
    if _is_liquidity_rejection_text(message):
        return LiquidityMiss(message)
    return RuntimeError(message)


def _format_kalshi_error(status_code: int, response_text: str) -> str:
    try:
        data = json.loads(response_text)
        error = data.get("error") if isinstance(data, dict) else None
        if isinstance(error, dict):
            code = str(error.get("code") or "")
            message = str(error.get("message") or "").strip()
            if code == "fill_or_kill_insufficient_resting_volume":
                return (
                    "Kalshi FOK could not fill the whole order at the current resting volume. "
                    "The book likely moved or thinned before execution; refresh depth or retry with a smaller size."
                )
            if code and message:
                return f"Kalshi HTTP {status_code}: {code} - {message}"
            return f"Kalshi HTTP {status_code}: {code or message or response_text[:300]}"
    except Exception:
        pass
    return f"Kalshi HTTP {status_code}: {response_text[:300]}"


def _kalshi_lookup_order(order_id: str) -> dict:
    path = "/trade-api/v2/portfolio/orders"
    headers = kalshi_data._build_auth_headers("GET", path)
    resp = _kalshi_client().get(f"{kalshi_data.BASE_URL}/portfolio/orders", headers=headers)
    if resp.status_code >= 400:
        return {"order_id": order_id, "lookup_error": f"HTTP {resp.status_code}"}
    orders = resp.json().get("orders") or []
    for order in orders:
        if order.get("order_id") == order_id or order.get("id") == order_id:
            return order
    return {"order_id": order_id, "lookup_error": "not found"}


def _verify_kalshi_fill(result: dict, contracts: Decimal) -> dict:
    order = _kalshi_order_payload(result)
    fill_count = _kalshi_fill_count(order)
    if fill_count is not None and fill_count >= contracts:
        order["verified_from"] = "order_response"
        return order

    order_id = _kalshi_order_id(order) or _kalshi_order_id(result)
    if not order_id:
        return order
    verified = _kalshi_lookup_order(order_id)
    verified["verified_from"] = "order_lookup"
    return verified


def _kalshi_order_payload(result: dict) -> dict:
    for key in ("order", "event_order"):
        value = result.get(key)
        if isinstance(value, dict):
            return dict(value)
    return dict(result)


def _kalshi_order_id(order: dict) -> str:
    return str(order.get("order_id") or order.get("id") or "")


def _kalshi_fill_count(order: dict) -> Decimal | None:
    for key in ("fill_count", "filled_count", "fill_count_fp", "filled_count_fp"):
        value = order.get(key)
        if value not in (None, ""):
            try:
                return Decimal(str(value))
            except Exception:
                return None
    return None
