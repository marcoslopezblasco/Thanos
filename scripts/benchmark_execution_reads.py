#!/usr/bin/env python3
"""Benchmark the exact read requests used by the live execution fallback.

This is read-only: it never creates, signs, or submits an order.
"""
import argparse
import asyncio
import json
import statistics
import sys
import time
from pathlib import Path

import httpx


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

import kalshi  # noqa: E402


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("poly_market_id")
    parser.add_argument("kalshi_ticker")
    parser.add_argument("--runs", type=int, default=10)
    args = parser.parse_args()

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(3.0, connect=1.0),
        limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
    ) as client:
        gamma = await client.get(
            "https://gamma-api.polymarket.com/markets",
            params={"id": args.poly_market_id},
        )
        gamma.raise_for_status()
        markets = gamma.json()
        if not markets:
            raise SystemExit("Polymarket market not found")
        token_ids = markets[0].get("clobTokenIds") or []
        if isinstance(token_ids, str):
            token_ids = json.loads(token_ids)
        if len(token_ids) < 2:
            raise SystemExit("Polymarket token IDs unavailable")

        samples = []
        for _ in range(max(1, args.runs)):
            path = f"/trade-api/v2/markets/{args.kalshi_ticker}/orderbook"
            started = time.perf_counter()
            responses = await asyncio.gather(
                client.get("https://clob.polymarket.com/book", params={"token_id": token_ids[0]}),
                client.get("https://clob.polymarket.com/book", params={"token_id": token_ids[1]}),
                client.get(
                    f"{kalshi.BASE_URL}/markets/{args.kalshi_ticker}/orderbook",
                    params={"depth": 50},
                    headers=kalshi._build_auth_headers("GET", path),
                ),
            )
            for response in responses:
                response.raise_for_status()
            samples.append((time.perf_counter() - started) * 1000)

    ordered = sorted(samples)
    p90_index = min(len(ordered) - 1, int(len(ordered) * 0.9))
    print(json.dumps({
        "runs": len(samples),
        "minMs": round(min(samples), 3),
        "medianMs": round(statistics.median(samples), 3),
        "p90Ms": round(ordered[p90_index], 3),
        "maxMs": round(max(samples), 3),
    }, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
