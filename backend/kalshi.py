import base64
import hashlib
import os
import time
import asyncio
import httpx
from datetime import datetime, timezone
from typing import Any

PROJECT_ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
BASE_URL = os.getenv("KALSHI_BASE_URL_OVERRIDE", "").strip() or "https://api.elections.kalshi.com/trade-api/v2"
EVENTS_ENDPOINT = f"{BASE_URL}/events"
MARKETS_ENDPOINT = f"{BASE_URL}/markets"
_SIGNING_KEY_CACHE: dict[str, object] = {"secret": "", "private_key": None}
MARKET_PAGE_LIMIT = 1000
EVENT_PAGE_LIMIT = 200
WINDOW_FETCH_CONCURRENCY = 3


def _env(*names: str) -> str:
    for name in names:
        value = os.getenv(name, "").strip()
        if value:
            return value
    return ""


def _read_multiline_env_key(var_name: str) -> str:
    """
    Read a multi-line value from the .env file that python-dotenv would truncate.
    Returns the joined value (newlines stripped, base64 body only).
    """
    env_path = os.path.join(PROJECT_ROOT, ".env")
    if not os.path.exists(env_path):
        return ""
    lines = []
    capturing = False
    prefix = f"{var_name}="
    import re
    _env_key_pattern = re.compile(r'^[A-Z_][A-Z0-9_]*=')
    with open(env_path, "r") as f:
        for line in f:
            stripped = line.rstrip("\n")
            if stripped.startswith(prefix):
                capturing = True
                lines.append(stripped[len(prefix):])
            elif capturing:
                # Stop at blank line, comment, or a new KEY= line
                if not stripped or stripped.startswith("#") or _env_key_pattern.match(stripped):
                    break
                lines.append(stripped.strip())
    return "".join(lines)


def _read_private_key() -> str:
    inline = _env("KALSHI_SECRET", "KALSHI_PRIVATE_KEY")
    if inline:
        return inline

    for var_name in ("KALSHI_SECRET", "KALSHI_PRIVATE_KEY"):
        raw = _read_multiline_env_key(var_name).strip()
        if raw:
            return raw

    key_path = _env("KALSHI_PRIVATE_KEY_PATH")
    if not key_path:
        return ""

    candidates = []
    if key_path.startswith(("/", "\\")):
        candidates.append(os.path.normpath(key_path))
        candidates.append(os.path.normpath(os.path.join(PROJECT_ROOT, key_path.lstrip("/\\"))))
    elif os.path.isabs(key_path):
        candidates.append(os.path.normpath(key_path))
        candidates.append(os.path.normpath(os.path.join(PROJECT_ROOT, key_path.lstrip("/\\"))))
    else:
        candidates.append(os.path.normpath(os.path.join(PROJECT_ROOT, key_path)))

    resolved = next((path for path in candidates if os.path.exists(path)), "")
    if not resolved:
        return ""

    with open(resolved, "r") as f:
        return f.read().strip()


def _build_auth_headers(method: str, path: str) -> dict:
    """Build Kalshi RSA-PSS authentication headers. Returns empty dict if keys not set."""
    api_key = _env("KALSHI_API_KEY", "KALSHI_API_KEY_ID")
    secret = _read_private_key()

    if not api_key or not secret:
        return {}

    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding

        cached_key = _SIGNING_KEY_CACHE.get("private_key")
        if cached_key is not None and _SIGNING_KEY_CACHE.get("secret") == secret:
            private_key = cached_key
        else:
            # Wrap raw base64 key body in PEM headers if not already present,
            # trying both PKCS#8 and PKCS#1.
            if not secret.startswith("-----"):
                private_key = None
                for header, footer in [
                    ("-----BEGIN PRIVATE KEY-----", "-----END PRIVATE KEY-----"),
                    ("-----BEGIN RSA PRIVATE KEY-----", "-----END RSA PRIVATE KEY-----"),
                ]:
                    try:
                        pem = f"{header}\n{secret}\n{footer}"
                        private_key = serialization.load_pem_private_key(pem.encode(), password=None)
                        break
                    except Exception:
                        continue
                if private_key is None:
                    return {}
            else:
                private_key = serialization.load_pem_private_key(secret.encode(), password=None)
            _SIGNING_KEY_CACHE["secret"] = secret
            _SIGNING_KEY_CACHE["private_key"] = private_key
        timestamp_ms = str(int(time.time() * 1000))
        msg = (timestamp_ms + method.upper() + path).encode()

        signature = private_key.sign(
            msg,
            padding.PSS(
                mgf=padding.MGF1(hashes.SHA256()),
                salt_length=padding.PSS.DIGEST_LENGTH,
            ),
            hashes.SHA256(),
        )
        return {
            "KALSHI-ACCESS-KEY": api_key,
            "KALSHI-ACCESS-TIMESTAMP": timestamp_ms,
            "KALSHI-ACCESS-SIGNATURE": base64.b64encode(signature).decode(),
        }
    except Exception:
        return {}


