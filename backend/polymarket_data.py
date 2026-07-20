import base64
import hashlib
import hmac
import os
import time
import asyncio
import httpx

BASE_URL = "https://gamma-api.polymarket.com"
MARKETS_ENDPOINT = f"{BASE_URL}/markets"
MARKETS_KEYSET_ENDPOINT = f"{BASE_URL}/markets/keyset"
DISCOVERY_ORDERS = ("volumeNum", "volume24hr", "liquidityNum", "updatedAt")
MARKET_PAGE_LIMIT = 100
POLY_RATE_LIMIT_ATTEMPTS = 5
POLY_REQUEST_SPACING_SECONDS = 0.15


def _env(*names: str) -> str:
    for name in names:
        value = os.getenv(name, "").strip()
        if value:
            return value
    return ""


def _build_auth_headers(method: str, path: str, body: str = "") -> dict:
    """Build Polymarket L2 HMAC authentication headers. Returns empty dict if keys not set."""
    api_key    = _env("POLYMARKET_CLOB_API_KEY", "POLYMARKET_API_KEY")
    secret     = _env("POLYMARKET_CLOB_SECRET", "POLYMARKET_SECRET")
    passphrase = _env("POLYMARKET_CLOB_PASSPHRASE", "POLYMARKET_PASSPHRASE")
    address    = _env("POLYMARKET_ADDRESS")

    if not api_key or not secret:
        return {}

    try:
        timestamp = str(int(time.time()))
        message = timestamp + method.upper() + path
        if body:
            message += str(body).replace("'", '"')
        secret_bytes = base64.urlsafe_b64decode(secret)
        signature = base64.urlsafe_b64encode(
            hmac.new(secret_bytes, message.encode("utf-8"), hashlib.sha256).digest()
        ).decode("utf-8")
        headers = {
            "POLY_API_KEY":    api_key,
            "POLY_TIMESTAMP":  timestamp,
            "POLY_SIGNATURE":  signature,
            "POLY_PASSPHRASE": passphrase,
        }
        if address:
            headers["POLY_ADDRESS"] = address
        return headers
    except Exception:
        return {}


def _normalize_market(raw: dict) -> dict:
    condition_id = raw.get("conditionId", raw.get("condition_id", ""))
    slug = raw.get("slug", "")
    url = f"https://polymarket.com/event/{slug}" if slug else ""
    poly_fee_info = _extract_poly_fee_info(raw, "gamma")

    outcome_prices = _parse_outcome_prices(raw.get("outcomePrices", ""))
    yes_price = outcome_prices[0] if len(outcome_prices) > 0 else 0.0
    no_price = outcome_prices[1] if len(outcome_prices) > 1 else 0.0

    outcomes_raw = raw.get("outcomes", "")
    if isinstance(outcomes_raw, str):
        import json
        try:
            outcomes_list = json.loads(outcomes_raw) if outcomes_raw else ["Yes", "No"]
        except (json.JSONDecodeError, TypeError):
            outcomes_list = ["Yes", "No"]
    else:
        outcomes_list = outcomes_raw if outcomes_raw else ["Yes", "No"]

    return {
        "id": raw.get("id", ""),
        "title": raw.get("question", raw.get("title", "Unknown")),
        "category": raw.get("category", ""),
        "volume": _parse_float(raw.get("volumeNum", raw.get("volume", 0))),
        "liquidity": _parse_float(raw.get("liquidityNum", raw.get("liquidity", 0))),
        "yes_bid": _parse_float(raw.get("bestBid", 0)),
        "yes_ask": _parse_float(raw.get("bestAsk", 0)),
        "no_bid": no_price,
        "no_ask": no_price,
        "best_bid": _parse_float(raw.get("bestBid", 0)),
        "best_ask": _parse_float(raw.get("bestAsk", 0)),
        "end_date": raw.get("endDate", ""),
        "status": raw.get("status", ""),
        "active": raw.get("active"),
        "closed": raw.get("closed"),
        "archived": raw.get("archived"),
        "resolved": raw.get("resolved"),
        "result": raw.get("outcome", raw.get("result", "")),
        "source": "polymarket",
        "url": url,
        "condition_id": condition_id,
        "rules": raw.get("description", ""),
        "event_title": raw.get("groupItemTitle", raw.get("title", "")),
        "outcomes": outcomes_list,
        "fees_enabled": raw.get("feesEnabled", raw.get("fees_enabled")),
        "fee_type": raw.get("feeType", raw.get("fee_type", "")),
        "fee_schedule": raw.get("feeSchedule", raw.get("fee_schedule")),
        "taker_base_fee": raw.get("takerBaseFee", raw.get("taker_base_fee")),
        "poly_fee_info": poly_fee_info,
        "poly_fee_source": poly_fee_info.get("source", "") if poly_fee_info else "",
        "clobTokenIds": [],
        "yes_token_id": "",
        "no_token_id": "",
    }


