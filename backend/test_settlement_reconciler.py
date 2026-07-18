from settlement_reconciler import SettlementReconciler


def test_poly_settlement_infers_losing_action_from_terminal_price_after_close():
    settlement = SettlementReconciler()._poly_settlement(
        {
            "contracts": 6,
            "polyAction": "NO",
            "polyEndDate": "2000-01-01T19:00:00Z",
            "polyConditionId": "condition",
        },
        {
            "end_date": "2000-01-01T19:00:00Z",
            "yes_bid": 0.999,
            "no_bid": 0.01,
        },
        [],
        {},
    )

    assert settlement is not None
    assert settlement["status"] == "settled_lost"
    assert settlement["amount"] == 0
    assert settlement["source"] == "polymarket_terminal_price_after_close"
    assert settlement["winningAction"] == "YES"


def test_one_sided_reconcile_ignores_missing_venue_settlement(monkeypatch):
    saved = {}

    class FakeStore:
        def upsert_position(self, position):
            saved["position"] = dict(position)

    monkeypatch.setattr("settlement_reconciler.store", FakeStore())

    updated, closed, counters = SettlementReconciler()._reconcile_position(
        {
            "id": "position",
            "status": "open",
            "executionMode": "live",
            "recoveryState": "terminal_one_sided",
            "filledVenue": "polymarket",
            "missingVenue": "kalshi",
            "contracts": 6,
            "polyAction": "NO",
            "kalshiAction": "YES",
            "polyEndDate": "2099-01-01T00:00:00Z",
            "kalshiSettlement": {"status": "settled", "amount": 6},
        },
        {"id": "poly"},
        {"id": "kalshi", "result": "YES"},
        {},
        {},
        {},
    )

    assert updated is True
    assert closed is False
    assert counters["kalshiSettled"] == 0
    assert "kalshiSettlement" not in saved["position"]


def test_one_sided_polymarket_settlement_closes_position(monkeypatch):
    calls = {}

    class FakeStore:
        def upsert_position(self, position):
            calls["upsert_position"] = dict(position)

        def upsert_ledger_entry(self, entry):
            calls["ledger"] = dict(entry)

        def close_position(self, position_id, realized, reason):
            calls["close"] = {"positionId": position_id, "realized": realized, "reason": reason}
            return {"id": position_id, "status": "closed", "realizedPnl": realized, "closeReason": reason}

        def log(self, level, event_type, message, data=None):
            calls["log"] = {"level": level, "eventType": event_type, "message": message, "data": data or {}}

    monkeypatch.setattr("settlement_reconciler.store", FakeStore())

    closed = SettlementReconciler()._close_if_fully_settled(
        {
            "id": "position",
            "status": "open",
            "executionMode": "live",
            "recoveryState": "terminal_one_sided",
            "filledVenue": "polymarket",
            "totalCapital": 3.91,
            "polySettlement": {"status": "settled_lost", "amount": 0},
        }
    )

    assert closed is True
    assert calls["close"] == {
        "positionId": "position",
        "realized": -3.91,
        "reason": "polymarket_one_sided_settled",
    }
    assert calls["ledger"]["amount"] == -3.91
