import asyncio
from datetime import datetime, timezone
from typing import Any

import kalshi as kalshi_data
import polymarket_data as poly_data
from store import store, utc_now


TERMINAL_STATUSES = {"settled", "determined", "resolved", "finalized"}
SETTLED_SETTLEMENT_STATUSES = {"confirmed", "settled", "settled_lost"}
TERMINAL_BID = 0.985


def _float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _env_interval(default: int = 300) -> int:
    settings = store.get_bot_settings()
    try:
        return max(30, int(settings.get("settlement_reconciliation_interval_seconds") or default))
    except (TypeError, ValueError):
        return default


def _enabled() -> bool:
    return bool(store.get_bot_settings().get("settlement_reconciliation_enabled", True))


def _action_from_outcome(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text in {"yes", "y", "true", "1", "over"}:
        return "YES"
    if text in {"no", "n", "false", "0", "under"}:
        return "NO"
    return ""


def _market_is_terminal(market: dict[str, Any] | None, fallback_end: str = "") -> bool:
    market = market or {}
    status = str(market.get("status") or "").strip().lower()
    if status in TERMINAL_STATUSES:
        return True
    if market.get("resolved") is True:
        return True
    if str(market.get("result") or "").strip():
        return True
    if _market_close_elapsed(market, fallback_end) and _terminal_price_action(market):
        return True
    return False


def _poly_winning_action(market: dict[str, Any] | None, fallback_end: str = "") -> str:
    market = market or {}
    result = str(market.get("result") or "").strip()
    action = _action_from_outcome(result)
    if action:
        return action
    outcomes = market.get("outcomes") or []
    if isinstance(outcomes, list) and len(outcomes) >= 2:
        lowered = [str(item).strip().lower() for item in outcomes[:2]]
        if result.lower() == lowered[0]:
            return "YES"
        if result.lower() == lowered[1]:
            return "NO"
    if _market_close_elapsed(market, fallback_end):
        return _terminal_price_action(market)
    return ""


def _terminal_price_action(market: dict[str, Any] | None) -> str:
    market = market or {}
    yes_bid = _float(market.get("yes_bid"))
    no_bid = _float(market.get("no_bid"))
    if yes_bid >= TERMINAL_BID and no_bid < TERMINAL_BID:
        return "YES"
    if no_bid >= TERMINAL_BID and yes_bid < TERMINAL_BID:
        return "NO"
    return ""


def _market_close_elapsed(market: dict[str, Any] | None, fallback_end: str = "") -> bool:
    market = market or {}
    raw = str(
        market.get("end_date")
        or market.get("expiration_time")
        or market.get("latest_expiration_time")
        or fallback_end
        or ""
    ).strip()
    if not raw:
        return False
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed <= datetime.now(timezone.utc)


def _kalshi_settlement_value(market: dict[str, Any] | None) -> float | None:
    market = market or {}
    raw_value = market.get("settlement_value")
    if raw_value not in (None, ""):
        value = _float(raw_value, -1)
        if 0 <= value <= 1:
            return value
    action = _action_from_outcome(market.get("result"))
    if action == "YES":
        return 1.0
    if action == "NO":
        return 0.0
    return None


def _settlement_status(settlement: dict[str, Any] | None) -> str:
    return str((settlement or {}).get("status") or "")


def _verified_redeem_amount(entry: dict[str, Any]) -> float | None:
    data = entry.get("data") if isinstance(entry.get("data"), dict) else {}
    if data.get("actualPayoutVerified") is not True:
        return None
    return max(0.0, _float(entry.get("amount")))


class SettlementReconciler:
    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self._scan_lock = asyncio.Lock()

    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        if not _enabled():
            store.set_state("settlement_reconciler_runtime", {"enabled": False})
            return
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
        runtime = store.get_state("settlement_reconciler_runtime", {}) or {}
        return {
            "enabled": _enabled(),
            "running": bool(self._task and not self._task.done()),
            "scanning": self._scan_lock.locked(),
            "intervalSeconds": _env_interval(),
            "lastScanAt": runtime.get("lastScanAt"),
            "nextScanAt": runtime.get("nextScanAt"),
            "lastSummary": runtime.get("lastSummary") or {},
        }

    async def scan_once(self, trigger: str = "manual") -> dict[str, Any]:
        async with self._scan_lock:
            summary = await self._scan(trigger)
            self._record_runtime(summary)
            return summary

    async def _loop(self) -> None:
        while True:
            try:
                await self.scan_once("scheduled")
                await asyncio.sleep(_env_interval())
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                store.log("error", "settlement_reconciler_failed", f"Settlement reconciliation failed: {exc}", {})
                await asyncio.sleep(min(_env_interval(), 60))

    async def _scan(self, trigger: str) -> dict[str, Any]:
        started_at = utc_now()
        summary: dict[str, Any] = {
            "trigger": trigger,
            "startedAt": started_at,
            "positionsScanned": 0,
            "positionsUpdated": 0,
            "positionsClosed": 0,
            "polySettled": 0,
            "kalshiSettled": 0,
            "terminalOneSided": 0,
            "errors": [],
        }
        if not _enabled():
            summary["disabled"] = True
            summary["finishedAt"] = utc_now()
            return summary

        positions = [
            position
            for position in store.list_positions("open")
            if position.get("executionMode") == "live"
        ]
        summary["positionsScanned"] = len(positions)
        if not positions:
            summary["finishedAt"] = utc_now()
            return summary

        poly_ids = sorted({str(p.get("polyId")) for p in positions if p.get("polyId")})
        kalshi_ids = sorted({str(p.get("kalshiId")) for p in positions if p.get("kalshiId")})
        poly_markets, kalshi_markets = await asyncio.gather(
            poly_data.fetch_markets_by_ids(poly_ids),
            kalshi_data.fetch_markets_by_tickers(kalshi_ids),
        )
        poly_by_id = {str(m.get("id")): m for m in poly_markets}
        kalshi_by_id = {str(m.get("id")): m for m in kalshi_markets}
        verified_redeems = [
            entry
            for entry in store.list_ledger_entries(
                event_type="polymarket_redeem",
                limit=2000,
            )
            if str(entry.get("status") or "") in {"confirmed", "confirmed_zero"}
            and _verified_redeem_amount(entry) is not None
        ]
        verified_redeems.sort(
            key=lambda item: (
                _verified_redeem_amount(item) == 0,
                str(item.get("createdAt") or ""),
            )
        )
        redeems_by_condition: dict[str, list[dict[str, Any]]] = {}
        redeems_by_title: dict[str, list[dict[str, Any]]] = {}
        for entry in verified_redeems:
            condition_id = str(entry.get("conditionId") or "").lower()
            if condition_id:
                redeems_by_condition.setdefault(condition_id, []).append(entry)
            title_key = self._title_key((entry.get("data") or {}).get("title"))
            if title_key:
                redeems_by_title.setdefault(title_key, []).append(entry)
        redeem_allocations: dict[str, float] = {}

        legacy_unverified = store.list_ledger_entries(
            event_type="polymarket_redeem",
            status="confirmed",
            limit=2000,
        )
        skipped_unverified = sum(1 for entry in legacy_unverified if _verified_redeem_amount(entry) is None)
        if skipped_unverified:
            summary["unverifiedPolyRedeemsSkipped"] = skipped_unverified

        for position in positions:
            try:
                updated, closed, counters = self._reconcile_position(
                    position,
                    poly_by_id.get(str(position.get("polyId"))),
                    kalshi_by_id.get(str(position.get("kalshiId"))),
                    redeems_by_condition,
                    redeems_by_title,
                    redeem_allocations,
                )
                if updated:
                    summary["positionsUpdated"] += 1
                if closed:
                    summary["positionsClosed"] += 1
                for key, value in counters.items():
                    summary[key] += value
            except Exception as exc:
                summary["errors"].append({"positionId": position.get("id"), "message": str(exc)})

        summary["finishedAt"] = utc_now()
        return summary

    def _reconcile_position(
        self,
        position: dict[str, Any],
        poly_market: dict[str, Any] | None,
        kalshi_market: dict[str, Any] | None,
        redeems_by_condition: dict[str, list[dict[str, Any]]],
        redeems_by_title: dict[str, list[dict[str, Any]]],
        redeem_allocations: dict[str, float],
    ) -> tuple[bool, bool, dict[str, int]]:
        pos = dict(position)
        counters = {"polySettled": 0, "kalshiSettled": 0, "terminalOneSided": 0}
        changed = False

        condition_id = str(pos.get("polyConditionId") or (poly_market or {}).get("condition_id") or "").lower()
        if condition_id and pos.get("polyConditionId") != condition_id:
            pos["polyConditionId"] = condition_id
            changed = True

        position_redeems = list(redeems_by_condition.get(condition_id, [])) if condition_id else []
        if not position_redeems:
            position_redeems = list(redeems_by_title.get(self._title_key(pos.get("polyTitle")), []))

        if not self._has_venue_exposure(pos, "polymarket") and pos.pop("polySettlement", None) is not None:
            changed = True
        if not self._has_venue_exposure(pos, "kalshi") and pos.pop("kalshiSettlement", None) is not None:
            changed = True

        if self._has_venue_exposure(pos, "polymarket"):
            poly_settlement = self._poly_settlement(pos, poly_market, position_redeems, redeem_allocations)
            if poly_settlement and pos.get("polySettlement") != poly_settlement:
                pos["polySettlement"] = poly_settlement
                changed = True
                counters["polySettled"] += 1

        if self._has_venue_exposure(pos, "kalshi"):
            kalshi_settlement = self._kalshi_settlement(pos, kalshi_market)
            if kalshi_settlement and pos.get("kalshiSettlement") != kalshi_settlement:
                pos["kalshiSettlement"] = kalshi_settlement
                changed = True
                counters["kalshiSettled"] += 1

        if self._mark_terminal_one_sided(pos, poly_market, kalshi_market):
            changed = True
            counters["terminalOneSided"] += 1

        closed = self._close_if_fully_settled(pos)
        if closed:
            return True, True, counters
        if changed:
            store.upsert_position(pos)
        return changed, False, counters

    @staticmethod
    def _has_venue_exposure(position: dict[str, Any], venue: str) -> bool:
        if position.get("recoveryState") in {"one_sided", "recovery_stopped", "terminal_one_sided"}:
            return str(position.get("filledVenue") or "") == venue
        return True

    def _poly_settlement(
        self,
        position: dict[str, Any],
        market: dict[str, Any] | None,
        redemptions: list[dict[str, Any]],
        redeem_allocations: dict[str, float],
    ) -> dict[str, Any] | None:
        if _settlement_status(position.get("polySettlement")) in SETTLED_SETTLEMENT_STATUSES:
            return None
        contracts = _float(position.get("contracts"))
        if contracts <= 0:
            return None
        action = str(position.get("polyAction") or "").upper()
        fallback_end = str(position.get("polyEndDate") or "")
        terminal = _market_is_terminal(market, fallback_end)
        winning_action = _poly_winning_action(market, fallback_end)

        matching_redeem = self._matching_redeem(redemptions, action)
        if matching_redeem:
            allocation_key = str(matching_redeem.get("refId") or matching_redeem.get("id") or "")
            verified_amount = _verified_redeem_amount(matching_redeem)
            if verified_amount is None:
                return None
            allocated = redeem_allocations.get(allocation_key, 0.0)
            available = max(0.0, verified_amount - allocated)
            amount = min(contracts, available)
            if amount <= 0:
                source = (
                    "polymarket_redeem_verified_zero"
                    if verified_amount <= 0
                    else "polymarket_redeem_verified_exhausted"
                )
                return {
                    "status": "settled_lost",
                    "amount": 0.0,
                    "currency": "pUSD",
                    "settledAt": matching_redeem.get("updatedAt") or matching_redeem.get("createdAt") or utc_now(),
                    "conditionId": matching_redeem.get("conditionId"),
                    "transactionID": matching_redeem.get("refId"),
                    "transactionHash": (matching_redeem.get("data") or {}).get("transactionHash"),
                    "source": source,
                    "verifiedRedeemAmount": verified_amount,
                }
            redeem_allocations[allocation_key] = allocated + amount
            return {
                "status": "confirmed",
                "amount": amount,
                "currency": "pUSD",
                "settledAt": matching_redeem.get("updatedAt") or matching_redeem.get("createdAt") or utc_now(),
                "conditionId": matching_redeem.get("conditionId"),
                "transactionID": matching_redeem.get("refId"),
                "transactionHash": (matching_redeem.get("data") or {}).get("transactionHash"),
                "source": "polymarket_redeem_verified_amount",
                "verifiedRedeemAmount": verified_amount,
            }

        if terminal and winning_action and action and action != winning_action:
            return {
                "status": "settled_lost",
                "amount": 0.0,
                "currency": "pUSD",
                "settledAt": utc_now(),
                "conditionId": position.get("polyConditionId"),
                "source": "polymarket_market_result" if str((market or {}).get("result") or "").strip() else "polymarket_terminal_price_after_close",
                "winningAction": winning_action,
            }
        return None

    def _matching_redeem(self, redemptions: list[dict[str, Any]], action: str) -> dict[str, Any] | None:
        if not redemptions:
            return None
        unattributed: dict[str, Any] | None = None
        for redeem in redemptions:
            data = redeem.get("data") or {}
            positions = data.get("positions") if isinstance(data.get("positions"), list) else []
            if not positions:
                unattributed = redeem
                continue
            for item in positions:
                if _action_from_outcome(item.get("outcome")) == action:
                    return redeem
        return unattributed

    @staticmethod
    def _title_key(value: Any) -> str:
        return " ".join(str(value or "").lower().split())

    def _kalshi_settlement(self, position: dict[str, Any], market: dict[str, Any] | None) -> dict[str, Any] | None:
        if _settlement_status(position.get("kalshiSettlement")) in SETTLED_SETTLEMENT_STATUSES:
            return None
        value = _kalshi_settlement_value(market)
        if value is None:
            return None
        contracts = _float(position.get("contracts"))
        action = str(position.get("kalshiAction") or "").upper()
        payout_per_contract = value if action == "YES" else 1 - value
        return {
            "status": "settled",
            "amount": contracts * payout_per_contract,
            "currency": "USD",
            "settledAt": utc_now(),
            "marketId": position.get("kalshiId"),
            "source": "kalshi_market_result",
            "settlementValue": value,
        }

    def _mark_terminal_one_sided(
        self,
        position: dict[str, Any],
        poly_market: dict[str, Any] | None,
        kalshi_market: dict[str, Any] | None,
    ) -> bool:
        if position.get("recoveryState") != "one_sided":
            return False
        missing = str(position.get("missingVenue") or "")
        if missing == "polymarket":
            terminal = _market_is_terminal(poly_market, str(position.get("polyEndDate") or ""))
            missing_status = str((poly_market or {}).get("status") or "")
        elif missing == "kalshi":
            terminal = _market_is_terminal(kalshi_market, str(position.get("kalshiEndDate") or ""))
            missing_status = str((kalshi_market or {}).get("status") or "")
        else:
            return False
        if not terminal:
            return False
        position["recoveryState"] = "terminal_one_sided"
        position["recoveryStoppedAt"] = utc_now()
        position["recoveryStopReason"] = "missing_counterpart_terminal"
        position["terminalMissingVenue"] = missing
        position["terminalMissingStatus"] = missing_status
        position["followUpStatus"] = "terminal_one_sided_settling"
        store.log(
            "warning",
            "one_sided_recovery_stopped",
            "One-sided recovery stopped because the missing counterpart is terminal",
            {"positionId": position.get("id"), "missingVenue": missing},
        )
        return True

    def _close_if_fully_settled(self, position: dict[str, Any]) -> bool:
        if position.get("status") != "open" or position.get("executionMode") != "live":
            return False
        position_id = str(position.get("id") or "")
        if not position_id:
            return False

        if position.get("recoveryState") in {"one_sided", "recovery_stopped", "terminal_one_sided"}:
            filled = str(position.get("filledVenue") or "")
            settlement_field = "polySettlement" if filled == "polymarket" else f"{filled}Settlement"
            settlement = position.get(settlement_field)
            if _settlement_status(settlement) not in SETTLED_SETTLEMENT_STATUSES:
                return False
            payout = _float(settlement.get("amount") if isinstance(settlement, dict) else 0)
            reason = f"{filled}_one_sided_settled"
        else:
            poly = position.get("polySettlement")
            kalshi = position.get("kalshiSettlement")
            if (
                _settlement_status(poly) not in SETTLED_SETTLEMENT_STATUSES
                or _settlement_status(kalshi) not in SETTLED_SETTLEMENT_STATUSES
            ):
                return False
            payout = _float(poly.get("amount") if isinstance(poly, dict) else 0) + _float(
                kalshi.get("amount") if isinstance(kalshi, dict) else 0
            )
            reason = "settlement_reconciled"

        realized = payout - _float(position.get("totalCapital"))
        store.upsert_position(position)
        store.upsert_ledger_entry(
            {
                "venue": "portfolio",
                "eventType": "position_realized",
                "status": "settled",
                "amount": realized,
                "currency": "USD",
                "positionId": position_id,
                "marketId": position.get("pairId") or f"{position.get('polyId')}::{position.get('kalshiId')}",
                "refId": f"position:{position_id}:settled",
                "data": {
                    "reason": reason,
                    "payout": payout,
                    "totalCapital": _float(position.get("totalCapital")),
                    "polySettlement": position.get("polySettlement"),
                    "kalshiSettlement": position.get("kalshiSettlement"),
                },
            }
        )
        closed = store.close_position(position_id, realized, reason)
        if closed:
            store.log(
                "info",
                "position_settlement_reconciled",
                f"Position settled: {reason}",
                {"positionId": position_id, "realizedPnl": realized, "payout": payout},
            )
            return True
        return False

    def _record_runtime(self, summary: dict[str, Any]) -> None:
        interval = _env_interval()
        next_scan_at = datetime.now(timezone.utc).timestamp() + interval
        store.set_state(
            "settlement_reconciler_runtime",
            {
                "enabled": _enabled(),
                "lastScanAt": summary.get("finishedAt") or utc_now(),
                "nextScanAt": datetime.fromtimestamp(next_scan_at, timezone.utc).isoformat(),
                "lastSummary": summary,
            },
        )


settlement_reconciler = SettlementReconciler()
