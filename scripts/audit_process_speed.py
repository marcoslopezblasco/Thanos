#!/usr/bin/env python3
"""Read-only latency audit over production bot logs and execution intents."""

import argparse
import collections
import json
import sqlite3
import statistics
from datetime import datetime


def percentile(values, fraction):
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int((len(ordered) - 1) * fraction)))
    return round(ordered[index], 3)


def stats(values):
    if not values:
        return {"count": 0, "min": None, "median": None, "p90": None, "p95": None, "max": None}
    return {
        "count": len(values),
        "min": round(min(values), 3),
        "median": round(statistics.median(values), 3),
        "p90": percentile(values, 0.90),
        "p95": percentile(values, 0.95),
        "max": round(max(values), 3),
    }


def parse(value):
    try:
        return json.loads(value or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("db")
    parser.add_argument("--since", default="2026-07-19T00:00:00")
    args = parser.parse_args()
    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT created_at,event_type,message,data_json FROM bot_logs WHERE created_at>=? ORDER BY created_at",
        (args.since,),
    ).fetchall()
    events = collections.Counter(row["event_type"] for row in rows)
    timings = collections.defaultdict(list)
    attempts = []
    eligible_observations = collections.defaultdict(list)
    scan_durations = []
    scan_gaps = []
    prior_scan = None
    for row in rows:
        data = parse(row["data_json"])
        if row["event_type"] == "scan_completed":
            summary = data.get("summary") if isinstance(data.get("summary"), dict) else data
            duration = summary.get("durationMs")
            if isinstance(duration, (int, float)):
                scan_durations.append(float(duration))
            try:
                at = datetime.fromisoformat(row["created_at"])
                if prior_scan is not None:
                    scan_gaps.append((at - prior_scan).total_seconds() * 1000)
                prior_scan = at
            except ValueError:
                pass
            for item in summary.get("eligible") or []:
                pair = str(item.get("id") or item.get("pairId") or "unknown")
                eligible_observations[pair].append(row["created_at"])
        timing = data.get("timing") if isinstance(data.get("timing"), dict) else {}
        for key, value in timing.items():
            if isinstance(value, (int, float)) and (key.endswith("Ms") or key == "totalMs"):
                timings[key].append(float(value))
        if row["event_type"] in {"trade_opened", "trade_open_failed", "trade_open_liquidity_miss"}:
            attempts.append({
                "at": row["created_at"],
                "event": row["event_type"],
                "pair": data.get("pairId") or data.get("pair_id"),
                "error": data.get("error") or row["message"],
                "timing": timing,
            })

    order_rows = conn.execute(
        "SELECT venue,state,created_at,updated_at,details_json FROM execution_orders WHERE created_at>=? ORDER BY created_at",
        (args.since,),
    ).fetchall()
    intent_durations = collections.defaultdict(list)
    intent_states = collections.Counter()
    for row in order_rows:
        intent_states[f"{row['venue']}:{row['state']}"] += 1
        try:
            start = datetime.fromisoformat(row["created_at"])
            end = datetime.fromisoformat(row["updated_at"])
            intent_durations[row["venue"]].append((end - start).total_seconds() * 1000)
        except (TypeError, ValueError):
            pass

    lifetimes = []
    for observations in eligible_observations.values():
        if len(observations) > 1:
            start = datetime.fromisoformat(observations[0])
            end = datetime.fromisoformat(observations[-1])
            lifetimes.append((end - start).total_seconds() * 1000)
    settings_row = conn.execute(
        "SELECT value_json FROM app_settings WHERE key='bot_settings'"
    ).fetchone()
    settings = parse(settings_row[0]) if settings_row else {}
    for secret_key in ("telegram_bot_token", "polymarket_private_key", "kalshi_private_key"):
        if secret_key in settings:
            settings[secret_key] = "[redacted]"
    result = {
        "since": args.since,
        "events": events,
        "settings": settings,
        "scanDurationMs": stats(scan_durations),
        "scanGapMs": stats(scan_gaps),
        "timings": {key: stats(values) for key, values in sorted(timings.items())},
        "executionIntentStates": intent_states,
        "executionIntentLifetimeMs": {key: stats(values) for key, values in intent_durations.items()},
        "eligiblePairCount": len(eligible_observations),
        "multiObservationOpportunityLifetimeMs": stats(lifetimes),
        "attempts": attempts,
    }
    print(json.dumps(result, indent=2, default=dict))


if __name__ == "__main__":
    main()
