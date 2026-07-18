import asyncio
import os
from datetime import datetime, timezone
from typing import Any

import httpx
import requests
from eth_utils import keccak, to_checksum_address

from store import store, utc_now


DATA_API_URL = "https://data-api.polymarket.com"
DEFAULT_RELAYER_URL = "https://relayer-v2.polymarket.com"
POLYGON_CHAIN_ID = 137
PUSD_ADDRESS = "0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB"
CTF_ADDRESS = "0x4D97DCd97eC945f40cF65F87097ACe5EA0476045"
CTF_COLLATERAL_ADAPTER_ADDRESS = "0xAdA100Db00Ca00073811820692005400218FcE1f"
NEG_RISK_CTF_COLLATERAL_ADAPTER_ADDRESS = "0xadA2005600Dec949baf300f4C6120000bDB6eAab"
ZERO_BYTES32 = "0x" + ("0" * 64)
REDEEM_INDEX_SETS = [1, 2]


def _env(*names: str) -> str:
    for name in names:
        value = os.getenv(name, "").strip()
        if value:
            return value
    return ""


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int, minimum: int | None = None) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        value = default
    if minimum is not None:
        return max(minimum, value)
    return value


def _clean_hex(value: str, *, bytes_len: int | None = None) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError("empty hex value")
    if not text.startswith("0x"):
        text = "0x" + text
    if bytes_len is not None and len(text) != 2 + bytes_len * 2:
        raise ValueError(f"expected {bytes_len} bytes, got {len(text[2:]) // 2}")
    int(text[2:], 16)
    return text.lower()


def _pad_word(hex_without_0x: str) -> str:
    return hex_without_0x.rjust(64, "0")


def _encode_redeem_positions(condition_id: str) -> str:
    selector = keccak(text="redeemPositions(address,bytes32,bytes32,uint256[])")[:4].hex()
    collateral = _pad_word(to_checksum_address(PUSD_ADDRESS)[2:].lower())
    parent = _clean_hex(ZERO_BYTES32, bytes_len=32)[2:]
    condition = _clean_hex(condition_id, bytes_len=32)[2:]
    offset = _pad_word(hex(32 * 4)[2:])
    tail = _pad_word(hex(len(REDEEM_INDEX_SETS))[2:])
    tail += "".join(_pad_word(hex(index_set)[2:]) for index_set in REDEEM_INDEX_SETS)
    return "0x" + selector + collateral + parent + condition + offset + tail


def _position_size(position: dict[str, Any]) -> float:
    try:
        return float(position.get("size") or 0)
    except (TypeError, ValueError):
        return 0.0


