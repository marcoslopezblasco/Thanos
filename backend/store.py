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
    "event_debounce_ms": 250,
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
            self._backfill_whitelist_yes_mapping()
            self._conn.commit()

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


store = Store()