def _normalize_market(raw: dict, event_title: str = "", event_category: str = "") -> dict:
    ticker = raw.get("ticker", "")
    url = f"https://kalshi.com/markets/{ticker}" if ticker else ""
    candidate_title = raw.get("yes_sub_title") or raw.get("subtitle")
    parent_title = event_title or raw.get("title") or raw.get("event_ticker", "")
    title = _combined_market_title(parent_title, candidate_title) or "Unknown"
    yes_bid = _parse_float(raw.get("yes_bid_dollars", 0))
    yes_ask = _parse_float(raw.get("yes_ask_dollars", 0))
    no_bid = _parse_float(raw.get("no_bid_dollars", 0))
    no_ask = _parse_float(raw.get("no_ask_dollars", 0))

    rules = "\n\n".join(
        str(raw.get(key) or "").strip()
        for key in ("rules_primary", "rules_secondary")
        if str(raw.get(key) or "").strip()
    )

    return {
        "id": ticker,
        "title": title,
        "category": event_category or raw.get("event_ticker", ""),
        "volume": _parse_fixed_point(raw.get("volume_fp", "0")),
        "liquidity": _estimate_liquidity(raw, yes_bid, yes_ask, no_bid, no_ask),
        "yes_bid": yes_bid,
        "yes_ask": yes_ask,
        "no_bid": no_bid,
        "no_ask": no_ask,
        "best_bid": yes_bid,
        "best_ask": yes_ask,
        "end_date": raw.get("close_time", raw.get("latest_expiration_time", "")),
        "status": raw.get("status", ""),
        "result": raw.get("result", ""),
        "settlement_value": raw.get("settlement_value_dollars", ""),
        "expiration_time": raw.get("expiration_time", ""),
        "latest_expiration_time": raw.get("latest_expiration_time", ""),
        "source": "kalshi",
        "url": url,
        "condition_id": ticker,
        "rules": rules,
        "event_title": event_title or raw.get("event_ticker", ""),
        "subtitle": candidate_title or "",
        "event_ticker": raw.get("event_ticker", ""),
        "series_ticker": raw.get("series_ticker", ""),
        "outcomes": ["Yes", "No"],
    }


def _combined_market_title(parent_title: str | None, candidate_title: str | None) -> str:
    parent = str(parent_title or "").strip()
    candidate = str(candidate_title or "").strip()
    if not parent:
        return candidate
    if not candidate:
        return parent
    parent_folded = " ".join(parent.casefold().split())
    candidate_folded = " ".join(candidate.casefold().split())
    if candidate_folded in parent_folded:
        return parent
    return f"{parent} — {candidate}"


def _parse_float(value) -> float:
    try:
        return float(value) if value else 0.0
    except (ValueError, TypeError):
        return 0.0


def _parse_fixed_point(value) -> float:
    """Kalshi fixed-point fields are string integers representing centis (x100)."""
    try:
        raw = int(value) if value else 0
        return raw / 100.0
    except (ValueError, TypeError):
        return _parse_float(value)


def _estimate_liquidity(raw: dict, yes_bid: float, yes_ask: float, no_bid: float, no_ask: float) -> float:
    """
    Kalshi's events endpoint often returns liquidity_dollars as 0 even when top-of-book
    sizes are present. Fall back to estimated visible dollar depth at the best prices.
    """
    reported = _parse_float(raw.get("liquidity_dollars", 0))
    if reported > 0:
        return reported

    size_fields = {
        "yes_bid_size_fp": yes_bid,
        "yes_ask_size_fp": yes_ask,
        "no_bid_size_fp": no_bid,
        "no_ask_size_fp": no_ask,
    }
    return sum(_parse_fixed_point(raw.get(field, 0)) * price for field, price in size_fields.items())


def _iso_to_unix(iso_str: str, end_of_day: bool = False) -> int | None:
    """Convert ISO8601 date string to Unix timestamp (seconds)."""
    if not iso_str:
        return None
    try:
        value = iso_str.strip()
        if len(value) == 10:
            dt = datetime.fromisoformat(value)
            if end_of_day:
                dt = dt.replace(hour=23, minute=59, second=59)
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except (ValueError, TypeError):
        return None


def _date_key(value: str) -> str:
    return str(value or "")[:10]