def _parse_outcome_prices(value) -> list[float]:
    if not value:
        return []
    if isinstance(value, str):
        import json
        try:
            parsed = json.loads(value)
            return [float(x) for x in parsed]
        except (json.JSONDecodeError, TypeError, ValueError):
            return []
    if isinstance(value, list):
        return [float(x) for x in value]
    return []


def _parse_float(value) -> float:
    try:
        return float(value) if value else 0.0
    except (ValueError, TypeError):
        return 0.0


def _parse_optional_float(value) -> float | None:
    try:
        if value in (None, "") or isinstance(value, bool):
            return None
        return float(value)
    except (ValueError, TypeError):
        return None


def _first_present(data: dict, *keys: str):
    for key in keys:
        if key in data:
            return data.get(key)
    return None


def _extract_poly_fee_info(raw: dict, source: str) -> dict | None:
    fees_enabled = _first_present(raw, "feesEnabled", "fees_enabled")
    if fees_enabled is False:
        return {"rate": 0.0, "exponent": 0.0, "source": f"{source}_fees_disabled"}

    fee_data = _first_present(raw, "fd", "feeSchedule", "fee_schedule", "poly_fee_info", "polyFeeInfo")
    if isinstance(fee_data, dict):
        rate = _parse_optional_float(_first_present(fee_data, "r", "rate", "takerBaseFee", "taker_base_fee"))
        if rate is not None:
            exponent = _parse_optional_float(_first_present(fee_data, "e", "exponent")) or 0.0
            return {
                "rate": max(0.0, rate),
                "exponent": max(0.0, exponent),
                "source": str(fee_data.get("source") or source),
            }

    rate = _parse_optional_float(_first_present(raw, "takerBaseFee", "taker_base_fee"))
    if rate is not None:
        exponent = _parse_optional_float(_first_present(raw, "feeExponent", "fee_exponent")) or 0.0
        return {"rate": max(0.0, rate), "exponent": max(0.0, exponent), "source": source}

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


CLOB_BASE = "https://clob.polymarket.com"


def _retry_delay(resp: httpx.Response, attempt: int) -> float:
    retry_after = resp.headers.get("retry-after")
    try:
        if retry_after:
            return min(10.0, max(0.5, float(retry_after)))
    except ValueError:
        pass
    return min(10.0, 0.75 * (2 ** attempt))


async def _get_json(client: httpx.AsyncClient, url: str, params: dict | list[tuple[str, str]]) -> dict | list:
    for attempt in range(POLY_RATE_LIMIT_ATTEMPTS):
        if POLY_REQUEST_SPACING_SECONDS > 0:
            await asyncio.sleep(POLY_REQUEST_SPACING_SECONDS)
        try:
            resp = await client.get(url, params=params)
        except (httpx.TimeoutException, httpx.TransportError):
            if attempt == POLY_RATE_LIMIT_ATTEMPTS - 1:
                raise
            await asyncio.sleep(min(10.0, 0.75 * (2 ** attempt)))
            continue
        if resp.status_code not in {429, 500, 502, 503, 504}:
            resp.raise_for_status()
            return resp.json()
        await asyncio.sleep(_retry_delay(resp, attempt))

    resp.raise_for_status()
    return []


async def _fetch_clob_prices(client: httpx.AsyncClient, token_id: str) -> tuple[float, float]:
    """Return (bid, ask) for a single CLOB token. Falls back to (0, 0) on error."""
    try:
        import asyncio as _asyncio
        bid_r, ask_r = await _asyncio.gather(
            client.get(f"{CLOB_BASE}/price", params={"token_id": token_id, "side": "buy"}),
            client.get(f"{CLOB_BASE}/price", params={"token_id": token_id, "side": "sell"}),
        )
        bid = float(bid_r.json().get("price", 0)) if bid_r.status_code == 200 else 0.0
        ask = float(ask_r.json().get("price", 0)) if ask_r.status_code == 200 else 0.0
        return bid, ask
    except Exception:
        return 0.0, 0.0


