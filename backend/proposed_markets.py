import asyncio
import hashlib
import json
import os
import re
from collections import defaultdict
from difflib import SequenceMatcher
from typing import Any

from ai_pair_review import verify_pair_with_consensus
from store import store, utc_now


STOP_WORDS = {
    "a", "an", "and", "are", "at", "be", "by", "for", "from", "if", "in", "is",
    "market", "of", "on", "or", "the", "this", "to", "will", "with", "yes",
}
def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name, "").strip().lower()
    if not value:
        return default
    return value in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        value = default
    return max(minimum, min(maximum, value))


def _env_float(name: str, default: float, minimum: float, maximum: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
    except ValueError:
        value = default
    return max(minimum, min(maximum, value))


class ProposedMarketsEngine:
    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self._scan_lock = asyncio.Lock()
        self._status: dict[str, Any] = {
            "running": False,
            "scanning": False,
            "lastScanAt": None,
            "lastError": None,
            "lastSummary": {},
        }

    async def start(self) -> None:
        if not _env_bool("PROPOSED_MARKETS_ENABLED", True):
            return
        if self._task and not self._task.done():
            return
        self._status["running"] = True
        self._task = asyncio.create_task(self._loop())

    async def shutdown(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        self._status["running"] = False

    def status(self) -> dict[str, Any]:
        return {
            **self._status,
            "enabled": _env_bool("PROPOSED_MARKETS_ENABLED", True),
            "minimumConfidence": _env_float("PROPOSED_MARKETS_MIN_CONFIDENCE", 0.97, 0.5, 1.0),
            "counts": store.proposed_market_pair_counts(),
        }

    def accepted(self, limit: int = 100) -> list[dict[str, Any]]:
        return store.list_proposed_market_pairs(state="accepted", limit=limit)

    async def _loop(self) -> None:
        await asyncio.sleep(_env_int("PROPOSED_MARKETS_INITIAL_DELAY_SECONDS", 20, 1, 3600))
        while True:
            try:
                await self.scan_once("scheduled")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._status["lastError"] = str(exc)
            await asyncio.sleep(_env_int("PROPOSED_MARKETS_INTERVAL_SECONDS", 900, 60, 86400))

    async def scan_once(self, trigger: str = "manual", max_pairs: int | None = None) -> dict[str, Any]:
        if self._scan_lock.locked():
            return {"trigger": trigger, "skipped": True, "reason": "scan already running"}
        async with self._scan_lock:
            self._status["scanning"] = True
            started_at = utc_now()
            try:
                poly = store.list_market_catalog("polymarket", limit=5000)
                kalshi = store.list_market_catalog("kalshi", limit=5000)
                limit = max_pairs or _env_int("PROPOSED_MARKETS_MAX_PAIRS_PER_SCAN", 60, 1, 500)
                candidates = retrieve_candidates(poly, kalshi, limit=limit)
                summary = {
                    "trigger": trigger,
                    "startedAt": started_at,
                    "polyMarkets": len(poly),
                    "kalshiMarkets": len(kalshi),
                    "candidates": len(candidates),
                    "processed": 0,
                    "accepted": 0,
                    "rejected": 0,
                    "errors": 0,
                }
                for candidate in candidates:
                    outcome = await self._process_candidate(candidate)
                    if outcome == "skipped":
                        continue
                    summary["processed"] += 1
                    summary[outcome] += 1
                summary["finishedAt"] = utc_now()
                self._status.update({"lastScanAt": summary["finishedAt"], "lastError": None, "lastSummary": summary})
                return summary
            except Exception as exc:
                self._status["lastError"] = str(exc)
                raise
            finally:
                self._status["scanning"] = False

    async def _process_candidate(self, candidate: dict[str, Any]) -> str:
        pair_key = candidate["pairKey"]
        rules_hash = _rules_hash(candidate["poly"], candidate["kalshi"])
        existing = store.get_proposed_market_pair(pair_key)
        if (
            existing
            and existing.get("rulesHash") == rules_hash
            and existing.get("state") in {"accepted", "rejected"}
            and (existing.get("verification") or {}).get("status") == "reviewed"
        ):
            return "skipped"

        base = {
            "pairKey": pair_key,
            "polyId": str(candidate["poly"].get("id") or ""),
            "polyTitle": str(candidate["poly"].get("title") or ""),
            "kalshiId": str(candidate["kalshi"].get("id") or ""),
            "kalshiTitle": str(candidate["kalshi"].get("title") or ""),
            "candidateScore": candidate["candidateScore"],
            "retrievalReasons": candidate["retrievalReasons"],
            "rulesHash": rules_hash,
        }
        store.upsert_proposed_market_pair({**base, "state": "analyzing", "confidence": 0})
        try:
            verification = await verify_pair_with_consensus({
                "pairKey": pair_key,
                "poly": candidate["poly"],
                "kalshi": candidate["kalshi"],
                "discovery": {"score": candidate["candidateScore"], "reasons": candidate["retrievalReasons"]},
            })
            confidence = float(verification.get("confidence") or 0)
            risk_flags = {str(flag) for flag in verification.get("riskFlags") or []}
            threshold = _env_float("PROPOSED_MARKETS_MIN_CONFIDENCE", 0.97, 0.5, 1.0)
            accepted = verification_is_accepted(verification, threshold)
            state = "accepted" if accepted else "rejected"
            store.upsert_proposed_market_pair({
                **base,
                "state": state,
                "decisionBasis": "ai_resolution_rule_consensus",
                "confidence": confidence,
                "verdict": verification.get("verdict"),
                "yesMapping": verification.get("yesMapping"),
                "summary": verification.get("summary"),
                "settlementAnalysis": verification.get("settlementAnalysis"),
                "riskFlags": list(risk_flags),
                "model": verification.get("model"),
                "verification": verification,
            })
            return state
        except Exception as exc:
            store.upsert_proposed_market_pair({
                **base,
                "state": "error",
                "confidence": 0,
                "summary": "Proposal verification failed.",
                "riskFlags": ["verification_error"],
                "error": str(exc),
            })
            return "errors"


def retrieve_candidates(poly_markets: list[dict[str, Any]], kalshi_markets: list[dict[str, Any]], *, limit: int) -> list[dict[str, Any]]:
    kalshi_index: dict[str, list[int]] = defaultdict(list)
    kalshi_features = [_features(market) for market in kalshi_markets]
    for index, features in enumerate(kalshi_features):
        for token in features["tokens"]:
            kalshi_index[token].append(index)

    candidates: list[dict[str, Any]] = []
    for poly in poly_markets:
        poly_features = _features(poly)
        candidate_indices: set[int] = set()
        for token in poly_features["tokens"]:
            matches = kalshi_index.get(token, [])
            if len(matches) <= 500:
                candidate_indices.update(matches)
        scored = []
        for index in candidate_indices:
            kalshi = kalshi_markets[index]
            features = kalshi_features[index]
            score, reasons = _retrieval_score(poly_features, features)
            if score < 0.32 or _hard_retrieval_conflict(poly, kalshi):
                continue
            scored.append((score, kalshi, reasons))
        for score, kalshi, reasons in sorted(scored, key=lambda item: item[0], reverse=True)[:3]:
            candidates.append({
                "pairKey": f"{poly.get('id')}::{kalshi.get('id')}",
                "poly": poly,
                "kalshi": kalshi,
                "candidateScore": round(score, 6),
                "retrievalReasons": reasons,
            })
    candidates.sort(key=lambda item: item["candidateScore"], reverse=True)
    return candidates[:limit]


def verification_is_accepted(verification: dict[str, Any], threshold: float) -> bool:
    return (
        verification.get("status") == "reviewed"
        and verification.get("verdict") in {"analog", "inverse"}
        and verification.get("yesMapping") in {"kalshi_yes", "kalshi_no"}
        and verification.get("preferred") is True
        and float(verification.get("confidence") or 0) >= threshold
        and not (verification.get("riskFlags") or [])
    )


def _features(market: dict[str, Any]) -> dict[str, Any]:
    title = _normalize(" ".join(str(market.get(key) or "") for key in ("title", "event_title", "subtitle", "category")))
    tokens = {token for token in title.split() if len(token) > 2 and token not in STOP_WORDS}
    return {"text": title, "tokens": tokens}


def _retrieval_score(poly: dict[str, Any], kalshi: dict[str, Any]) -> tuple[float, list[str]]:
    shared = poly["tokens"] & kalshi["tokens"]
    union = poly["tokens"] | kalshi["tokens"]
    jaccard = len(shared) / len(union) if union else 0
    containment = len(shared) / min(len(poly["tokens"]), len(kalshi["tokens"])) if poly["tokens"] and kalshi["tokens"] else 0
    sequence = SequenceMatcher(None, poly["text"], kalshi["text"]).ratio()
    score = min(1.0, jaccard * 0.48 + containment * 0.31 + sequence * 0.21)
    reasons = [f"{len(shared)} shared identity terms", f"title similarity {sequence:.2f}"]
    return score, reasons


def _hard_retrieval_conflict(poly: dict[str, Any], kalshi: dict[str, Any]) -> bool:
    # Venue close/settlement timestamps are intentionally ignored. They often
    # differ for the same real-world proposition and can move while one venue
    # waits for confirmation. Material time-window conflicts are determined
    # from the written resolution rules by the consensus verifier instead.
    del poly, kalshi
    return False


def _normalize(value: str) -> str:
    value = value.casefold()
    aliases = {
        "united states": "usa", "u s a": "usa", "democratic republic of congo": "congo",
        "korea republic": "south korea", "cote d ivoire": "ivory coast",
    }
    for source, target in aliases.items():
        value = value.replace(source, target)
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", value)).strip()


def _rules_hash(poly: dict[str, Any], kalshi: dict[str, Any]) -> str:
    payload = {
        "poly": {key: poly.get(key) for key in ("id", "title", "event_title", "rules", "outcomes")},
        "kalshi": {key: kalshi.get(key) for key in ("id", "title", "event_title", "rules", "outcomes")},
        "pipeline": "precision-consensus-v1",
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


proposed_markets_engine = ProposedMarketsEngine()