def _passes_filters(
    market: dict,
    end_date_min: str | None = None,
    end_date_max: str | None = None,
    volume_min: float | None = None,
    liquidity_min: float | None = None,
) -> bool:
    end_date = _date_key(market.get("end_date", ""))
    if end_date_min and (not end_date or end_date < _date_key(end_date_min)):
        return False
    if end_date_max and (not end_date or end_date > _date_key(end_date_max)):
        return False
    if volume_min is not None and volume_min > 0 and market["volume"] < volume_min:
        return False
    if liquidity_min is not None and liquidity_min > 0 and market["liquidity"] < liquidity_min:
        return False
    return True


def _event_metadata(event: dict) -> dict:
    return {
        "title": event.get("title", ""),
        "category": event.get("category", ""),
    }


def _open_status(raw: dict) -> bool:
    return str(raw.get("status", "")).lower() in {"active", "open"}


def _apply_close_params(params: dict, min_close_ts: int | None, max_close_ts: int | None) -> dict:
    if min_close_ts is not None:
        params["min_close_ts"] = min_close_ts
    if max_close_ts is not None:
        params["max_close_ts"] = max_close_ts
    return params


async def _get_json(client: httpx.AsyncClient, url: str, params: dict, headers: dict) -> dict:
    for attempt in range(4):
        try:
            resp = await client.get(url, params=params, headers=headers)
        except (httpx.TimeoutException, httpx.TransportError):
            if attempt == 3:
                raise
            await asyncio.sleep(0.5 * (2 ** attempt))
            continue
        if resp.status_code not in {429, 500, 502, 503, 504}:
            resp.raise_for_status()
            return resp.json()

        retry_after = resp.headers.get("retry-after")
        try:
            delay = float(retry_after) if retry_after else 0.5 * (2 ** attempt)
        except ValueError:
            delay = 0.5 * (2 ** attempt)
        await asyncio.sleep(delay)

    resp.raise_for_status()
    return {}


async def _fetch_market_pages(
    client: httpx.AsyncClient,
    params: dict,
    max_pages: int,
) -> tuple[list[dict], bool]:
    markets: list[dict] = []
    cursor = None
    auth_headers = _build_auth_headers("GET", "/trade-api/v2/markets")

    for _ in range(max_pages):
        page_params = dict(params)
        if cursor:
            page_params["cursor"] = cursor
        data = await _get_json(client, MARKETS_ENDPOINT, page_params, auth_headers)
        markets.extend(data.get("markets", []))
        cursor = data.get("cursor")
        if not cursor:
            return markets, False

    return markets, bool(cursor)


async def _fetch_market_window(
    client: httpx.AsyncClient,
    min_close_ts: int,
    max_close_ts: int,
    max_pages: int,
) -> list[dict]:
    params = _apply_close_params(
        {"limit": MARKET_PAGE_LIMIT, "status": "open", "mve_filter": "exclude"},
        min_close_ts,
        max_close_ts,
    )
    markets, _ = await _fetch_market_pages(client, params, max_pages)
    return markets


async def _fetch_event_pages(
    client: httpx.AsyncClient,
    max_pages: int,
    min_close_ts: int | None,
) -> tuple[list[dict], dict[str, dict]]:
    events: list[dict] = []
    metadata: dict[str, dict] = {}
    cursor = None
    auth_headers = _build_auth_headers("GET", "/trade-api/v2/events")

    for _ in range(max_pages):
        params: dict = {"limit": EVENT_PAGE_LIMIT, "with_nested_markets": "true", "status": "open"}
        if min_close_ts is not None:
            # /events supports min_close_ts, but not max_close_ts.
            params["min_close_ts"] = min_close_ts
        if cursor:
            params["cursor"] = cursor

        data = await _get_json(client, EVENTS_ENDPOINT, params, auth_headers)
        page_events = data.get("events", [])
        if not page_events:
            break

        for event in page_events:
            ticker = event.get("event_ticker", "")
            if ticker:
                metadata[ticker] = _event_metadata(event)
        events.extend(page_events)

        cursor = data.get("cursor")
        if not cursor:
            break

    return events, metadata


async def _fetch_event_metadata(
    client: httpx.AsyncClient,
    event_tickers: list[str],
) -> dict[str, dict]:
    metadata: dict[str, dict] = {}
    auth_headers = _build_auth_headers("GET", "/trade-api/v2/events")
    batches = [event_tickers[i:i + 80] for i in range(0, len(event_tickers), 80)]

    for batch in batches:
        data = await _get_json(
            client,
            EVENTS_ENDPOINT,
            {"tickers": ",".join(batch), "limit": min(EVENT_PAGE_LIMIT, len(batch))},
            auth_headers,
        )
        events = data.get("events", [])
        for event in events:
            ticker = event.get("event_ticker", "")
            if ticker:
                metadata[ticker] = _event_metadata(event)

    return metadata


