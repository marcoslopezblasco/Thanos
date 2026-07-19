#!/usr/bin/env python3
import collections
import json
import re
import sqlite3
import sys


day = sys.argv[1] if len(sys.argv) > 1 else "2026-07-18"
db_path = sys.argv[2] if len(sys.argv) > 2 else "/opt/arbitroly/data/thanos.sqlite3"
start = f"{day}T00:00:00"
end_day = "2026-07-19" if day == "2026-07-18" else day
end = f"{end_day}T00:00:00"

conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
conn.row_factory = sqlite3.Row
rows = conn.execute(
    "SELECT created_at,event_type,message,data_json FROM bot_logs "
    "WHERE created_at>=? AND created_at<? ORDER BY created_at",
    (start, end),
).fetchall()

events = collections.Counter()
rejections = collections.Counter()
attempt_pairs = collections.Counter()
attempt_messages = collections.Counter()
attempts = []
hard_failures = []
attempt_reasons = collections.Counter()
fetch_latencies = []
price_move_venues = collections.Counter()
price_moves = []
eligible_scans = 0
eligible_items = 0
execution_items = 0
scan_pair_counts = []
max_edges = {}

for row in rows:
    events[row["event_type"]] += 1
    try:
        data = json.loads(row["data_json"] or "{}")
    except json.JSONDecodeError:
        data = {}
    if row["event_type"] == "scan_completed":
        if isinstance(data.get("summary"), dict):
            data = data["summary"]
        eligible_scans += int((data.get("eligibleCount") or 0) > 0)
        eligible_items += int(data.get("eligibleCount") or 0)
        execution_items += len(data.get("executions") or [])
        scan_pair_counts.append(int(data.get("pairsScanned") or 0))
        for rejection in data.get("rejections") or []:
            code = rejection.get("code") or "unknown"
            pair_id = rejection.get("id") or "unknown"
            rejections[code] += 1
            edge = (rejection.get("data") or {}).get("netEdge")
            if isinstance(edge, (int, float)):
                old = max_edges.get(pair_id)
                if old is None or edge > old[0]:
                    max_edges[pair_id] = (edge, row["created_at"], code)
    elif row["event_type"] == "trade_open_liquidity_miss":
        pair_id = data.get("pairId") or data.get("pair_id") or "unknown"
        attempt_pairs[pair_id] += 1
        attempt_messages[row["message"]] += 1
        reason = ((data.get("cooldown") or {}).get("reason") or "unknown")
        attempt_reasons[reason] += 1
        latency = (data.get("timing") or {}).get("freshMarketFetchMs")
        if isinstance(latency, (int, float)):
            fetch_latencies.append(float(latency))
        number = r"[0-9]+(?:\.[0-9]+)?"
        match = re.search(rf"^(Kalshi|Polymarket) (?:YES|NO) ask moved to ({number}), above max ({number})", str(data.get("error") or ""))
        if match:
            venue, current, previous = match.groups()
            price_move_venues[venue] += 1
            price_moves.append(float(current) - float(previous))
        attempts.append({
            "at": row["created_at"],
            "pair": pair_id,
            "message": row["message"],
            "data": data,
        })
    elif row["event_type"] == "trade_open_failed":
        hard_failures.append({
            "at": row["created_at"],
            "message": row["message"],
            "data": data,
        })

settings_events = []
for row in rows:
    if row["event_type"] in {"mode_changed", "settings_updated", "warmup_complete", "cloud_safe_boot"}:
        try:
            data = json.loads(row["data_json"] or "{}")
        except json.JSONDecodeError:
            data = {}
        settings_events.append({"at": row["created_at"], "event": row["event_type"], "message": row["message"], "data": data})

result = {
    "day": day,
    "events": events,
    "scan_summary": {
        "scan_count": events["scan_completed"],
        "first_scan": next((r["created_at"] for r in rows if r["event_type"] == "scan_completed"), None),
        "last_scan": next((r["created_at"] for r in reversed(rows) if r["event_type"] == "scan_completed"), None),
        "eligible_scans": eligible_scans,
        "eligible_items": eligible_items,
        "execution_items": execution_items,
        "min_pairs_scanned": min(scan_pair_counts) if scan_pair_counts else None,
        "max_pairs_scanned": max(scan_pair_counts) if scan_pair_counts else None,
    },
    "rejections": rejections,
    "attempt_pairs": attempt_pairs,
    "attempt_messages": attempt_messages,
    "attempt_reasons": attempt_reasons,
    "price_move_venues": price_move_venues,
    "price_move_deltas": {
        "count": len(price_moves),
        "min": min(price_moves) if price_moves else None,
        "median": sorted(price_moves)[len(price_moves) // 2] if price_moves else None,
        "p90": sorted(price_moves)[int(len(price_moves) * 0.9)] if price_moves else None,
        "max": max(price_moves) if price_moves else None,
    },
    "fresh_fetch_ms": {
        "count": len(fetch_latencies),
        "min": min(fetch_latencies) if fetch_latencies else None,
        "median": sorted(fetch_latencies)[len(fetch_latencies) // 2] if fetch_latencies else None,
        "p90": sorted(fetch_latencies)[int(len(fetch_latencies) * 0.9)] if fetch_latencies else None,
        "max": max(fetch_latencies) if fetch_latencies else None,
    },
    "attempt_first": attempts[:5],
    "attempt_last": attempts[-5:],
    "hard_failures": hard_failures,
    "top_max_edges": [
        {"pair": pair_id, "max_net_edge": values[0], "at": values[1], "code": values[2]}
        for pair_id, values in sorted(max_edges.items(), key=lambda item: item[1][0], reverse=True)[:40]
    ],
    "lifecycle": settings_events,
}
print(json.dumps(result, indent=2, sort_keys=True))
