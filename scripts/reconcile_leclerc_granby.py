"""Scoped production repair for the 2026-07-19 Leclerc/Granby incident."""

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

from store import store, utc_now  # noqa: E402


GRANBY_PAIRED_ID = "8d0328b4190d6446b85f05a2dfc355ff"
GRANBY_ORPHAN_ID = "8499ebd9ce02bd6ce3923728194fd9a8"
LECLERC_ID = "ad2d39dfaff7584b248e54d0d573a150"
GRANBY_REDEEM_TX_ID = "019f7b5f-6c8f-7c89-8595-18e5cd8b7861"
GRANBY_REDEEM_TX_HASH = "0xaf930f5a36a76039b15ae9626bec969d4a200c53894f565a4e8e97d455d4e8e2"


def reconcile(*, apply: bool) -> dict:
    paired = store.get_position(GRANBY_PAIRED_ID)
    orphan = store.get_position(GRANBY_ORPHAN_ID)
    leclerc = store.get_position(LECLERC_ID)
    if not all((paired, orphan, leclerc)):
        raise RuntimeError("one or more scoped incident positions are missing")

    granby_kalshi_net = 0.6968
    granby_poly_net = -1.8576
    granby_paired_pnl = round(granby_kalshi_net + granby_poly_net, 6)
    granby_orphan_pnl = float(orphan.get("realizedPnl") or 0)

    leclerc_kalshi_gross = 1.2
    leclerc_kalshi_fees = 0.2941
    leclerc_kalshi_net = round(leclerc_kalshi_gross - leclerc_kalshi_fees, 6)
    leclerc_poly_cost = 4.61472
    leclerc_expected_poly_payout = 6.0
    leclerc_expected_total = round(
        leclerc_kalshi_net + leclerc_expected_poly_payout - leclerc_poly_cost,
        6,
    )

    now = utc_now()
    paired.update({
        "polySettlement": {
            "status": "settled_lost",
            "amount": 0.0,
            "currency": "pUSD",
            "settledAt": now,
            "conditionId": paired.get("polyConditionId"),
            "transactionID": GRANBY_REDEEM_TX_ID,
            "transactionHash": GRANBY_REDEEM_TX_HASH,
            "source": "polymarket_redeem_verified_zero",
            "verifiedRedeemAmount": 0.0,
        },
        "realizedPnl": granby_paired_pnl,
        "closeReason": "incident_reconciled_verified_venue_fills_and_zero_poly_redeem",
        "incidentReconciledAt": now,
        "incidentPnlBreakdown": {
            "kalshiNet": granby_kalshi_net,
            "polyNet": granby_poly_net,
            "polyPayout": 0.0,
        },
    })

    leclerc.update({
        "realizedPnl": leclerc_kalshi_net,
        "closeReason": "incident_reconciled_kalshi_flat_poly_settlement_pending",
        "settlementState": "polymarket_pending",
        "incidentReconciledAt": now,
        "provisionalTotalPnl": leclerc_expected_total,
        "incidentPnlBreakdown": {
            "kalshiGrossRealized": leclerc_kalshi_gross,
            "kalshiFees": leclerc_kalshi_fees,
            "kalshiNetRealized": leclerc_kalshi_net,
            "polyEntryCapital": leclerc_poly_cost,
            "polyExpectedPayout": leclerc_expected_poly_payout,
            "polyPayoutVerified": False,
        },
    })

    summary = {
        "apply": apply,
        "granbyPairedPnl": granby_paired_pnl,
        "granbyOrphanPnl": granby_orphan_pnl,
        "granbyCombinedPnl": round(granby_paired_pnl + granby_orphan_pnl, 6),
        "leclercKalshiRealizedPnl": leclerc_kalshi_net,
        "leclercProvisionalTotalPnl": leclerc_expected_total,
        "leclercSettlementState": "polymarket_pending",
    }
    if not apply:
        return summary

    store.upsert_position(paired)
    store.upsert_position(leclerc)
    store.upsert_ledger_entry({
        "venue": "portfolio",
        "eventType": "position_realized",
        "status": "settled",
        "amount": granby_paired_pnl,
        "currency": "USD",
        "positionId": GRANBY_PAIRED_ID,
        "marketId": paired.get("pairId"),
        "refId": f"position:{GRANBY_PAIRED_ID}:settled",
        "data": {
            "reason": paired["closeReason"],
            "payout": 3.6326,
            "totalCapital": 4.7934,
            "polySettlement": paired["polySettlement"],
            "incidentPnlBreakdown": paired["incidentPnlBreakdown"],
        },
    })
    store.log("info", "incident_positions_reconciled", "Reconciled Leclerc and Granby incident positions", summary)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    print(json.dumps(reconcile(apply=args.apply), indent=2, sort_keys=True))