def _close_windows(min_close_ts: int | None, max_close_ts: int | None) -> list[tuple[int, int]]:
    now = int(time.time())
    start = min_close_ts if min_close_ts is not None else now - (6 * 60 * 60)

    if max_close_ts is not None:
        return [(start, max_close_ts)] if max_close_ts > start else []

    boundaries = [start]
    for days in (1, 2, 4, 7, 10, 14, 18, 22, 26, 30):
        boundaries.append(now + (days * 24 * 60 * 60))
    return [(left, right) for left, right in zip(boundaries, boundaries[1:]) if right > left]


async def fetch_markets_by_tickers(tickers: list[str]) -> list[dict]:
    """Fetch specific Kalshi markets by their tickers, one request each."""
    if not tickers:
        return []
    results = []
    async with httpx.AsyncClient(timeout=30.0) as client:
        for ticker in tickers:
            path = f"/trade-api/v2/markets/{ticker}"
            auth_headers = _build_auth_headers("GET", path)
            resp = await client.get(f"{BASE_URL}/markets/{ticker}", headers=auth_headers)
            if resp.status_code == 200:
                raw = resp.json().get("market", {})
                results.append(_normalize_market(raw))
    return results


async def fetch_all_markets(
    max_pages: int = 50,
    end_date_min: str | None = None,
    end_date_max: str | None = None,
    volume_min: float | None = None,
    liquidity_min: float | None = None,
) -> list[dict]:
    """
    Fetch open Kalshi prediction markets.

    Kalshi's /events pagination starts with far-future events, while /markets
    can be dominated by one active product family. Use both, plus bounded
    close-time windows, so current sports/weather markets do not get buried.
    """
    raw_by_ticker: dict[str, dict] = {}
    event_metadata: dict[str, dict] = {}

    min_close_ts = _iso_to_unix(end_date_min) if end_date_min else None
    max_close_ts = _iso_to_unix(end_date_max, end_of_day=True) if end_date_max else None

    async with httpx.AsyncClient(timeout=60.0) as client:
        if end_date_min or end_date_max:
            # A dated /markets query already covers the requested range. The
            # former implementation also paged /events and then fetched the
            # same range again as a close window, turning max_pages=5 into as
            # many as 15 sequential upstream pages before metadata lookups.
            base_params = _apply_close_params(
                {"limit": MARKET_PAGE_LIMIT, "status": "open", "mve_filter": "exclude"},
                min_close_ts,
                max_close_ts,
            )
            base_markets, _ = await _fetch_market_pages(client, base_params, max_pages)
            for raw in base_markets:
                ticker = raw.get("ticker", "")
                if ticker and _open_status(raw):
                    raw_by_ticker[ticker] = raw
        else:
            events, event_metadata = await _fetch_event_pages(client, max_pages, min_close_ts)
            for event in events:
                for raw in event.get("markets", []):
                    if _open_status(raw):
                        ticker = raw.get("ticker", "")
                        if ticker:
                            raw_by_ticker[ticker] = raw

            close_windows = _close_windows(min_close_ts, max_close_ts)
            semaphore = asyncio.Semaphore(WINDOW_FETCH_CONCURRENCY)

            async def fetch_window(start: int, end: int) -> list[dict]:
                async with semaphore:
                    return await _fetch_market_window(client, start, end, max_pages)

            window_markets = await asyncio.gather(
                *[fetch_window(start, end) for start, end in close_windows]
            )
            for markets in window_markets:
                for raw in markets:
                    ticker = raw.get("ticker", "")
                    if ticker and _open_status(raw):
                        raw_by_ticker[ticker] = raw

        missing_event_tickers = sorted(
            {
                raw.get("event_ticker", "")
                for raw in raw_by_ticker.values()
                if raw.get("event_ticker") and raw.get("event_ticker") not in event_metadata
            }
        )
        if missing_event_tickers:
            event_metadata.update(await _fetch_event_metadata(client, missing_event_tickers))

    markets = []
    for raw in raw_by_ticker.values():
        meta = event_metadata.get(raw.get("event_ticker", ""), {})
        market = _normalize_market(
            raw,
            event_title=meta.get("title", ""),
            event_category=meta.get("category", ""),
        )
        if _passes_filters(
            market,
            end_date_min=end_date_min,
            end_date_max=end_date_max,
            volume_min=volume_min,
            liquidity_min=liquidity_min,
        ):
            markets.append(market)

    return sorted(markets, key=lambda m: m["volume"], reverse=True)


