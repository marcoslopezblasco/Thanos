from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

import requests
from dotenv import load_dotenv

load_dotenv()

from polymarket_redeemer import DATA_API_URL  # noqa: E402
from store import store, utc_now  # noqa: E402


def _float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _env_wallet() -> str:
    import os

    for name in (
        "POLYMARKET_PROXY",
        "POLYMARKET_FUNDER_ADDRESS",
        "RELAYER_API_KEY_ADDRESS",
        "POLYMARKET_ADDRESS",
    ):
        value = os.getenv(name, "").strip()
        if value:
            return value
    return ""


def _fetch_polymarket_redeem_activity(wallet: str, limit: int = 500) -> dict[str, dict[str, Any]]:
    by_hash: dict[str, dict[str, Any]] = {}
    offset = 0
    while True:
        resp = requests.get(
            f"{DATA_API_URL}/activity",
            params={"user": wallet, "limit": limit, "offset": offset},
            timeout=30,
        )
        resp.raise_for_status()
        batch = resp.json()
        if not isinstance(batch, list) or not batch:
            break
        for item in batch:
            if not isinstance(item, dict) or item.get("type") != "REDEEM":
                continue
            tx_hash = str(item.get("transactionHash") or "").lower()
            if not tx_hash:
                continue
            by_hash[tx_hash] = {
                "timestamp": item.get("timestamp"),
                "conditionId": item.get("conditionId"),
                "title": item.get("title"),
                "slug": item.get("slug"),
                "size": item.get("size"),
                "usdcSize": item.get("usdcSize"),
                "transactionHash": item.get("transactionHash"),
                "outcome": item.get("outcome"),
                "outcomeIndex": item.get("outcomeIndex"),
            }
        if len(batch) < limit:
            break
        offset += limit
    return by_hash


def _verified_amount(entry: dict[str, Any] | None) -> float | None:
    if not entry:
        return None
    data = entry.get("data") if isinstance(entry.get("data"), dict) else {}
    if data.get("actualPayoutVerified") is not True:
        return None
    return max(0.0, _float(entry.get("amount")))


def _tx_hash(entry: dict[str, Any] | None) -> str:
    data = (entry or {}).get("data") if isinstance((entry or {}).get("data"), dict) else {}
    return str(data.get("transactionHash") or "").lower()


