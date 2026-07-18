#!/usr/bin/env python3
"""Fail closed when Polymarket reports this host as geographically blocked."""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request


GEOBLOCK_URL = "https://polymarket.com/api/geoblock"


def main() -> int:
    request = urllib.request.Request(
        GEOBLOCK_URL,
        headers={"Accept": "application/json", "User-Agent": "Arbitroly-GeoPreflight/1.0"},
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = json.load(response)
    except (OSError, urllib.error.URLError, json.JSONDecodeError) as exc:
        print(f"Polymarket geographic preflight could not be verified: {exc}", file=sys.stderr)
        return 2

    blocked = payload.get("blocked")
    country = str(payload.get("country") or "unknown")
    region = str(payload.get("region") or "")
    location = f"{country}/{region}" if region else country

    if blocked is not False:
        print(
            f"Polymarket geographic preflight failed: blocked={blocked!r}, location={location}",
            file=sys.stderr,
        )
        return 3

    print(f"Polymarket geographic preflight passed: blocked=false, location={location}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
