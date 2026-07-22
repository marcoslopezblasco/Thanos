from proposed_markets import retrieve_candidates, verification_is_accepted
from store import Store


def _market(market_id: str, source: str, title: str, end_date: str = "2026-07-19T20:00:00Z") -> dict:
    return {
        "id": market_id,
        "source": source,
        "title": title,
        "event_title": "2026 World Cup",
        "category": "sports",
        "rules": f"This market resolves Yes if {title}.",
        "outcomes": ["Yes", "No"],
        "end_date": end_date,
    }


def test_retrieval_ranks_clear_counterpart_first():
    poly = [_market("p-spain", "polymarket", "Will Spain win the 2026 World Cup?")]
    kalshi = [
        _market("k-brazil", "kalshi", "Brazil to win the 2026 World Cup"),
        _market("k-spain", "kalshi", "Spain to win the 2026 World Cup"),
    ]

    candidates = retrieve_candidates(poly, kalshi, limit=10)

    assert candidates
    assert candidates[0]["pairKey"] == "p-spain::k-spain"
    assert candidates[0]["candidateScore"] > candidates[-1]["candidateScore"]


def test_retrieval_ignores_different_venue_settlement_dates():
    poly = [_market("p-spain", "polymarket", "Will Spain win the 2026 World Cup?")]
    kalshi = [_market("k-spain", "kalshi", "Spain to win the 2026 World Cup", "2027-12-31T00:00:00Z")]

    candidates = retrieve_candidates(poly, kalshi, limit=10)

    assert candidates
    assert candidates[0]["pairKey"] == "p-spain::k-spain"


def test_store_returns_only_accepted_proposals(tmp_path):
    local_store = Store(str(tmp_path / "proposals.db"))
    base = {
        "polyId": "p1",
        "polyTitle": "Poly title",
        "kalshiId": "k1",
        "kalshiTitle": "Kalshi title",
        "candidateScore": 0.8,
        "rulesHash": "hash",
    }
    local_store.upsert_proposed_market_pair({**base, "pairKey": "p1::k1", "state": "accepted", "confidence": 0.98})
    local_store.upsert_proposed_market_pair({**base, "pairKey": "p2::k2", "state": "rejected", "confidence": 0.91})

    accepted = local_store.list_proposed_market_pairs(state="accepted")

    assert [proposal["pairKey"] for proposal in accepted] == ["p1::k1"]
    assert local_store.proposed_market_pair_counts() == {"accepted": 1, "rejected": 1}


def test_acceptance_requires_completed_clean_consensus():
    verified = {
        "status": "reviewed",
        "verdict": "analog",
        "yesMapping": "kalshi_yes",
        "preferred": True,
        "confidence": 0.98,
        "riskFlags": [],
    }

    assert verification_is_accepted(verified, 0.97)
    assert not verification_is_accepted({**verified, "confidence": 0.96}, 0.97)
    assert not verification_is_accepted({**verified, "riskFlags": ["incomplete_rules"]}, 0.97)
    assert not verification_is_accepted({**verified, "verdict": "uncertain"}, 0.97)