async def _fetch_clob_fee_info(client: httpx.AsyncClient, condition_id: str) -> dict | None:
    if not condition_id:
        return None
    try:
        resp = await client.get(f"{CLOB_BASE}/clob-markets/{condition_id}")
        if resp.status_code != 200:
            return None
        data = resp.json()
        return _extract_poly_fee_info(data if isinstance(data, dict) else {}, "clob_fd")
    except Exception:
        return None


async def fetch_markets_by_ids(ids: list[str]) -> list[dict]:
    """
    Fetch specific Polymarket markets by numeric ID with real-time CLOB prices.
    The Gamma API prices can be weeks stale; CLOB prices reflect the live order book.
    """
    if not ids:
        return []
    import asyncio as _asyncio

    # Gamma silently truncates large repeated-id queries. Keep requests small,
    # then retry any missing IDs one-by-one so whitelisted rows do not randomly
    # lose Polymarket prices when the list grows.
    unique_ids = []
    for market_id in ids:
        if market_id and market_id not in unique_ids:
            unique_ids.append(market_id)

    async with httpx.AsyncClient(timeout=20.0) as client:
        async def fetch_raw_batch(batch: list[str]) -> list[dict]:
            params = [("id", i) for i in batch]
            data = await _get_json(client, MARKETS_ENDPOINT, params=params)
            return data if isinstance(data, list) else []

        raw_markets: dict[str, dict] = {}
        for i in range(0, len(unique_ids), 10):
            for raw in await fetch_raw_batch(unique_ids[i:i + 10]):
                raw_id = str(raw.get("id", ""))
                if raw_id:
                    raw_markets[raw_id] = raw

        missing_ids = [market_id for market_id in unique_ids if market_id not in raw_markets]
        if missing_ids:
            individual_results = await _asyncio.gather(
                *[fetch_raw_batch([market_id]) for market_id in missing_ids],
                return_exceptions=True,
            )
            for result in individual_results:
                if isinstance(result, Exception):
                    continue
                for raw in result:
                    raw_id = str(raw.get("id", ""))
                    if raw_id:
                        raw_markets[raw_id] = raw

        if not raw_markets:
            return []

        # Step 2: enrich with live CLOB prices concurrently
        async def enrich(raw: dict) -> dict:
            market = _normalize_market(raw)
            import json as _json
            fee_task = _asyncio.create_task(_fetch_clob_fee_info(client, str(market.get("condition_id") or "")))
            raw_token_ids = raw.get("clobTokenIds", [])
            if isinstance(raw_token_ids, str):
                try:
                    token_ids = _json.loads(raw_token_ids)
                except Exception:
                    token_ids = []
            else:
                token_ids = list(raw_token_ids) if raw_token_ids else []

            if len(token_ids) >= 2:
                yes_tok, no_tok = token_ids[0], token_ids[1]
                market["clobTokenIds"] = [str(yes_tok), str(no_tok)]
                market["yes_token_id"] = str(yes_tok)
                market["no_token_id"] = str(no_tok)
                (yes_bid, yes_ask), (no_bid, no_ask) = await _asyncio.gather(
                    _fetch_clob_prices(client, yes_tok),
                    _fetch_clob_prices(client, no_tok),
                )
                if yes_ask > 0:
                    market["yes_bid"] = yes_bid
                    market["yes_ask"] = yes_ask
                    market["best_bid"] = yes_bid
                    market["best_ask"] = yes_ask
                if no_ask > 0:
                    market["no_bid"] = no_bid
                    market["no_ask"] = no_ask
            fee_info = await fee_task
            if fee_info:
                market["poly_fee_info"] = fee_info
                market["poly_fee_source"] = str(fee_info.get("source") or "clob_fd")
            return market

        enriched = await _asyncio.gather(*[enrich(raw_markets[market_id]) for market_id in unique_ids if market_id in raw_markets])
        return list(enriched)


