import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any


PROJECT_ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
DATA_DIR = os.path.join(PROJECT_ROOT, "data")
DEFAULT_DB_PATH = os.path.join(DATA_DIR, "arbitroly.sqlite3")
LEGACY_DB_PATH = os.path.join(DATA_DIR, "thanos.sqlite3")
DB_PATH = (
    os.getenv("ARBITROLY_DB_PATH")
    or os.getenv("THANOS_DB_PATH")
    or (LEGACY_DB_PATH if os.path.exists(LEGACY_DB_PATH) else DEFAULT_DB_PATH)
)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


DEFAULT_BOT_SETTINGS: dict[str, Any] = {
    "mode": "off",
    "scan_interval_seconds": 5,
    "event_driven": True,
    "open_enabled": True,
    "close_enabled": True,
    "min_net_edge": 0.05,
    "max_leg_slippage": 0.01,
    "fixed_trade_dollars": 100.0,
    "max_total_capital": 1000.0,
    "max_open_positions": 3,
    "min_hours_to_close": 24.0,
    "poly_fee": 0.02,
    "kalshi_fee": 0.07,
    "take_profit_enabled": True,
    "take_profit_pct": 2.0,
    "stop_loss_enabled": False,
    "stop_loss_pct": -10.0,
    "spread_multiple_close_enabled": False,
    "spread_multiple_close": 2.0,
    "close_before_close_enabled": False,
    "close_before_close_hours": 6.0,
    "edge_reversion_enabled": True,
    "close_edge_below_pct": 0.0,
    "min_close_profit_pct": 0.0,
    "max_daily_loss": 100.0,
    "max_daily_trades": 20,
    "max_consecutive_failures": 3,
    "stop_on_api_error": True,
    "market_data_max_age_ms": 1000,
    "execution_max_book_skew_ms": 250,
    "execution_exact_book_fallback": True,
    "execution_latency_warn_ms": 400,
    "dynamic_minimum_sizing": True,
    "balance_cache_seconds": 5,
    "execution_strategy": "sequential",
    "settlement_reconciliation_enabled": _env_bool("SETTLEMENT_RECONCILIATION_ENABLED", True),
    "settlement_reconciliation_interval_seconds": _env_int("SETTLEMENT_RECONCILIATION_INTERVAL_SECONDS", 300),
    "require_execution_smoke_test": _env_bool("REQUIRE_EXECUTION_SMOKE_TEST", True),
    "block_live_trading_on_one_sided": _env_bool("BLOCK_LIVE_TRADING_ON_ONE_SIDED", False),
    "telegram_enabled": False,
    "telegram_bot_token": "",
    "telegram_chat_id": "",
    "notify_bot_status": True,
    "notify_trade_opened": True,
    "notify_trade_closed": True,
    "notify_trade_failed": True,
    "notify_circuit_breaker": True,
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Store:
    def __init__(self, db_path: str = DB_PATH):
        self.db_path = db_path
        self._lock = threading.RLock()
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init()

    def _init(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS whitelisted_pairs (
                    id TEXT PRIMARY KEY,
                    poly_id TEXT NOT NULL,
                    poly_title TEXT NOT NULL,
                    kalshi_id TEXT NOT NULL,
                    kalshi_title TEXT NOT NULL,
                    yes_mapping TEXT NOT NULL DEFAULT 'kalshi_yes',
                    added_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS positions (
                    id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    added_at TEXT NOT NULL,
                    closed_at TEXT,
                    payload_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS live_pair_claims (
                    pair_key TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS execution_orders (
                    intent_id TEXT PRIMARY KEY,
                    venue TEXT NOT NULL,
                    market_id TEXT NOT NULL,
                    token_id TEXT NOT NULL DEFAULT '',
                    side TEXT NOT NULL,
                    order_type TEXT NOT NULL,
                    requested_size TEXT NOT NULL,
                    limit_price TEXT NOT NULL,
                    state TEXT NOT NULL,
                    order_id TEXT NOT NULL DEFAULT '',
                    matched_size TEXT NOT NULL DEFAULT '0',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    details_json TEXT NOT NULL DEFAULT '{}'
                );

                CREATE INDEX IF NOT EXISTS idx_execution_orders_state
                ON execution_orders(venue, state, updated_at);

                CREATE TABLE IF NOT EXISTS bot_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    level TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    message TEXT NOT NULL,
                    data_json TEXT NOT NULL DEFAULT '{}'
                );

                CREATE TABLE IF NOT EXISTS bot_state (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS ai_pair_reviews (
                    pair_key TEXT PRIMARY KEY,
                    poly_id TEXT NOT NULL,
                    kalshi_id TEXT NOT NULL,
                    rules_hash TEXT NOT NULL,
                    status TEXT NOT NULL,
                    review_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS proposed_market_pairs (
                    pair_key TEXT PRIMARY KEY,
                    poly_id TEXT NOT NULL,
                    kalshi_id TEXT NOT NULL,
                    state TEXT NOT NULL,
                    candidate_score REAL NOT NULL DEFAULT 0,
                    confidence REAL NOT NULL DEFAULT 0,
                    rules_hash TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    processed_at TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_proposed_market_pairs_state
                ON proposed_market_pairs(state, confidence DESC, updated_at DESC);

                CREATE TABLE IF NOT EXISTS pnl_ledger (
                    id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    venue TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    amount REAL NOT NULL DEFAULT 0,
                    currency TEXT NOT NULL DEFAULT 'USD',
                    position_id TEXT,
                    market_id TEXT,
                    condition_id TEXT,
                    ref_id TEXT,
                    data_json TEXT NOT NULL DEFAULT '{}'
                );

                CREATE UNIQUE INDEX IF NOT EXISTS idx_pnl_ledger_ref
                ON pnl_ledger(ref_id)
                WHERE ref_id IS NOT NULL AND ref_id != '';

                CREATE TABLE IF NOT EXISTS market_catalog (
                    venue TEXT NOT NULL,
                    market_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    crawl_id TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1,
                    title TEXT NOT NULL DEFAULT '',
                    event_title TEXT NOT NULL DEFAULT '',
                    category TEXT NOT NULL DEFAULT '',
                    end_date TEXT NOT NULL DEFAULT '',
                    volume REAL NOT NULL DEFAULT 0,
                    liquidity REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY (venue, market_id)
                );

                CREATE INDEX IF NOT EXISTS idx_market_catalog_active
                ON market_catalog(venue, active, last_seen_at);

                CREATE INDEX IF NOT EXISTS idx_market_catalog_filters
                ON market_catalog(venue, active, end_date, volume, liquidity);

                CREATE TABLE IF NOT EXISTS market_catalog_staging (
                    venue TEXT NOT NULL,
                    crawl_id TEXT NOT NULL,
                    market_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    event_title TEXT NOT NULL DEFAULT '',
                    subtitle TEXT NOT NULL DEFAULT '',
                    category TEXT NOT NULL DEFAULT '',
                    series_ticker TEXT NOT NULL DEFAULT '',
                    end_date TEXT NOT NULL DEFAULT '',
                    volume REAL NOT NULL DEFAULT 0,
                    liquidity REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY (venue, crawl_id, market_id)
                );

                CREATE TABLE IF NOT EXISTS market_catalog_crawls (
                    crawl_id TEXT PRIMARY KEY,
                    venue TEXT NOT NULL,
                    status TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    pages INTEGER NOT NULL DEFAULT 0,
                    raw_count INTEGER NOT NULL DEFAULT 0,
                    accepted_count INTEGER NOT NULL DEFAULT 0,
                    duplicate_count INTEGER NOT NULL DEFAULT 0,
                    invalid_count INTEGER NOT NULL DEFAULT 0,
                    error TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_market_catalog_crawls_venue
                ON market_catalog_crawls(venue, started_at DESC);
                """
            )
            columns = {
                row["name"]
                for row in self._conn.execute("PRAGMA table_info(whitelisted_pairs)").fetchall()
            }
            if "yes_mapping" not in columns:
                self._conn.execute(
                    "ALTER TABLE whitelisted_pairs ADD COLUMN yes_mapping TEXT NOT NULL DEFAULT 'kalshi_yes'"
                )
            catalog_columns = {
                row["name"]
                for row in self._conn.execute("PRAGMA table_info(market_catalog)").fetchall()
            }
            for name, definition in (
                ("title", "TEXT NOT NULL DEFAULT ''"),
                ("event_title", "TEXT NOT NULL DEFAULT ''"),
                ("category", "TEXT NOT NULL DEFAULT ''"),
                ("end_date", "TEXT NOT NULL DEFAULT ''"),
                ("volume", "REAL NOT NULL DEFAULT 0"),
                ("liquidity", "REAL NOT NULL DEFAULT 0"),
            ):
                if name not in catalog_columns:
                    self._conn.execute(f"ALTER TABLE market_catalog ADD COLUMN {name} {definition}")
            self._backfill_whitelist_yes_mapping()
            self._conn.commit()

    def recover_abandoned_market_catalog_crawls(self) -> None:
        """Called only by the primary crawler so read-only workers cannot disrupt it."""
        with self._lock:
            self._conn.execute(
                """UPDATE market_catalog_crawls
                   SET status = 'failed', finished_at = ?, error = 'backend restarted during crawl'
                   WHERE status = 'running'""",
                (utc_now(),),
            )
            self._conn.execute("DELETE FROM market_catalog_staging")
            self._conn.commit()

    def start_market_catalog_crawl(self, venue: str, crawl_id: str) -> None:
        now = utc_now()
        with self._lock:
            self._conn.execute(
                "INSERT INTO market_catalog_crawls (crawl_id, venue, status, started_at) VALUES (?, ?, 'running', ?)",
                (crawl_id, venue, now),
            )
            self._conn.execute("DELETE FROM market_catalog_staging WHERE venue = ?", (venue,))
            self._conn.commit()

    def upsert_market_catalog(self, venue: str, markets: list[dict[str, Any]], crawl_id: str) -> int:
        rows = []
        for market in markets:
            market_id = str(market.get("id") or "")
            if market_id:
                rows.append((
                    venue, crawl_id, market_id, json.dumps(market),
                    str(market.get("title") or ""), str(market.get("event_title") or ""),
                    str(market.get("subtitle") or ""), str(market.get("category") or ""),
                    str(market.get("series_ticker") or ""), str(market.get("end_date") or ""),
                    float(market.get("volume") or 0), float(market.get("liquidity") or 0),
                ))
        with self._lock:
            self._conn.executemany(
                """
                INSERT INTO market_catalog_staging
                    (venue, crawl_id, market_id, payload_json, title, event_title, subtitle,
                     category, series_ticker, end_date, volume, liquidity)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(venue, crawl_id, market_id) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    title = excluded.title,
                    event_title = excluded.event_title,
                    subtitle = excluded.subtitle,
                    category = excluded.category,
                    series_ticker = excluded.series_ticker,
                    end_date = excluded.end_date,
                    volume = excluded.volume,
                    liquidity = excluded.liquidity
                """,
                rows,
            )
            self._conn.commit()
        return len(rows)

    def update_market_catalog_crawl(self, crawl_id: str, **metrics: Any) -> None:
        allowed = {"pages", "raw_count", "accepted_count", "duplicate_count", "invalid_count"}
        values = {key: value for key, value in metrics.items() if key in allowed}
        if not values:
            return
        assignments = ", ".join(f"{key} = ?" for key in values)
        with self._lock:
            self._conn.execute(
                f"UPDATE market_catalog_crawls SET {assignments} WHERE crawl_id = ?",
                (*values.values(), crawl_id),
            )
            self._conn.commit()

    def finish_market_catalog_crawl(self, venue: str, crawl_id: str) -> None:
        """Atomically activate a successfully completed exhaustive crawl."""
        now = utc_now()
        with self._lock:
            self._conn.execute("BEGIN")
            self._conn.execute("UPDATE market_catalog SET active = 0 WHERE venue = ?", (venue,))
            self._conn.execute(
                """
                INSERT INTO market_catalog
                    (venue, market_id, payload_json, first_seen_at, last_seen_at, crawl_id, active,
                     title, event_title, category, end_date, volume, liquidity)
                SELECT venue, market_id, payload_json, ?, ?, crawl_id, 1,
                       title, event_title, category, end_date, volume, liquidity
                FROM market_catalog_staging WHERE venue = ? AND crawl_id = ?
                ON CONFLICT(venue, market_id) DO UPDATE SET
                    payload_json = excluded.payload_json, last_seen_at = excluded.last_seen_at,
                    crawl_id = excluded.crawl_id, active = 1, title = excluded.title,
                    event_title = excluded.event_title, category = excluded.category,
                    end_date = excluded.end_date, volume = excluded.volume, liquidity = excluded.liquidity
                """,
                (now, now, venue, crawl_id),
            )
            self._conn.execute(
                "UPDATE market_catalog_crawls SET status = 'succeeded', finished_at = ?, error = NULL WHERE crawl_id = ?",
                (now, crawl_id),
            )
            self._conn.execute("DELETE FROM market_catalog_staging WHERE venue = ? AND crawl_id = ?", (venue, crawl_id))
            self._conn.commit()

    def fail_market_catalog_crawl(self, venue: str, crawl_id: str, error: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE market_catalog_crawls SET status = 'failed', finished_at = ?, error = ? WHERE crawl_id = ?",
                (utc_now(), error, crawl_id),
            )
            self._conn.execute("DELETE FROM market_catalog_staging WHERE venue = ? AND crawl_id = ?", (venue, crawl_id))
            self._conn.commit()

    def latest_market_catalog_crawl(self, venue: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM market_catalog_crawls WHERE venue = ? ORDER BY started_at DESC LIMIT 1", (venue,)
            ).fetchone()
        return dict(row) if row else None

    def search_market_catalog(
        self, venue: str, *, search: str = "", end_date_min: str = "", end_date_max: str = "",
        volume_min: float = 0, liquidity_min: float = 0, limit: int = 50_000, offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        clauses = ["venue = ?", "active = 1"]
        params: list[Any] = [venue]
        if end_date_min:
            clauses.append("end_date != '' AND substr(end_date, 1, 10) >= ?")
            params.append(end_date_min[:10])
        if end_date_max:
            clauses.append("end_date != '' AND substr(end_date, 1, 10) <= ?")
            params.append(end_date_max[:10])
        if volume_min > 0:
            clauses.append("volume >= ?")
            params.append(volume_min)
        if liquidity_min > 0:
            clauses.append("liquidity >= ?")
            params.append(liquidity_min)
        if search.strip():
            needle = f"%{search.strip().casefold()}%"
            clauses.append("(lower(title) LIKE ? OR lower(event_title) LIKE ? OR lower(category) LIKE ? OR lower(market_id) LIKE ? OR lower(payload_json) LIKE ?)")
            params.extend([needle] * 5)
        where = " AND ".join(clauses)
        with self._lock:
            total = int(self._conn.execute(f"SELECT COUNT(*) FROM market_catalog WHERE {where}", params).fetchone()[0])
            rows = self._conn.execute(
                f"SELECT payload_json FROM market_catalog WHERE {where} ORDER BY volume DESC LIMIT ? OFFSET ?",
                (*params, max(1, limit), max(0, offset)),
            ).fetchall()
        markets = []
        for row in rows:
            try:
                markets.append(json.loads(row["payload_json"]))
            except json.JSONDecodeError:
                continue
        return markets, total

    def list_market_catalog(self, venue: str, *, active_only: bool = True, limit: int = 5000) -> list[dict[str, Any]]:
        query = "SELECT payload_json FROM market_catalog WHERE venue = ?"
        if active_only:
            query += " AND active = 1"
        query += " ORDER BY volume DESC LIMIT ?"
        with self._lock:
            rows = self._conn.execute(query, (venue, max(1, limit))).fetchall()
        markets = []
        for row in rows:
            try:
                markets.append(json.loads(row["payload_json"]))
            except json.JSONDecodeError:
                continue
        return markets

    def market_catalog_count(self, venue: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS count FROM market_catalog WHERE venue = ? AND active = 1",
                (venue,),
            ).fetchone()
        return int(row["count"] if row else 0)

    def _backfill_whitelist_yes_mapping(self) -> None:
        rows = self._conn.execute("SELECT pair_key, review_json FROM ai_pair_reviews").fetchall()
        for row in rows:
            try:
                review = json.loads(row["review_json"])
            except json.JSONDecodeError:
                continue
            yes_mapping = review.get("yesMapping") or review.get("yes_mapping")
            if yes_mapping != "kalshi_no":
                continue
            self._conn.execute(
                """
                UPDATE whitelisted_pairs
                SET yes_mapping = 'kalshi_no'
                WHERE id = ? AND yes_mapping = 'kalshi_yes'
                """,
                (row["pair_key"],),
            )

    def get_json(self, table: str, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._conn.execute(f"SELECT value_json FROM {table} WHERE key = ?", (key,)).fetchone()
            if not row:
                return default
            try:
                return json.loads(row["value_json"])
            except json.JSONDecodeError:
                return default

    def set_json(self, table: str, key: str, value: Any) -> None:
        now = utc_now()
        with self._lock:
            self._conn.execute(
                f"""
                INSERT INTO {table} (key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_at = excluded.updated_at
                """,
                (key, json.dumps(value), now),
            )
            self._conn.commit()

    def get_bot_settings(self) -> dict[str, Any]:
        saved = self.get_json("app_settings", "bot_settings", {}) or {}
        return {**DEFAULT_BOT_SETTINGS, **saved}

    def update_bot_settings(self, updates: dict[str, Any]) -> dict[str, Any]:
        current = self.get_bot_settings()
        for key, value in updates.items():
            if key not in DEFAULT_BOT_SETTINGS:
                continue
            if key == "telegram_bot_token" and value == "":
                continue
            current[key] = value
        self.set_json("app_settings", "bot_settings", current)
        return current

    def set_bot_mode(self, mode: str) -> dict[str, Any]:
        return self.update_bot_settings({"mode": mode})

    def list_whitelisted_pairs(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, poly_id, poly_title, kalshi_id, kalshi_title, yes_mapping, added_at
                FROM whitelisted_pairs
                ORDER BY added_at DESC
                """
            ).fetchall()
        return [self._pair_from_row(row) for row in rows]

    def upsert_whitelisted_pair(self, pair: dict[str, Any]) -> dict[str, Any]:
        now = utc_now()
        pair_id = pair.get("id") or f"{pair['polyId']}::{pair['kalshiId']}"
        added_at = pair.get("addedAt") or now
        yes_mapping = "kalshi_no" if pair.get("yesMapping") == "kalshi_no" or pair.get("yes_mapping") == "kalshi_no" else "kalshi_yes"
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO whitelisted_pairs
                    (id, poly_id, poly_title, kalshi_id, kalshi_title, yes_mapping, added_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    poly_title = excluded.poly_title,
                    kalshi_title = excluded.kalshi_title,
                    yes_mapping = excluded.yes_mapping
                """,
                (
                    pair_id,
                    pair["polyId"],
                    pair["polyTitle"],
                    pair["kalshiId"],
                    pair["kalshiTitle"],
                    yes_mapping,
                    added_at,
                ),
            )
            self._conn.commit()
        return {
            "id": pair_id,
            "polyId": pair["polyId"],
            "polyTitle": pair["polyTitle"],
            "kalshiId": pair["kalshiId"],
            "kalshiTitle": pair["kalshiTitle"],
            "yesMapping": yes_mapping,
            "addedAt": added_at,
        }

    def import_whitelisted_pairs(self, pairs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for pair in pairs:
            if all(pair.get(k) for k in ("polyId", "polyTitle", "kalshiId", "kalshiTitle")):
                self.upsert_whitelisted_pair(pair)
        return self.list_whitelisted_pairs()

    def delete_whitelisted_pair(self, pair_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM whitelisted_pairs WHERE id = ?", (pair_id,))
            self._conn.commit()

    def delete_whitelisted_pairs(self, pair_ids: list[str]) -> int:
        ids = [str(pair_id) for pair_id in pair_ids if pair_id]
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        with self._lock:
            cur = self._conn.execute(
                f"DELETE FROM whitelisted_pairs WHERE id IN ({placeholders})",
                ids,
            )
            self._conn.commit()
        return int(cur.rowcount or 0)

    def list_positions(self, status: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT payload_json FROM positions"
        params: tuple[Any, ...] = ()
        if status:
            query += " WHERE status = ?"
            params = (status,)
        query += " ORDER BY added_at DESC"
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        positions = []
        for row in rows:
            try:
                positions.append(json.loads(row["payload_json"]))
            except json.JSONDecodeError:
                continue
        return positions

    def get_position(self, position_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json FROM positions WHERE id = ?",
                (position_id,),
            ).fetchone()
        if not row:
            return None
        try:
            return json.loads(row["payload_json"])
        except json.JSONDecodeError:
            return None

    def upsert_position(self, position: dict[str, Any]) -> dict[str, Any]:
        now = utc_now()
        pos = dict(position)
        pos.setdefault("id", os.urandom(16).hex())
        pos.setdefault("addedAt", now)
        pos.setdefault("status", "open")
        status = pos.get("status", "open")
        closed_at = pos.get("closedAt")
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO positions (id, status, added_at, closed_at, payload_json)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    status = excluded.status,
                    closed_at = excluded.closed_at,
                    payload_json = excluded.payload_json
                """,
                (pos["id"], status, pos["addedAt"], closed_at, json.dumps(pos)),
            )
            self._conn.commit()
        if self._is_live_open_position(pos):
            self._ensure_live_pair_claim(pos["polyId"], pos["kalshiId"], pos["id"])
        elif pos.get("polyId") and pos.get("kalshiId"):
            self._release_live_pair_if_unblocked(pos["polyId"], pos["kalshiId"])
        return pos

    def import_positions(self, positions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for position in positions:
            if position.get("id"):
                self.upsert_position(position)
        return self.list_positions()

    def delete_position(self, position_id: str) -> None:
        with self._lock:
            row = self._conn.execute("SELECT payload_json FROM positions WHERE id = ?", (position_id,)).fetchone()
            self._conn.execute("DELETE FROM positions WHERE id = ?", (position_id,))
            self._conn.commit()
        if row:
            try:
                pos = json.loads(row["payload_json"])
            except json.JSONDecodeError:
                pos = {}
            if pos.get("polyId") and pos.get("kalshiId"):
                self._release_live_pair_if_unblocked(pos["polyId"], pos["kalshiId"])

    def close_position(
        self,
        position_id: str,
        realized_pnl: float,
        close_reason: str = "",
        closed_at: str | None = None,
    ) -> dict[str, Any] | None:
        closed_at = closed_at or utc_now()
        positions = self.list_positions()
        for pos in positions:
            if pos.get("id") != position_id:
                continue
            pos["status"] = "closed"
            pos["closedAt"] = closed_at
            pos["realizedPnl"] = realized_pnl
            if close_reason:
                pos["closeReason"] = close_reason
            return self.upsert_position(pos)
        return None

    def upsert_ledger_entry(self, entry: dict[str, Any]) -> dict[str, Any]:
        now = utc_now()
        payload = dict(entry)
        ref_id = str(payload.get("refId") or payload.get("ref_id") or "")
        with self._lock:
            existing = None
            if ref_id:
                existing = self._conn.execute(
                    "SELECT id, created_at, data_json FROM pnl_ledger WHERE ref_id = ?",
                    (ref_id,),
                ).fetchone()
            entry_id = (
                (str(existing["id"]) if existing else "")
                or str(payload.get("id") or "")
                or os.urandom(16).hex()
            )
            created_at = (
                str(payload.get("createdAt") or payload.get("created_at") or "")
                or (str(existing["created_at"]) if existing else "")
                or now
            )
            data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
            if existing:
                try:
                    previous = json.loads(existing["data_json"])
                except json.JSONDecodeError:
                    previous = {}
                data = {**previous, **data}

            row_values = (
                entry_id,
                created_at,
                now,
                str(payload.get("venue") or ""),
                str(payload.get("eventType") or payload.get("event_type") or ""),
                str(payload.get("status") or "recorded"),
                float(payload.get("amount") or 0),
                str(payload.get("currency") or "USD"),
                str(payload.get("positionId") or payload.get("position_id") or "") or None,
                str(payload.get("marketId") or payload.get("market_id") or "") or None,
                str(payload.get("conditionId") or payload.get("condition_id") or "") or None,
                ref_id or None,
                json.dumps(data),
            )
            self._conn.execute(
                """
                INSERT INTO pnl_ledger
                    (id, created_at, updated_at, venue, event_type, status, amount, currency,
                     position_id, market_id, condition_id, ref_id, data_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    updated_at = excluded.updated_at,
                    venue = excluded.venue,
                    event_type = excluded.event_type,
                    status = excluded.status,
                    amount = excluded.amount,
                    currency = excluded.currency,
                    position_id = excluded.position_id,
                    market_id = excluded.market_id,
                    condition_id = excluded.condition_id,
                    ref_id = excluded.ref_id,
                    data_json = excluded.data_json
                """,
                row_values,
            )
            self._conn.commit()
        return self.get_ledger_entry(entry_id) or {}

    def get_ledger_entry(self, entry_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT id, created_at, updated_at, venue, event_type, status, amount,
                       currency, position_id, market_id, condition_id, ref_id, data_json
                FROM pnl_ledger
                WHERE id = ?
                """,
                (entry_id,),
            ).fetchone()
        return self._ledger_from_row(row) if row else None

    def get_ledger_by_ref(self, ref_id: str) -> dict[str, Any] | None:
        if not ref_id:
            return None
        with self._lock:
            row = self._conn.execute(
                """
                SELECT id, created_at, updated_at, venue, event_type, status, amount,
                       currency, position_id, market_id, condition_id, ref_id, data_json
                FROM pnl_ledger
                WHERE ref_id = ?
                """,
                (ref_id,),
            ).fetchone()
        return self._ledger_from_row(row) if row else None

    def list_ledger_entries(
        self,
        *,
        event_type: str | None = None,
        status: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        query = """
            SELECT id, created_at, updated_at, venue, event_type, status, amount,
                   currency, position_id, market_id, condition_id, ref_id, data_json
            FROM pnl_ledger
            WHERE 1 = 1
        """
        params: list[Any] = []
        if event_type:
            query += " AND event_type = ?"
            params.append(event_type)
        if status:
            query += " AND status = ?"
            params.append(status)
        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [self._ledger_from_row(row) for row in rows]

    def try_claim_live_pair(self, poly_id: str, kalshi_id: str, owner_id: str | None = None) -> tuple[bool, str, str]:
        pair_key = self._live_pair_key(poly_id, kalshi_id)
        owner_id = owner_id or os.urandom(16).hex()
        now = utc_now()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if self._open_live_pair_exists_unlocked(poly_id, kalshi_id):
                    self._conn.rollback()
                    return False, "already_open", owner_id
                cur = self._conn.execute(
                    """
                    INSERT INTO live_pair_claims (pair_key, owner_id, created_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(pair_key) DO NOTHING
                    """,
                    (pair_key, owner_id, now),
                )
                if cur.rowcount == 0:
                    self._conn.rollback()
                    return False, "claimed_by_another_process", owner_id
                self._conn.commit()
                return True, "claimed", owner_id
            except Exception:
                self._conn.rollback()
                raise

    def create_execution_order(self, order: dict[str, Any]) -> dict[str, Any]:
        now = utc_now()
        payload = dict(order)
        intent_id = str(payload.get("intentId") or payload.get("intent_id") or os.urandom(16).hex())
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO execution_orders
                    (intent_id, venue, market_id, token_id, side, order_type,
                     requested_size, limit_price, state, order_id, matched_size,
                     created_at, updated_at, details_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    intent_id, str(payload.get("venue") or ""), str(payload.get("marketId") or ""),
                    str(payload.get("tokenId") or ""), str(payload.get("side") or ""),
                    str(payload.get("orderType") or ""), str(payload.get("requestedSize") or "0"),
                    str(payload.get("limitPrice") or "0"), str(payload.get("state") or "created"),
                    str(payload.get("orderId") or ""), str(payload.get("matchedSize") or "0"),
                    now, now, json.dumps(payload.get("details") or {}),
                ),
            )
            self._conn.commit()
        return self.get_execution_order(intent_id) or {}

    def update_execution_order(self, intent_id: str, **updates: Any) -> dict[str, Any] | None:
        current = self.get_execution_order(intent_id)
        if not current:
            return None
        merged_details = {**(current.get("details") or {}), **(updates.pop("details", {}) or {})}
        values = {
            "state": updates.get("state", current["state"]),
            "order_id": updates.get("order_id", updates.get("orderId", current["orderId"])),
            "matched_size": str(updates.get("matched_size", updates.get("matchedSize", current["matchedSize"]))),
        }
        with self._lock:
            self._conn.execute(
                """
                UPDATE execution_orders SET state = ?, order_id = ?, matched_size = ?,
                    updated_at = ?, details_json = ? WHERE intent_id = ?
                """,
                (values["state"], values["order_id"], values["matched_size"], utc_now(), json.dumps(merged_details), intent_id),
            )
            self._conn.commit()
        return self.get_execution_order(intent_id)

    def get_execution_order(self, intent_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM execution_orders WHERE intent_id = ?", (intent_id,)).fetchone()
        return self._execution_order_from_row(row) if row else None

    def list_pending_execution_orders(self, venue: str | None = None) -> list[dict[str, Any]]:
        terminal = ("matched", "cancelled", "rejected", "failed")
        placeholders = ",".join("?" for _ in terminal)
        query = f"SELECT * FROM execution_orders WHERE state NOT IN ({placeholders})"
        params: list[Any] = list(terminal)
        if venue:
            query += " AND venue = ?"
            params.append(venue)
        query += " ORDER BY created_at"
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [self._execution_order_from_row(row) for row in rows]

    def release_live_pair_claim(self, poly_id: str, kalshi_id: str, owner_id: str | None = None) -> None:
        pair_key = self._live_pair_key(poly_id, kalshi_id)
        with self._lock:
            if owner_id:
                self._conn.execute(
                    "DELETE FROM live_pair_claims WHERE pair_key = ? AND owner_id = ?",
                    (pair_key, owner_id),
                )
            else:
                self._conn.execute("DELETE FROM live_pair_claims WHERE pair_key = ?", (pair_key,))
            self._conn.commit()

    def _ensure_live_pair_claim(self, poly_id: str, kalshi_id: str, owner_id: str) -> None:
        pair_key = self._live_pair_key(poly_id, kalshi_id)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO live_pair_claims (pair_key, owner_id, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(pair_key) DO NOTHING
                """,
                (pair_key, owner_id, utc_now()),
            )
            self._conn.commit()

    def _release_live_pair_if_unblocked(self, poly_id: str, kalshi_id: str) -> None:
        with self._lock:
            if self._open_live_pair_exists_unlocked(poly_id, kalshi_id):
                return
            self._conn.execute("DELETE FROM live_pair_claims WHERE pair_key = ?", (self._live_pair_key(poly_id, kalshi_id),))
            self._conn.commit()

    def _open_live_pair_exists_unlocked(self, poly_id: str, kalshi_id: str) -> bool:
        rows = self._conn.execute("SELECT payload_json FROM positions WHERE status = 'open'").fetchall()
        for row in rows:
            try:
                pos = json.loads(row["payload_json"])
            except json.JSONDecodeError:
                continue
            if self._is_live_open_position(pos) and self._position_matches_pair(pos, poly_id, kalshi_id):
                return True
        return False

    @staticmethod
    def _live_pair_key(poly_id: str, kalshi_id: str) -> str:
        return f"{poly_id}::{kalshi_id}"

    @staticmethod
    def _is_live_open_position(position: dict[str, Any]) -> bool:
        return position.get("status") == "open" and position.get("executionMode") != "paper"

    @staticmethod
    def _position_matches_pair(position: dict[str, Any], poly_id: str, kalshi_id: str) -> bool:
        return str(position.get("polyId")) == str(poly_id) and str(position.get("kalshiId")) == str(kalshi_id)

    def log(self, level: str, event_type: str, message: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        created_at = utc_now()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO bot_logs (created_at, level, event_type, message, data_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (created_at, level, event_type, message, json.dumps(data or {})),
            )
            self._conn.commit()
            log_id = cur.lastrowid
        return {
            "id": log_id,
            "createdAt": created_at,
            "level": level,
            "eventType": event_type,
            "message": message,
            "data": data or {},
        }

    def recent_logs(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, created_at, level, event_type, message, data_json
                FROM bot_logs
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [self._log_from_row(row) for row in rows]

    def list_logs(self, event_type: str | None = None, limit: int = 1000) -> list[dict[str, Any]]:
        query = """
            SELECT id, created_at, level, event_type, message, data_json
            FROM bot_logs
        """
        params: list[Any] = []
        if event_type:
            query += " WHERE event_type = ?"
            params.append(event_type)
        query += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [self._log_from_row(row) for row in rows]

    def daily_trade_count(self) -> int:
        today = datetime.now(timezone.utc).date().isoformat()
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS count
                FROM bot_logs
                WHERE substr(created_at, 1, 10) = ?
                  AND event_type IN ('trade_opened', 'trade_closed', 'paper_trade_opened', 'paper_trade_closed')
                """,
                (today,),
            ).fetchone()
        return int(row["count"] or 0)

    def daily_realized_pnl(self) -> float:
        total = self._daily_ledger_realized_pnl()
        ledger_position_ids = self._ledger_realized_position_ids()
        today = datetime.now(timezone.utc).date().isoformat()
        for position in self.list_positions():
            if str(position.get("id") or "") in ledger_position_ids:
                continue
            closed_at = str(position.get("closedAt") or "")
            if closed_at.startswith(today):
                try:
                    total += float(position.get("realizedPnl") or 0)
                except (TypeError, ValueError):
                    continue
        return total

    def _daily_ledger_realized_pnl(self) -> float:
        today = datetime.now(timezone.utc).date().isoformat()
        with self._lock:
            row = self._conn.execute(
                """
                SELECT COALESCE(SUM(amount), 0) AS total
                FROM pnl_ledger
                WHERE substr(created_at, 1, 10) = ?
                  AND event_type = 'position_realized'
                  AND status IN ('settled', 'confirmed')
                """,
                (today,),
            ).fetchone()
        return float(row["total"] or 0)

    def _ledger_realized_position_ids(self) -> set[str]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT DISTINCT position_id
                FROM pnl_ledger
                WHERE event_type = 'position_realized'
                  AND status IN ('settled', 'confirmed')
                  AND position_id IS NOT NULL
                  AND position_id != ''
                """
            ).fetchall()
        return {str(row["position_id"]) for row in rows}

    def get_state(self, key: str, default: Any = None) -> Any:
        return self.get_json("bot_state", key, default)

    def set_state(self, key: str, value: Any) -> None:
        self.set_json("bot_state", key, value)

    def get_ai_pair_review(self, pair_key: str, rules_hash: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT review_json
                FROM ai_pair_reviews
                WHERE pair_key = ? AND rules_hash = ?
                """,
                (pair_key, rules_hash),
            ).fetchone()
        if not row:
            return None
        try:
            return json.loads(row["review_json"])
        except json.JSONDecodeError:
            return None

    def upsert_ai_pair_review(
        self,
        pair_key: str,
        poly_id: str,
        kalshi_id: str,
        rules_hash: str,
        status: str,
        review: dict[str, Any],
    ) -> dict[str, Any]:
        now = utc_now()
        existing = self.get_ai_pair_review(pair_key, rules_hash)
        created_at = existing.get("createdAt") if existing else now
        payload = {**review, "createdAt": created_at, "updatedAt": now}
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO ai_pair_reviews
                    (pair_key, poly_id, kalshi_id, rules_hash, status, review_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(pair_key) DO UPDATE SET
                    poly_id = excluded.poly_id,
                    kalshi_id = excluded.kalshi_id,
                    rules_hash = excluded.rules_hash,
                    status = excluded.status,
                    review_json = excluded.review_json,
                    updated_at = excluded.updated_at
                """,
                (
                    pair_key,
                    poly_id,
                    kalshi_id,
                    rules_hash,
                    status,
                    json.dumps(payload),
                    created_at,
                    now,
                ),
            )
            self._conn.commit()
        return payload

    def upsert_proposed_market_pair(self, proposal: dict[str, Any]) -> dict[str, Any]:
        pair_key = str(proposal["pairKey"])
        now = utc_now()
        existing = self.get_proposed_market_pair(pair_key)
        created_at = str((existing or {}).get("createdAt") or now)
        state = str(proposal.get("state") or "queued")
        processed_at = proposal.get("processedAt")
        if state in {"accepted", "rejected", "error"} and not processed_at:
            processed_at = now
        payload = {
            **proposal,
            "pairKey": pair_key,
            "createdAt": created_at,
            "updatedAt": now,
            "processedAt": processed_at,
        }
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO proposed_market_pairs
                    (pair_key, poly_id, kalshi_id, state, candidate_score, confidence,
                     rules_hash, payload_json, created_at, updated_at, processed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(pair_key) DO UPDATE SET
                    poly_id = excluded.poly_id,
                    kalshi_id = excluded.kalshi_id,
                    state = excluded.state,
                    candidate_score = excluded.candidate_score,
                    confidence = excluded.confidence,
                    rules_hash = excluded.rules_hash,
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at,
                    processed_at = excluded.processed_at
                """,
                (
                    pair_key,
                    str(proposal.get("polyId") or ""),
                    str(proposal.get("kalshiId") or ""),
                    state,
                    float(proposal.get("candidateScore") or 0),
                    float(proposal.get("confidence") or 0),
                    str(proposal.get("rulesHash") or ""),
                    json.dumps(payload),
                    created_at,
                    now,
                    processed_at,
                ),
            )
            self._conn.commit()
        return payload

    def get_proposed_market_pair(self, pair_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json FROM proposed_market_pairs WHERE pair_key = ?",
                (pair_key,),
            ).fetchone()
        if not row:
            return None
        try:
            return json.loads(row["payload_json"])
        except json.JSONDecodeError:
            return None

    def list_proposed_market_pairs(self, *, state: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        query = "SELECT payload_json FROM proposed_market_pairs"
        params: list[Any] = []
        if state:
            query += " WHERE state = ?"
            params.append(state)
        # Retrieval score is diagnostic only. Completed proposals are ordered
        # exclusively by AI rule-consensus confidence.
        query += " ORDER BY confidence DESC, updated_at DESC LIMIT ?"
        params.append(max(1, limit))
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        proposals = []
        for row in rows:
            try:
                proposals.append(json.loads(row["payload_json"]))
            except json.JSONDecodeError:
                continue
        return proposals

    def proposed_market_pair_counts(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT state, COUNT(*) AS count FROM proposed_market_pairs GROUP BY state"
            ).fetchall()
        return {str(row["state"]): int(row["count"]) for row in rows}

    @staticmethod
    def _pair_from_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "polyId": row["poly_id"],
            "polyTitle": row["poly_title"],
            "kalshiId": row["kalshi_id"],
            "kalshiTitle": row["kalshi_title"],
            "yesMapping": row["yes_mapping"],
            "addedAt": row["added_at"],
        }

    @staticmethod
    def _log_from_row(row: sqlite3.Row) -> dict[str, Any]:
        try:
            data = json.loads(row["data_json"])
        except json.JSONDecodeError:
            data = {}
        return {
            "id": row["id"],
            "createdAt": row["created_at"],
            "level": row["level"],
            "eventType": row["event_type"],
            "message": row["message"],
            "data": data,
        }

    @staticmethod
    def _ledger_from_row(row: sqlite3.Row) -> dict[str, Any]:
        try:
            data = json.loads(row["data_json"])
        except json.JSONDecodeError:
            data = {}
        return {
            "id": row["id"],
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
            "venue": row["venue"],
            "eventType": row["event_type"],
            "status": row["status"],
            "amount": float(row["amount"] or 0),
            "currency": row["currency"],
            "positionId": row["position_id"],
            "marketId": row["market_id"],
            "conditionId": row["condition_id"],
            "refId": row["ref_id"],
            "data": data,
        }

    @staticmethod
    def _execution_order_from_row(row: sqlite3.Row) -> dict[str, Any]:
        try:
            details = json.loads(row["details_json"])
        except json.JSONDecodeError:
            details = {}
        return {
            "intentId": row["intent_id"], "venue": row["venue"],
            "marketId": row["market_id"], "tokenId": row["token_id"],
            "side": row["side"], "orderType": row["order_type"],
            "requestedSize": row["requested_size"], "limitPrice": row["limit_price"],
            "state": row["state"], "orderId": row["order_id"],
            "matchedSize": row["matched_size"], "createdAt": row["created_at"],
            "updatedAt": row["updated_at"], "details": details,
        }


store = Store()