async def fetch_market_catalog(max_pages: int = 10_000) -> tuple[list[dict], bool, int]:
    """Crawl every open Kalshi market by cursor; return markets, complete, pages used."""
    raw_by_ticker: dict[str, dict] = {}
    cursor = None
    pages_used = 0
    event_metadata: dict[str, dict] = {}
    async with httpx.AsyncClient(timeout=60.0) as client:
        auth_headers = _build_auth_headers("GET", "/trade-api/v2/markets")
        for _ in range(max_pages):
            params: dict[str, Any] = {
                "limit": MARKET_PAGE_LIMIT,
                "status": "open",
                # MVE contracts are hundreds of thousands of generated parlays,
                # not single binary markets that can map safely to Polymarket.
                "mve_filter": "exclude",
            }
            if cursor:
                params["cursor"] = cursor
            data = await _get_json(client, MARKETS_ENDPOINT, params, auth_headers)
            pages_used += 1
            for raw in data.get("markets", []):
                ticker = str(raw.get("ticker") or "")
                if ticker and _open_status(raw):
                    raw_by_ticker[ticker] = raw
            cursor = data.get("cursor")
            if not cursor:
                break

        complete = not bool(cursor)
        event_tickers = sorted({str(raw.get("event_ticker") or "") for raw in raw_by_ticker.values()} - {""})
        if event_tickers:
            event_metadata = await _fetch_event_metadata(client, event_tickers)

    markets = [
        _normalize_market(
            raw,
            event_title=event_metadata.get(str(raw.get("event_ticker") or ""), {}).get("title", ""),
            event_category=event_metadata.get(str(raw.get("event_ticker") or ""), {}).get("category", ""),
        )
        for raw in raw_by_ticker.values()
    ]
    return sorted(markets, key=lambda market: market["volume"], reverse=True), complete, pages_used


async def iter_market_catalog_pages(max_pages: int = 10_000):
    """Yield normalized open-market pages so exhaustive crawls use bounded memory."""
    cursor = None
    seen_cursors: set[str] = set()
    metadata_cache: dict[str, dict] = {}
    async with httpx.AsyncClient(timeout=60.0) as client:
        auth_headers = _build_auth_headers("GET", "/trade-api/v2/markets")
        for page_number in range(1, max_pages + 1):
            params: dict[str, Any] = {
                "limit": MARKET_PAGE_LIMIT,
                "status": "open",
                "mve_filter": "exclude",
            }
            if cursor:
                params["cursor"] = cursor
            data = await _get_json(client, MARKETS_ENDPOINT, params, auth_headers)
            raw_markets = [raw for raw in data.get("markets", []) if _open_status(raw)]
            event_tickers = sorted({str(raw.get("event_ticker") or "") for raw in raw_markets} - {""})
            missing_tickers = [ticker for ticker in event_tickers if ticker not in metadata_cache]
            if missing_tickers:
                metadata_cache.update(await _fetch_event_metadata(client, missing_tickers))
            markets = [
                _normalize_market(
                    raw,
                    event_title=metadata_cache.get(str(raw.get("event_ticker") or ""), {}).get("title", ""),
                    event_category=metadata_cache.get(str(raw.get("event_ticker") or ""), {}).get("category", ""),
                )
                for raw in raw_markets
            ]
            cursor = data.get("cursor")
            yield markets, page_number, not bool(cursor)
            if not cursor:
                return
            cursor_text = str(cursor)
            if cursor_text in seen_cursors:
                raise RuntimeError("Kalshi returned a repeated catalog cursor")
            seen_cursors.add(cursor_text)


async def fetch_balance() -> dict:
    """Fetch Kalshi account balance. Returns dollars (balance is stored in cents)."""
    path = "/trade-api/v2/portfolio/balance"
    auth_headers = _build_auth_headers("GET", path)
    if not auth_headers:
        return {"error": "Kalshi API key/private key not configured or private key path not found"}
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(f"{BASE_URL}/portfolio/balance", headers=auth_headers)
            if resp.status_code == 200:
                data = resp.json()
                # Kalshi returns balance in cents
                total_cents     = data.get("balance", 0)
                reserved_cents  = data.get("payout", 0)   # pending payouts / reserved
                available_cents = max(0, total_cents - reserved_cents)
                return {
                    "total":     total_cents     / 100,
                    "available": available_cents / 100,
                    "reserved":  reserved_cents  / 100,
                }
            return {"error": f"HTTP {resp.status_code}"}
    except Exception as e:
        return {"error": str(e)}