async def fetch_all_markets(
    max_pages: int = 50,
    end_date_min: str | None = None,
    end_date_max: str | None = None,
    volume_min: float | None = None,
    liquidity_min: float | None = None,
) -> list[dict]:
    """
    Fetch active markets from Polymarket with optional server-side filters.
    
    Params:
        end_date_min: ISO8601 string, e.g. "2026-06-01T00:00:00Z"
        end_date_max: ISO8601 string, e.g. "2026-07-01T00:00:00Z"
        volume_min: minimum volume in USD
        liquidity_min: minimum liquidity in USD
    """
    markets_by_id = {}
    page_budget = max(1, int(max_pages or 1))

    async with httpx.AsyncClient(timeout=30.0) as client:
        for order_index, order in enumerate(DISCOVERY_ORDERS):
            if page_budget <= 0:
                break
            remaining_orders = len(DISCOVERY_ORDERS) - order_index
            pages_for_order = min(page_budget, max(1, page_budget // remaining_orders))
            pages_used = 0
            offset = 0
            for _ in range(pages_for_order):
                params: dict = {
                    "limit": MARKET_PAGE_LIMIT,
                    "offset": offset,
                    "active": "true",
                    "closed": "false",
                    "order": order,
                    "ascending": "false",
                }

                if end_date_min:
                    params["end_date_min"] = end_date_min
                if end_date_max:
                    params["end_date_max"] = end_date_max

                try:
                    data = await _get_json(client, MARKETS_ENDPOINT, params=params)
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code == 422 and markets_by_id:
                        break
                    raise
                pages_used += 1
                if not isinstance(data, list):
                    break

                if not data:
                    break

                for raw in data:
                    market = _normalize_market(raw)
                    if _passes_filters(
                        market,
                        end_date_min=end_date_min,
                        end_date_max=end_date_max,
                        volume_min=volume_min,
                        liquidity_min=liquidity_min,
                    ):
                        markets_by_id[market["id"]] = market

                if len(data) < MARKET_PAGE_LIMIT:
                    break

                offset += MARKET_PAGE_LIMIT
            page_budget -= pages_used

    return sorted(markets_by_id.values(), key=lambda m: m["volume"], reverse=True)


async def fetch_market_catalog(max_pages: int = 10_000) -> tuple[list[dict], bool, int]:
    """Crawl every active Gamma market using stable keyset pagination."""
    markets_by_id: dict[str, dict] = {}
    cursor = ""
    pages_used = 0
    complete = False
    async with httpx.AsyncClient(timeout=60.0) as client:
        for _ in range(max_pages):
            data = await _get_json(
                client,
                MARKETS_KEYSET_ENDPOINT,
                params={
                    "limit": MARKET_PAGE_LIMIT,
                    "active": "true",
                    "closed": "false",
                    "ascending": "true",
                    **({"after_cursor": cursor} if cursor else {}),
                },
            )
            pages_used += 1
            if not isinstance(data, dict):
                break
            raw_markets = data.get("markets", [])
            for raw in raw_markets:
                market = _normalize_market(raw)
                if market.get("id"):
                    markets_by_id[market["id"]] = market
            cursor = str(data.get("next_cursor") or "")
            if not cursor:
                complete = True
                break
    return sorted(markets_by_id.values(), key=lambda market: market["volume"], reverse=True), complete, pages_used


async def iter_market_catalog_pages(max_pages: int = 10_000):
    """Yield normalized keyset pages so exhaustive crawls use bounded memory."""
    cursor = ""
    seen_cursors: set[str] = set()
    async with httpx.AsyncClient(timeout=60.0) as client:
        for page_number in range(1, max_pages + 1):
            data = await _get_json(
                client,
                MARKETS_KEYSET_ENDPOINT,
                params={
                    "limit": MARKET_PAGE_LIMIT,
                    "active": "true",
                    "closed": "false",
                    "ascending": "true",
                    **({"after_cursor": cursor} if cursor else {}),
                },
            )
            raw_markets = data.get("markets", []) if isinstance(data, dict) else []
            markets = [_normalize_market(raw) for raw in raw_markets]
            cursor = str(data.get("next_cursor") or "") if isinstance(data, dict) else ""
            yield markets, page_number, not bool(cursor)
            if not cursor:
                return
            if cursor in seen_cursors:
                raise RuntimeError("Polymarket returned a repeated catalog cursor")
            seen_cursors.add(cursor)


async def fetch_balance() -> dict:
    """
    Fetch Polymarket balance.
    Prefer the official SDK so balance auth matches the live trading path, then
    fall back to Gamma portfolio value and legacy static CLOB credentials.
    """
    api_key        = _env("POLYMARKET_CLOB_API_KEY", "POLYMARKET_API_KEY")
    secret         = _env("POLYMARKET_CLOB_SECRET", "POLYMARKET_SECRET")
    passphrase     = _env("POLYMARKET_CLOB_PASSPHRASE", "POLYMARKET_PASSPHRASE")
    wallet         = _env("POLYMARKET_FUNDER_ADDRESS", "POLYMARKET_PROXY")
    private_key    = _env("POLYMARKET_PRIVATE_KEY")
    signature_type = _env("POLYMARKET_SIGNATURE_TYPE") or "0"
    sdk_error      = ""

    if private_key:
        balance = _fetch_balance_with_secure_client(private_key, wallet)
        if "error" not in balance:
            return balance
        sdk_error = str(balance.get("error") or "")

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            # Try Gamma API portfolio for the proxy wallet (no auth needed)
            if wallet:
                gamma_resp = await client.get(
                    "https://gamma-api.polymarket.com/portfolio",
                    params={"address": wallet},
                )
                if gamma_resp.status_code == 200:
                    gdata = gamma_resp.json()
                    if isinstance(gdata, dict):
                        portfolio = float(gdata.get("portfolio_value", gdata.get("value", 0)) or 0)
                        cash      = float(gdata.get("cash", gdata.get("available", portfolio)) or 0)
                        if portfolio > 0:
                            return {
                                "total":     portfolio,
                                "available": cash,
                                "reserved":  max(0.0, portfolio - cash),
                            }

            if not api_key or not secret or not passphrase:
                return {"error": sdk_error or "Polymarket private key or CLOB credentials not configured"}

            # Fall back to CLOB balance-allowance (returns on-chain USDC at EOA)
            path = "/balance-allowance"
            headers = _build_auth_headers("GET", path)
            if not headers:
                detail = "Auth signing failed (check POLYMARKET_SECRET format)"
                return {"error": f"{detail}; SDK balance failed first: {sdk_error}" if sdk_error else detail}

            resp = await client.get(
                f"https://clob.polymarket.com{path}",
                headers=headers,
                params={"asset_type": "COLLATERAL", "signature_type": signature_type},
            )
            if resp.status_code == 200:
                data  = resp.json()
                # Balance is raw USDC units (6 decimals); proxy wallet balance
                # is held internally by Polymarket and will show as 0 here.
                total = float(data.get("balance", 0) or 0) / 1_000_000
                return {
                    "total":     total,
                    "available": total,
                    "reserved":  0.0,
                    "note":      "On-chain USDC only. Portfolio value visible on Polymarket website.",
                }
            if resp.status_code == 401:
                detail = "Static CLOB auth failed - check CLOB credentials in .env"
                return {"error": f"{detail}; SDK balance failed first: {sdk_error}" if sdk_error else detail}
                return {"error": "CLOB auth failed — check credentials in .env"}
            return {"error": f"HTTP {resp.status_code}: {resp.text[:80]}"}
    except Exception as e:
        return {"error": str(e)}


def _signature_type_candidates(configured: str) -> list[int]:
    candidates = []
    for raw in (configured, "2", "1", "0", "3"):
        try:
            value = int(raw)
        except (TypeError, ValueError):
            continue
        if value not in candidates:
            candidates.append(value)
    return candidates


def _fetch_balance_with_secure_client(private_key: str, funder: str) -> dict:
    """Use the official Polymarket SDK to derive API creds from the signer key."""
    try:
        from polymarket import SecureClient
    except Exception:
        return {"error": "polymarket-client not installed"}

    try:
        with SecureClient.create(private_key=private_key, wallet=funder or None) as client:
            data = client.get_balance_allowance(asset_type="COLLATERAL")
        total = float(getattr(data, "balance", 0) or 0) / 1_000_000
        return {
            "total": total,
            "available": total,
            "reserved": 0.0,
            "source": "polymarket_sdk",
        }
    except Exception as e:
        return {"error": f"SDK balance failed: {str(e)[:160]}"}
