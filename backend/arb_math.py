from datetime import datetime, timezone
from typing import Any, Literal


Action = Literal["YES", "NO"]
Direction = Literal["A", "B"]
YesMapping = Literal["kalshi_yes", "kalshi_no"]


def side_ask(market: dict[str, Any], action: Action) -> float:
    return float(market.get("yes_ask" if action == "YES" else "no_ask") or 0)


def side_bid(market: dict[str, Any], action: Action) -> float:
    return float(market.get("yes_bid" if action == "YES" else "no_bid") or 0)


def kalshi_fee(price: float, fee_rate: float) -> float:
    return fee_rate * price * (1 - price)


def _as_float(value: Any) -> float | None:
    try:
        if value in (None, "") or isinstance(value, bool):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _coerce_rate(value: Any, *, bps: bool = False, percent: bool = False) -> float | None:
    parsed = _as_float(value)
    if parsed is None:
        return None
    if bps:
        parsed /= 10_000
    elif percent or parsed > 1:
        parsed /= 100
    return max(0.0, parsed)


def _raw_get(data: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in data:
            return data.get(key)
    return None


def _market_fees_disabled(poly: dict[str, Any] | None) -> bool:
    if not isinstance(poly, dict):
        return False
    raw = _raw_get(poly, "fees_enabled", "feesEnabled")
    if isinstance(raw, bool):
        return raw is False
    if isinstance(raw, str):
        return raw.strip().lower() in {"false", "0", "no", "off"}
    return False


def poly_platform_fee_schedule(poly: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return Polymarket's per-market platform fee schedule, if supplied."""
    if not isinstance(poly, dict):
        return None
    if _market_fees_disabled(poly):
        return {"rate": 0.0, "exponent": 0.0, "source": "market_fees_disabled"}

    candidates = [
        (_raw_get(poly, "poly_fee_info", "polyFeeInfo", "platform_fee_info", "platformFeeInfo"), "clob_fd"),
        (_raw_get(poly, "fee_schedule", "feeSchedule"), "fee_schedule"),
    ]
    for raw, source in candidates:
        if not isinstance(raw, dict):
            continue
        rate = _coerce_rate(_raw_get(raw, "rate", "r", "taker_base_fee", "takerBaseFee"))
        if rate is None:
            continue
        exponent = _as_float(_raw_get(raw, "exponent", "e")) or 0.0
        return {"rate": rate, "exponent": exponent, "source": str(raw.get("source") or source)}

    bps_rate = _coerce_rate(
        _raw_get(poly, "fee_rate_bps", "feeRateBps", "taker_fee_bps", "takerFeeBps"),
        bps=True,
    )
    if bps_rate is not None:
        return {"rate": bps_rate, "exponent": 0.0, "source": "market_fee_bps"}

    direct_rate = _coerce_rate(
        _raw_get(poly, "taker_base_fee", "takerBaseFee", "taker_fee_rate", "takerFeeRate", "fee_rate", "feeRate")
    )
    if direct_rate is not None:
        exponent = _as_float(_raw_get(poly, "fee_exponent", "feeExponent")) or 0.0
        return {"rate": direct_rate, "exponent": exponent, "source": "market_fee_rate"}

    return None


def poly_fee_per_contract(price: float, fallback_fee_rate: float, poly: dict[str, Any] | None = None) -> float:
    """Polymarket fee in dollars per contract at a given price."""
    price = max(0.0, float(price or 0))
    if price <= 0:
        return 0.0
    schedule = poly_platform_fee_schedule(poly)
    if schedule is not None:
        rate = max(0.0, float(schedule.get("rate") or 0))
        exponent = max(0.0, float(schedule.get("exponent") or 0))
        return rate * ((price * (1 - price)) ** exponent)
    return price * max(0.0, float(fallback_fee_rate or 0))


def poly_fee_rate(price: float, fallback_fee_rate: float, poly: dict[str, Any] | None = None) -> float:
    price = max(0.0, float(price or 0))
    if price <= 0:
        return 0.0
    return poly_fee_per_contract(price, fallback_fee_rate, poly) / price


def poly_fee_source(poly: dict[str, Any] | None = None) -> str:
    schedule = poly_platform_fee_schedule(poly)
    return str(schedule.get("source") or "market") if schedule is not None else "fallback"


def normalize_yes_mapping(yes_mapping: str | None) -> YesMapping:
    return "kalshi_no" if yes_mapping == "kalshi_no" else "kalshi_yes"


def direction_actions(direction: Direction, yes_mapping: str | None = "kalshi_yes") -> tuple[Action, Action]:
    mapping = normalize_yes_mapping(yes_mapping)
    if mapping == "kalshi_no":
        if direction == "A":
            return "YES", "YES"
        return "NO", "NO"
    if direction == "A":
        return "YES", "NO"
    return "NO", "YES"


def compute_edges(
    poly: dict[str, Any],
    kalshi: dict[str, Any],
    poly_fee: float,
    kalshi_fee_rate: float,
    yes_mapping: str | None = "kalshi_yes",
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for direction in ("A", "B"):
        poly_action, kalshi_action = direction_actions(direction, yes_mapping)  # type: ignore[arg-type]
        poly_ask = side_ask(poly, poly_action)
        kalshi_ask = side_ask(kalshi, kalshi_action)
        if poly_ask <= 0 or kalshi_ask <= 0:
            continue
        gross_edge = 1 - poly_ask - kalshi_ask
        poly_fee_amount = poly_fee_per_contract(poly_ask, poly_fee, poly)
        net_edge = 1 - poly_ask - poly_fee_amount - (
            kalshi_ask + kalshi_fee(kalshi_ask, kalshi_fee_rate)
        )
        candidates.append(
            {
                "direction": direction,
                "polyAction": poly_action,
                "kalshiAction": kalshi_action,
                "polyAsk": poly_ask,
                "kalshiAsk": kalshi_ask,
                "grossEdge": gross_edge,
                "netEdge": net_edge,
                "polyFeePerContract": poly_fee_amount,
                "polyFeeRate": poly_fee_rate(poly_ask, poly_fee, poly),
                "polyFeeSource": poly_fee_source(poly),
                "yesMapping": normalize_yes_mapping(yes_mapping),
            }
        )
    candidates.sort(key=lambda item: item["netEdge"], reverse=True)
    return candidates


def calc_trade(
    poly: dict[str, Any],
    kalshi: dict[str, Any],
    bet_size: float,
    poly_fee: float,
    kalshi_fee_rate: float,
    yes_mapping: str | None = "kalshi_yes",
) -> dict[str, Any] | None:
    candidates = compute_edges(poly, kalshi, poly_fee, kalshi_fee_rate, yes_mapping)
    if not candidates:
        return None
    best = candidates[0]
    poly_ask = best["polyAsk"]
    kalshi_ask = best["kalshiAsk"]
    poly_fee_amount = float(best.get("polyFeePerContract") or poly_fee_per_contract(poly_ask, poly_fee, poly))
    poly_eff_cost = poly_ask + poly_fee_amount
    kalshi_eff_cost = kalshi_ask + kalshi_fee(kalshi_ask, kalshi_fee_rate)
    total_eff_cost = poly_eff_cost + kalshi_eff_cost
    if total_eff_cost <= 0:
        return None

    units = bet_size / total_eff_cost
    poly_fees_paid = units * poly_fee_amount
    kalshi_fees_paid = units * kalshi_fee(kalshi_ask, kalshi_fee_rate)
    total_fees = poly_fees_paid + kalshi_fees_paid
    poly_spend = units * poly_eff_cost
    kalshi_spend = units * kalshi_eff_cost
    gross_profit = units * (1 - (poly_ask + kalshi_ask))
    net_profit = units * (1 - total_eff_cost)

    return {
        **best,
        "contracts": units,
        "polySpend": poly_spend,
        "kalshiSpend": kalshi_spend,
        "totalCost": bet_size,
        "polyFeesPaid": poly_fees_paid,
        "kalshiFeesPaid": kalshi_fees_paid,
        "totalFees": total_fees,
        "grossProfit": gross_profit,
        "grossProfitPct": (gross_profit / bet_size) * 100 if bet_size > 0 else 0,
        "netProfit": net_profit,
        "netProfitPct": (net_profit / bet_size) * 100 if bet_size > 0 else 0,
    }


def calc_trade_for_contracts(
    direction: Direction,
    poly_ask: float,
    kalshi_ask: float,
    contracts: float,
    poly_fee: float,
    kalshi_fee_rate: float,
    yes_mapping: str | None = "kalshi_yes",
    poly_market: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if contracts <= 0 or poly_ask <= 0 or kalshi_ask <= 0:
        return None
    poly_action, kalshi_action = direction_actions(direction, yes_mapping)
    poly_fee_amount = poly_fee_per_contract(poly_ask, poly_fee, poly_market)
    poly_fees_paid = contracts * poly_fee_amount
    kalshi_fees_paid = contracts * kalshi_fee(kalshi_ask, kalshi_fee_rate)
    total_fees = poly_fees_paid + kalshi_fees_paid
    poly_spend = contracts * poly_ask + poly_fees_paid
    kalshi_spend = contracts * kalshi_ask + kalshi_fees_paid
    total_cost = poly_spend + kalshi_spend
    gross_profit = contracts * (1 - poly_ask - kalshi_ask)
    net_profit = contracts - total_cost
    return {
        "direction": direction,
        "polyAction": poly_action,
        "kalshiAction": kalshi_action,
        "polyAsk": poly_ask,
        "kalshiAsk": kalshi_ask,
        "grossEdge": 1 - poly_ask - kalshi_ask,
        "netEdge": (net_profit / contracts) if contracts > 0 else 0,
        "polyFeePerContract": poly_fee_amount,
        "polyFeeRate": poly_fee_rate(poly_ask, poly_fee, poly_market),
        "polyFeeSource": poly_fee_source(poly_market),
        "yesMapping": normalize_yes_mapping(yes_mapping),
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


def position_from_trade(
    pair: dict[str, Any],
    poly: dict[str, Any],
    kalshi: dict[str, Any],
    trade: dict[str, Any],
    *,
    source: str,
    execution_mode: str,
) -> dict[str, Any]:
    return {
        "polyId": pair["polyId"],
        "polyTitle": pair["polyTitle"],
        "polyEndDate": poly.get("end_date") or "",
        "kalshiId": pair["kalshiId"],
        "kalshiTitle": pair["kalshiTitle"],
        "kalshiEndDate": kalshi.get("end_date") or "",
        "direction": trade["direction"],
        "yesMapping": trade.get("yesMapping") or pair.get("yesMapping") or pair.get("yes_mapping") or "kalshi_yes",
        "polyAction": trade["polyAction"],
        "kalshiAction": trade["kalshiAction"],
        "polyEntryAsk": trade["polyAsk"],
        "kalshiEntryAsk": trade["kalshiAsk"],
        "contracts": trade["contracts"],
        "polyCapital": trade["polySpend"],
        "kalshiCapital": trade["kalshiSpend"],
        "totalCapital": trade["totalCost"],
        "polyFeesPaid": trade["polyFeesPaid"],
        "kalshiFeesPaid": trade["kalshiFeesPaid"],
        "totalFeesPaid": trade["totalFees"],
        "polyFeePerContract": trade.get("polyFeePerContract"),
        "polyFeeRate": trade.get("polyFeeRate"),
        "polyFeeSource": trade.get("polyFeeSource"),
        "lockedProfit": trade["netProfit"],
        "lockedProfitPct": trade["netProfitPct"],
        "source": source,
        "executionMode": execution_mode,
    }


def calc_unrealized_pnl(
    position: dict[str, Any],
    poly: dict[str, Any],
    kalshi: dict[str, Any],
    poly_fee: float,
    kalshi_fee_rate: float,
) -> dict[str, float]:
    contracts = float(position.get("contracts") or 0)
    poly_bid = side_bid(poly, position.get("polyAction", "YES"))
    kalshi_bid = side_bid(kalshi, position.get("kalshiAction", "YES"))
    if contracts <= 0 or poly_bid <= 0 or kalshi_bid <= 0:
        return {"pnl": 0.0, "pct": 0.0, "polyBid": poly_bid, "kalshiBid": kalshi_bid}

    poly_proceeds = contracts * (poly_bid - poly_fee_per_contract(poly_bid, poly_fee, poly))
    kalshi_proceeds = contracts * (kalshi_bid - kalshi_fee(kalshi_bid, kalshi_fee_rate))
    total_capital = float(position.get("totalCapital") or 0)
    pnl = poly_proceeds + kalshi_proceeds - total_capital
    pct = (pnl / total_capital) * 100 if total_capital > 0 else 0
    return {"pnl": pnl, "pct": pct, "polyBid": poly_bid, "kalshiBid": kalshi_bid}


def hours_to_earliest_close(poly: dict[str, Any], kalshi: dict[str, Any]) -> float | None:
    dates = [poly.get("end_date"), kalshi.get("end_date")]
    parsed = []
    for raw in dates:
        if not raw:
            continue
        try:
            parsed.append(datetime.fromisoformat(str(raw).replace("Z", "+00:00")))
        except ValueError:
            continue
    if not parsed:
        return None
    earliest = min(parsed)
    if earliest.tzinfo is None:
        earliest = earliest.replace(tzinfo=timezone.utc)
    return (earliest - datetime.now(timezone.utc)).total_seconds() / 3600