def _float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class PolymarketRedeemer:
    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self._scan_lock = asyncio.Lock()
        self._last_missing_config_warning = ""

    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        if not self.enabled:
            store.set_state("polymarket_redeemer_runtime", {"enabled": False})
            return
        self._task = asyncio.create_task(self._loop())

    async def shutdown(self) -> None:
        if not self._task:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass

    @property
    def enabled(self) -> bool:
        return _env_bool("POLYMARKET_AUTO_REDEEM_ENABLED", True)

    def status(self) -> dict[str, Any]:
        runtime = store.get_state("polymarket_redeemer_runtime", {}) or {}
        pending = store.get_state("polymarket_redeemer_pending", {}) or {}
        return {
            "enabled": self.enabled,
            "running": bool(self._task and not self._task.done()),
            "scanning": self._scan_lock.locked(),
            "wallet": self._wallet_address(),
            "intervalSeconds": self._interval_seconds(),
            "lastScanAt": runtime.get("lastScanAt"),
            "nextScanAt": runtime.get("nextScanAt"),
            "lastSummary": runtime.get("lastSummary") or {},
            "pending": pending,
            "configured": self._config_error() is None,
            "configError": self._config_error(),
        }

    async def scan_once(self, *, execute: bool = True, trigger: str = "manual") -> dict[str, Any]:
        async with self._scan_lock:
            summary = await self._scan(execute=execute, trigger=trigger)
            self._record_runtime(summary)
            return summary

    async def _loop(self) -> None:
        while True:
            try:
                summary = await self.scan_once(execute=True, trigger="scheduled")
                if summary.get("error"):
                    await asyncio.sleep(min(self._interval_seconds(), 60))
                else:
                    await asyncio.sleep(self._interval_seconds())
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                store.log("error", "polymarket_redeemer_failed", f"Polymarket auto-redeem failed: {exc}", {})
                await asyncio.sleep(min(self._interval_seconds(), 60))

    async def _scan(self, *, execute: bool, trigger: str) -> dict[str, Any]:
        started_at = utc_now()
        config_error = self._config_error()
        summary: dict[str, Any] = {
            "trigger": trigger,
            "startedAt": started_at,
            "execute": execute,
            "wallet": self._wallet_address(),
            "redeemableCount": 0,
            "conditionCount": 0,
            "submittedCount": 0,
            "skippedCount": 0,
            "errors": [],
            "submitted": [],
            "skipped": [],
            "confirmed": [],
            "failed": [],
        }
        if config_error:
            summary["error"] = config_error
            self._warn_missing_config(config_error)
            summary["finishedAt"] = utc_now()
            return summary

        pending = store.get_state("polymarket_redeemer_pending", {}) or {}
        pending = await asyncio.to_thread(self._reconcile_pending, pending, summary)
        positions = await self._fetch_redeemable_positions()
        grouped = self._group_by_condition(positions)
        fresh_pending = self._fresh_pending(pending)
        summary["redeemableCount"] = len(positions)
        summary["conditionCount"] = len(grouped)

        for condition_id, condition_positions in grouped.items():
            if condition_id in fresh_pending:
                summary["skippedCount"] += 1
                summary["skipped"].append({"conditionId": condition_id, "reason": "transaction_pending"})
                continue
            if not execute:
                summary["skippedCount"] += 1
                summary["skipped"].append({"conditionId": condition_id, "reason": "dry_run"})
                continue
            try:
                negative_risk = any(bool(position.get("negativeRisk")) for position in condition_positions)
                result = await asyncio.to_thread(self._submit_redeem, condition_id, negative_risk)
            except Exception as exc:
                message = str(exc)
                summary["errors"].append({"conditionId": condition_id, "message": message})
                store.log(
                    "error",
                    "polymarket_redeem_failed",
                    f"Polymarket redeem failed for {condition_id}: {message}",
                    {"conditionId": condition_id},
                )
                continue

            title = str(condition_positions[0].get("title") or condition_id)
            value = sum(_position_size(position) for position in condition_positions)
            submitted = {
                "conditionId": condition_id,
                "title": title,
                "size": value,
                **result,
            }
            summary["submittedCount"] += 1
            summary["submitted"].append(submitted)
            fresh_pending[condition_id] = {
                "transactionID": result.get("transactionID"),
                "transactionHash": result.get("transactionHash"),
                "submittedAt": utc_now(),
                "title": title,
                "size": value,
                "status": "submitted",
            }
            self._record_redeem_ledger("submitted", condition_id, submitted, condition_positions)
            store.log(
                "info",
                "polymarket_redeem_submitted",
                f"Submitted Polymarket redeem for {title}",
                submitted,
            )

        store.set_state("polymarket_redeemer_pending", fresh_pending)
        summary["finishedAt"] = utc_now()
        return summary

    def _reconcile_pending(self, pending: dict[str, Any], summary: dict[str, Any]) -> dict[str, Any]:
        self._backfill_redeem_logs(summary)
        tracked = dict(pending)
        for entry in store.list_ledger_entries(event_type="polymarket_redeem", status="submitted", limit=200):
            condition_id = str(entry.get("conditionId") or "")
            if condition_id and condition_id not in tracked:
                tracked[condition_id] = {
                    "transactionID": entry.get("refId"),
                    "transactionHash": (entry.get("data") or {}).get("transactionHash"),
                    "submittedAt": entry.get("createdAt"),
                    "title": (entry.get("data") or {}).get("title"),
                    "size": entry.get("amount"),
                    "status": "submitted",
                }

        next_pending: dict[str, Any] = {}
        redeem_activity_by_hash: dict[str, dict[str, Any]] | None = None
        for condition_id, payload in tracked.items():
            transaction_id = str((payload or {}).get("transactionID") or "")
            if not transaction_id:
                continue
            try:
                tx = self._get_relayer_transaction(transaction_id)
            except Exception as exc:
                next_pending[condition_id] = payload
                summary["errors"].append({"conditionId": condition_id, "message": f"relayer status failed: {exc}"})
                continue

            state = str(tx.get("state") or tx.get("status") or "").upper()
            update = {
                **dict(payload or {}),
                "transactionID": transaction_id,
                "transactionHash": tx.get("transactionHash") or (payload or {}).get("transactionHash"),
                "relayerState": state,
                "lastCheckedAt": utc_now(),
            }
            if state == "STATE_CONFIRMED":
                if redeem_activity_by_hash is None:
                    redeem_activity_by_hash = self._fetch_recent_redeem_activity()
                activity = redeem_activity_by_hash.get(str(update.get("transactionHash") or "").lower())
                if activity is None:
                    update["status"] = "chain_confirmed"
                    update["actualPayoutVerified"] = False
                    self._record_redeem_ledger("chain_confirmed", condition_id, update, [])
                    next_pending[condition_id] = update
                    continue

                update = self._with_redeem_activity(update, activity)
                status = "confirmed" if _float(update.get("redeemedUsdc")) > 0 else "confirmed_zero"
                update["status"] = status
                self._record_redeem_ledger(status, condition_id, update, [])
                summary["confirmed"].append({"conditionId": condition_id, **update})
            elif state == "STATE_FAILED":
                update["status"] = "failed"
                self._record_redeem_ledger("failed", condition_id, update, [])
                summary["failed"].append({"conditionId": condition_id, **update})
            else:
                next_pending[condition_id] = update
        return next_pending

    def _backfill_redeem_logs(self, summary: dict[str, Any]) -> None:
        redeem_activity_by_hash: dict[str, dict[str, Any]] | None = None
        for log in store.list_logs("polymarket_redeem_submitted", limit=1000):
            data = log.get("data") or {}
            transaction_id = str(data.get("transactionID") or "")
            condition_id = str(data.get("conditionId") or "")
            if not transaction_id or store.get_ledger_by_ref(transaction_id):
                continue
            try:
                tx = self._get_relayer_transaction(transaction_id)
                state = str(tx.get("state") or tx.get("status") or "").upper()
            except Exception as exc:
                state = "STATUS_UNKNOWN"
                summary["errors"].append({"conditionId": condition_id, "message": f"backfill relayer status failed: {exc}"})
            if state == "STATE_CONFIRMED":
                if redeem_activity_by_hash is None:
                    redeem_activity_by_hash = self._fetch_recent_redeem_activity()
                payload = {
                    **data,
                    "relayerState": state,
                    "backfilledFromLogId": log.get("id"),
                    "createdAt": log.get("createdAt"),
                }
                activity = redeem_activity_by_hash.get(str(data.get("transactionHash") or "").lower())
                if activity is None:
                    status = "chain_confirmed"
                    payload["actualPayoutVerified"] = False
                else:
                    payload = self._with_redeem_activity(payload, activity)
                    status = "confirmed" if _float(payload.get("redeemedUsdc")) > 0 else "confirmed_zero"
            elif state == "STATE_FAILED":
                status = "failed"
                payload = {
                    **data,
                    "relayerState": state,
                    "backfilledFromLogId": log.get("id"),
                    "createdAt": log.get("createdAt"),
                }
            else:
                status = "submitted"
                payload = {
                    **data,
                    "relayerState": state,
                    "backfilledFromLogId": log.get("id"),
                    "createdAt": log.get("createdAt"),
                }
            self._record_redeem_ledger(
                status,
                condition_id,
                payload,
                [],
            )

    async def _fetch_redeemable_positions(self) -> list[dict[str, Any]]:
        wallet = self._wallet_address()
        if not wallet:
            return []
        positions: list[dict[str, Any]] = []
        offset = 0
        limit = 500
        async with httpx.AsyncClient(timeout=20.0) as client:
            while True:
                resp = await client.get(
                    f"{DATA_API_URL}/positions",
                    params={
                        "user": wallet,
                        "redeemable": "true",
                        "sizeThreshold": 0,
                        "limit": limit,
                        "offset": offset,
                    },
                )
                resp.raise_for_status()
                batch = resp.json()
                if not isinstance(batch, list) or not batch:
                    break
                positions.extend([p for p in batch if isinstance(p, dict) and p.get("redeemable")])
                if len(batch) < limit:
                    break
                offset += limit
        return positions

    def _group_by_condition(self, positions: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        grouped: dict[str, list[dict[str, Any]]] = {}
        for position in positions:
            condition_id = str(position.get("conditionId") or "").strip().lower()
            try:
                _clean_hex(condition_id, bytes_len=32)
            except ValueError:
                continue
            grouped.setdefault(condition_id, []).append(position)
        return grouped

    def _submit_redeem(self, condition_id: str, negative_risk: bool) -> dict[str, Any]:
        client, tx_type = self._relayer_client()
        target = NEG_RISK_CTF_COLLATERAL_ADAPTER_ADDRESS if negative_risk else CTF_COLLATERAL_ADAPTER_ADDRESS
        from py_builder_relayer_client.models import Transaction

        tx = Transaction(to=target, data=_encode_redeem_positions(condition_id), value="0")
        response = client.execute([tx], f"Redeem Polymarket winnings {condition_id}")
        result = {
            "transactionID": getattr(response, "transaction_id", None),
            "transactionHash": getattr(response, "transaction_hash", None),
            "relayerTxType": tx_type.value,
            "target": target,
            "negativeRisk": negative_risk,
        }
        if _env_bool("POLYMARKET_AUTO_REDEEM_WAIT", False):
            waited = response.wait()
            result["waitResult"] = waited
        return result

    def _relayer_client(self):
        try:
            from py_builder_relayer_client.client import RelayClient
            from py_builder_relayer_client.models import RelayerTxType, Transaction
            from py_builder_signing_sdk.config import BuilderConfig
            from py_builder_signing_sdk.sdk_types import BuilderApiKeyCreds
        except Exception as exc:
            raise RuntimeError(
                "py-builder-relayer-client is not installed. Run pip install -r backend/requirements.txt"
            ) from exc

        private_key = _env("POLYMARKET_PRIVATE_KEY")
        relayer_url = _env("POLYMARKET_RELAYER_URL", "RELAYER_URL") or DEFAULT_RELAYER_URL
        chain_id = _env_int("POLYMARKET_RELAYER_CHAIN_ID", POLYGON_CHAIN_ID)
        rpc_url = _env("POLYMARKET_RPC_URL", "RPC_URL") or None
        tx_type = self._relayer_tx_type(RelayerTxType)
        builder_config = BuilderConfig(
            local_builder_creds=BuilderApiKeyCreds(
                key=_env("POLYMARKET_BUILDER_API_KEY", "BUILDER_API_KEY") or "relayer-api-key-auth",
                secret=_env("POLYMARKET_BUILDER_SECRET", "BUILDER_SECRET") or "unused",
                passphrase=_env("POLYMARKET_BUILDER_PASSPHRASE", "BUILDER_PASS_PHRASE") or "unused",
            )
        )
        client = RelayClient(
            relayer_url,
            chain_id=chain_id,
            private_key=private_key,
            builder_config=builder_config,
            relay_tx_type=tx_type,
            rpc_url=rpc_url,
        )
        relayer_api_key = _env("POLYMARKET_RELAYER_API_KEY", "RELAYER_API_KEY")
        relayer_api_key_address = _env(
            "POLYMARKET_RELAYER_API_KEY_ADDRESS",
            "POLYMARKET_RELAYER_KEY_ADDRESS",
            "RELAYER_API_KEY_ADDRESS",
        )
        if relayer_api_key and relayer_api_key_address:
            client._post_request = self._relayer_api_key_post(client.relayer_url, relayer_api_key, relayer_api_key_address)
        return client, tx_type

    def _get_relayer_transaction(self, transaction_id: str) -> dict[str, Any]:
        client, _ = self._relayer_client()
        result = client.get_transaction(transaction_id)
        if isinstance(result, list):
            return dict(result[0]) if result else {}
        return dict(result or {})

    def _fetch_recent_redeem_activity(self) -> dict[str, dict[str, Any]]:
        wallet = self._wallet_address()
        if not wallet:
            return {}
        resp = requests.get(
            f"{DATA_API_URL}/activity",
            params={"user": wallet, "limit": 500, "offset": 0},
            timeout=20,
        )
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, list):
            return {}
        by_hash: dict[str, dict[str, Any]] = {}
        for item in data:
            if not isinstance(item, dict) or item.get("type") != "REDEEM":
                continue
            tx_hash = str(item.get("transactionHash") or "").lower()
            if not tx_hash:
                continue
            by_hash[tx_hash] = {
                "timestamp": item.get("timestamp"),
                "conditionId": item.get("conditionId"),
                "title": item.get("title"),
                "slug": item.get("slug"),
                "size": item.get("size"),
                "usdcSize": item.get("usdcSize"),
                "transactionHash": item.get("transactionHash"),
                "outcome": item.get("outcome"),
                "outcomeIndex": item.get("outcomeIndex"),
            }
        return by_hash

    def _with_redeem_activity(self, payload: dict[str, Any], activity: dict[str, Any]) -> dict[str, Any]:
        redeemed_usdc = _float(activity.get("usdcSize"), _float(activity.get("size")))
        return {
            **payload,
            "actualPayoutVerified": True,
            "redeemedSize": _float(activity.get("size")),
            "redeemedUsdc": redeemed_usdc,
            "redeemActivity": activity,
        }

    def _record_redeem_ledger(
        self,
        status: str,
        condition_id: str,
        payload: dict[str, Any],
        positions: list[dict[str, Any]],
    ) -> None:
        transaction_id = str(payload.get("transactionID") or "")
        if not transaction_id:
            return
        if payload.get("actualPayoutVerified") is True:
            amount = _float(payload.get("redeemedUsdc"), _float(payload.get("redeemedSize")))
        else:
            amount = _float(payload.get("size"))
        compact_positions = [
            {
                "asset": item.get("asset"),
                "outcome": item.get("outcome"),
                "size": item.get("size"),
                "title": item.get("title"),
                "conditionId": item.get("conditionId"),
                "negativeRisk": item.get("negativeRisk"),
            }
            for item in positions
        ]
        store.upsert_ledger_entry(
            {
                "venue": "polymarket",
                "eventType": "polymarket_redeem",
                "status": status,
                "amount": amount,
                "currency": "pUSD",
                "conditionId": condition_id,
                "refId": transaction_id,
                "data": {
                    **payload,
                    "conditionId": condition_id,
                    "positions": compact_positions or payload.get("positions") or [],
                },
            }
        )

    def _relayer_api_key_post(self, relayer_url: str, api_key: str, api_key_address: str):
        def post_with_relayer_headers(method: str, request_path: str, body: dict | None = None) -> dict:
            del method
            resp = requests.post(
                f"{relayer_url}{request_path}",
                headers={
                    "Content-Type": "application/json",
                    "RELAYER_API_KEY": api_key,
                    "RELAYER_API_KEY_ADDRESS": api_key_address,
                },
                json=body or {},
                timeout=20,
            )
            if resp.status_code >= 400:
                raise RuntimeError(f"Relayer HTTP {resp.status_code}: {resp.text[:500]}")
            return resp.json()

        return post_with_relayer_headers

    def _relayer_tx_type(self, relayer_tx_type_enum: Any) -> Any:
        configured = _env("POLYMARKET_RELAYER_TX_TYPE", "RELAYER_TX_TYPE").upper()
        if configured == "PROXY":
            return relayer_tx_type_enum.PROXY
        if configured == "SAFE":
            return relayer_tx_type_enum.SAFE
        signature_type = _env("POLYMARKET_SIGNATURE_TYPE")
        if signature_type == "1":
            return relayer_tx_type_enum.PROXY
        return relayer_tx_type_enum.SAFE

    def _wallet_address(self) -> str:
        return _env(
            "POLYMARKET_PROXY",
            "POLYMARKET_FUNDER_ADDRESS",
            "RELAYER_API_KEY_ADDRESS",
            "POLYMARKET_ADDRESS",
        )

    def _interval_seconds(self) -> int:
        return _env_int("POLYMARKET_AUTO_REDEEM_INTERVAL_SECONDS", 300, minimum=30)

    def _config_error(self) -> str | None:
        if not self.enabled:
            return None
        if not self._wallet_address():
            return "POLYMARKET_FUNDER_ADDRESS or POLYMARKET_PROXY is required for redeemable-position discovery"
        if not _env("POLYMARKET_PRIVATE_KEY"):
            return "POLYMARKET_PRIVATE_KEY is required to sign relayer transactions"
        has_relayer_key = bool(_env("POLYMARKET_RELAYER_API_KEY", "RELAYER_API_KEY")) and bool(
            _env(
                "POLYMARKET_RELAYER_API_KEY_ADDRESS",
                "POLYMARKET_RELAYER_KEY_ADDRESS",
                "RELAYER_API_KEY_ADDRESS",
            )
        )
        has_builder_key = (
            bool(_env("POLYMARKET_BUILDER_API_KEY", "BUILDER_API_KEY"))
            and bool(_env("POLYMARKET_BUILDER_SECRET", "BUILDER_SECRET"))
            and bool(_env("POLYMARKET_BUILDER_PASSPHRASE", "BUILDER_PASS_PHRASE"))
        )
        if not has_relayer_key and not has_builder_key:
            return (
                "Relayer auth is required: set POLYMARKET_RELAYER_API_KEY and "
                "POLYMARKET_RELAYER_API_KEY_ADDRESS, or the POLYMARKET_BUILDER_* key trio"
            )
        if _env("POLYMARKET_SIGNATURE_TYPE") == "3" and not _env("POLYMARKET_RELAYER_TX_TYPE", "RELAYER_TX_TYPE"):
            return "Deposit wallet relayer redemption needs POLYMARKET_RELAYER_TX_TYPE once the Python relayer client supports wallet batches"
        return None

    def _fresh_pending(self, pending: dict[str, Any]) -> dict[str, Any]:
        ttl_seconds = _env_int("POLYMARKET_AUTO_REDEEM_PENDING_TTL_SECONDS", 1800, minimum=60)
        cutoff = datetime.now(timezone.utc).timestamp() - ttl_seconds
        fresh: dict[str, Any] = {}
        for condition_id, payload in pending.items():
            submitted_at = str((payload or {}).get("submittedAt") or "")
            try:
                submitted_dt = datetime.fromisoformat(submitted_at.replace("Z", "+00:00"))
            except ValueError:
                continue
            if submitted_dt.tzinfo is None:
                submitted_dt = submitted_dt.replace(tzinfo=timezone.utc)
            if submitted_dt.timestamp() >= cutoff:
                fresh[condition_id] = payload
        return fresh

    def _record_runtime(self, summary: dict[str, Any]) -> None:
        next_scan_at = datetime.now(timezone.utc).timestamp() + self._interval_seconds()
        store.set_state(
            "polymarket_redeemer_runtime",
            {
                "enabled": self.enabled,
                "lastScanAt": summary.get("finishedAt") or utc_now(),
                "nextScanAt": datetime.fromtimestamp(next_scan_at, timezone.utc).isoformat(),
                "lastSummary": summary,
            },
        )

    def _warn_missing_config(self, message: str) -> None:
        if message == self._last_missing_config_warning:
            return
        self._last_missing_config_warning = message
        store.log("warning", "polymarket_redeemer_unconfigured", message, {})


polymarket_redeemer = PolymarketRedeemer()