def _update_redeem_ledger(
    activity_by_hash: dict[str, dict[str, Any]],
    *,
    apply: bool,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    summary = {
        "redeemLedgerScanned": 0,
        "redeemLedgerVerified": 0,
        "redeemLedgerZero": 0,
        "redeemLedgerUnverified": 0,
        "redeemLedgerFailed": 0,
        "redeemLedgerUpdated": 0,
        "verifiedRedeemUsdc": 0.0,
    }
    projected_entries: list[dict[str, Any]] = []
    for entry in store.list_ledger_entries(event_type="polymarket_redeem", limit=5000):
        summary["redeemLedgerScanned"] += 1
        data = entry.get("data") if isinstance(entry.get("data"), dict) else {}
        tx_hash = str(data.get("transactionHash") or "").lower()
        activity = activity_by_hash.get(tx_hash) if tx_hash else None
        current_status = str(entry.get("status") or "")

        if activity:
            redeemed_usdc = _float(activity.get("usdcSize"), _float(activity.get("size")))
            status = "confirmed" if redeemed_usdc > 0 else "confirmed_zero"
            payload = {
                **data,
                "actualPayoutVerified": True,
                "redeemedSize": _float(activity.get("size")),
                "redeemedUsdc": redeemed_usdc,
                "redeemActivity": activity,
                "correctedBackfillAt": utc_now(),
            }
            amount = redeemed_usdc
            summary["redeemLedgerVerified"] += 1
            if redeemed_usdc <= 0:
                summary["redeemLedgerZero"] += 1
            summary["verifiedRedeemUsdc"] += amount
        elif current_status == "failed":
            status = "failed"
            amount = 0.0
            payload = {
                **data,
                "actualPayoutVerified": False,
                "correctedBackfillAt": utc_now(),
            }
            summary["redeemLedgerFailed"] += 1
        else:
            status = "chain_confirmed"
            amount = 0.0
            payload = {
                **data,
                "actualPayoutVerified": False,
                "correctedBackfillAt": utc_now(),
            }
            summary["redeemLedgerUnverified"] += 1

        changed = (
            current_status != status
            or abs(_float(entry.get("amount")) - amount) > 0.0000001
            or data.get("actualPayoutVerified") is not payload.get("actualPayoutVerified")
        )
        if changed:
            summary["redeemLedgerUpdated"] += 1
        projected = {
            **entry,
            "status": status,
            "amount": amount,
            "data": payload,
        }
        projected_entries.append(projected)
        if apply and changed:
            store.upsert_ledger_entry(
                {
                    "id": entry.get("id"),
                    "createdAt": entry.get("createdAt"),
                    "venue": "polymarket",
                    "eventType": "polymarket_redeem",
                    "status": status,
                    "amount": amount,
                    "currency": entry.get("currency") or "pUSD",
                    "conditionId": entry.get("conditionId"),
                    "refId": entry.get("refId"),
                    "data": payload,
                }
            )
    return summary, projected_entries


def _ledger_maps(
    projected_entries: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    by_ref: dict[str, dict[str, Any]] = {}
    by_hash: dict[str, dict[str, Any]] = {}
    entries = projected_entries or store.list_ledger_entries(event_type="polymarket_redeem", limit=5000)
    for entry in entries:
        ref_id = str(entry.get("refId") or "")
        if ref_id:
            by_ref[ref_id] = entry
        tx_hash = _tx_hash(entry)
        if tx_hash:
            by_hash[tx_hash] = entry
    return by_ref, by_hash


def _poly_settlement_for_position(
    position: dict[str, Any],
    ledger_by_ref: dict[str, dict[str, Any]],
    ledger_by_hash: dict[str, dict[str, Any]],
    allocations: dict[str, float],
) -> dict[str, Any] | None:
    old = position.get("polySettlement") if isinstance(position.get("polySettlement"), dict) else None
    if not old:
        return None
    ref_id = str(old.get("transactionID") or "")
    tx_hash = str(old.get("transactionHash") or "").lower()
    entry = ledger_by_ref.get(ref_id) or ledger_by_hash.get(tx_hash)
    verified_amount = _verified_amount(entry)
    condition_id = (entry or {}).get("conditionId") or old.get("conditionId") or position.get("polyConditionId")
    common = {
        "currency": "pUSD",
        "settledAt": old.get("settledAt") or (entry or {}).get("updatedAt") or utc_now(),
        "conditionId": condition_id,
        "transactionID": ref_id or (entry or {}).get("refId"),
        "transactionHash": tx_hash or _tx_hash(entry),
    }
    if verified_amount is None:
        return {
            **common,
            "status": "unverified",
            "amount": 0.0,
            "source": "polymarket_redeem_unverified",
            "previousAmount": _float(old.get("amount")),
        }

    allocation_key = str((entry or {}).get("refId") or ref_id or tx_hash)
    allocated = allocations[allocation_key]
    available = max(0.0, verified_amount - allocated)
    amount = min(_float(position.get("contracts")), available)
    allocations[allocation_key] = allocated + amount
    if amount > 0:
        return {
            **common,
            "status": "confirmed",
            "amount": amount,
            "source": "polymarket_redeem_verified_amount",
            "verifiedRedeemAmount": verified_amount,
            "previousAmount": _float(old.get("amount")),
        }
    source = "polymarket_redeem_verified_zero" if verified_amount <= 0 else "polymarket_redeem_verified_exhausted"
    return {
        **common,
        "status": "settled_lost",
        "amount": 0.0,
        "source": source,
        "verifiedRedeemAmount": verified_amount,
        "previousAmount": _float(old.get("amount")),
    }


def _position_payout(position: dict[str, Any]) -> tuple[float, str]:
    if position.get("recoveryState") in {"one_sided", "recovery_stopped", "terminal_one_sided"}:
        filled = str(position.get("filledVenue") or "")
        settlement = position.get(f"{filled}Settlement") if filled else None
        payout = _float(settlement.get("amount") if isinstance(settlement, dict) else 0)
        return payout, f"{filled}_one_sided_settled" if filled else "one_sided_settled"
    poly = position.get("polySettlement") if isinstance(position.get("polySettlement"), dict) else {}
    kalshi = position.get("kalshiSettlement") if isinstance(position.get("kalshiSettlement"), dict) else {}
    return _float(poly.get("amount")) + _float(kalshi.get("amount")), "settlement_reconciled"


def _update_closed_positions(
    *,
    apply: bool,
    projected_redeem_entries: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    ledger_by_ref, ledger_by_hash = _ledger_maps(projected_redeem_entries)
    allocations: dict[str, float] = defaultdict(float)
    summary = {
        "closedLiveScanned": 0,
        "positionsUpdated": 0,
        "positionLedgerUpdated": 0,
        "recordedRealizedBefore": 0.0,
        "recordedRealizedAfter": 0.0,
        "recordedPolyBefore": 0.0,
        "recordedPolyAfter": 0.0,
    }
    positions = [
        position
        for position in store.list_positions("closed")
        if position.get("executionMode") == "live"
    ]
    positions.sort(key=lambda item: str(item.get("closedAt") or item.get("addedAt") or ""))
    for original in positions:
        summary["closedLiveScanned"] += 1
        position = dict(original)
        old_poly = position.get("polySettlement") if isinstance(position.get("polySettlement"), dict) else {}
        summary["recordedRealizedBefore"] += _float(position.get("realizedPnl"))
        summary["recordedPolyBefore"] += _float(old_poly.get("amount"))

        new_poly = _poly_settlement_for_position(position, ledger_by_ref, ledger_by_hash, allocations)
        if new_poly is not None:
            position["polySettlement"] = new_poly

        payout, reason = _position_payout(position)
        realized = payout - _float(position.get("totalCapital"))
        position["realizedPnl"] = realized
        position["settlementBackfilledAt"] = utc_now()
        position["settlementBackfillVersion"] = "verified_polymarket_redeem_amount_v1"
        if position.get("closeReason") == "settlement_reconciled" or new_poly is not None:
            position["closeReason"] = reason

        new_poly_amount = _float((position.get("polySettlement") or {}).get("amount"))
        summary["recordedRealizedAfter"] += realized
        summary["recordedPolyAfter"] += new_poly_amount

        changed = (
            abs(_float(original.get("realizedPnl")) - realized) > 0.0000001
            or old_poly != position.get("polySettlement")
        )
        if changed:
            summary["positionsUpdated"] += 1
        if apply and changed:
            store.upsert_position(position)

        ledger_ref = f"position:{position.get('id')}:settled"
        existing = store.get_ledger_by_ref(ledger_ref)
        if existing:
            old_amount = _float(existing.get("amount"))
            if abs(old_amount - realized) > 0.0000001 or changed:
                summary["positionLedgerUpdated"] += 1
            if apply and (abs(old_amount - realized) > 0.0000001 or changed):
                store.upsert_ledger_entry(
                    {
                        "id": existing.get("id"),
                        "createdAt": existing.get("createdAt"),
                        "venue": "portfolio",
                        "eventType": "position_realized",
                        "status": "settled",
                        "amount": realized,
                        "currency": "USD",
                        "positionId": position.get("id"),
                        "marketId": position.get("pairId") or f"{position.get('polyId')}::{position.get('kalshiId')}",
                        "refId": ledger_ref,
                        "data": {
                            "reason": reason,
                            "payout": payout,
                            "totalCapital": _float(position.get("totalCapital")),
                            "polySettlement": position.get("polySettlement"),
                            "kalshiSettlement": position.get("kalshiSettlement"),
                            "correctedBackfillAt": utc_now(),
                            "backfillVersion": "verified_polymarket_redeem_amount_v1",
                        },
                    }
                )
    summary["realizedDelta"] = summary["recordedRealizedAfter"] - summary["recordedRealizedBefore"]
    summary["polyPayoutDelta"] = summary["recordedPolyAfter"] - summary["recordedPolyBefore"]
    return summary


def run_backfill(*, apply: bool, wallet: str = "") -> dict[str, Any]:
    wallet = wallet or _env_wallet()
    if not wallet:
        raise RuntimeError("No Polymarket wallet found in env")
    activity_by_hash = _fetch_polymarket_redeem_activity(wallet)
    summary = {
        "apply": apply,
        "wallet": wallet,
        "activityRedeemsFetched": len(activity_by_hash),
        "startedAt": datetime.now(timezone.utc).isoformat(),
    }
    ledger_summary, projected_redeem_entries = _update_redeem_ledger(activity_by_hash, apply=apply)
    summary.update(ledger_summary)
    summary.update(_update_closed_positions(apply=apply, projected_redeem_entries=projected_redeem_entries))
    summary["finishedAt"] = datetime.now(timezone.utc).isoformat()
    if apply:
        store.log("info", "corrected_settlement_backfill", "Corrected settlement backfill completed", summary)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Backfill settlement PnL using verified Polymarket redeem activity.")
    parser.add_argument("--apply", action="store_true", help="Write corrections. Omit for a dry run.")
    parser.add_argument("--wallet", default="", help="Override Polymarket wallet address.")
    args = parser.parse_args()
    import json

    print(json.dumps(run_backfill(apply=args.apply, wallet=args.wallet), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
