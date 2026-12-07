"""SQLite WAL store, optimistic version locking, atomic JSON export, and config-hash cache invalidation."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, TypeVar

T = TypeVar("T")

ENGINE_CODE_SALT = "biogas-strain-recall-v1"


class BiogasStoreError(Exception):
    """Base structured domain error with machine-readable error code."""

    def __init__(self, error_code: str, message: str, http_status: int = 400, detail: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message
        self.http_status = http_status
        self.detail = detail or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "error_code": self.error_code,
            "message": self.message,
            "detail": self.detail,
        }


class StaleRuleVersionError(BiogasStoreError):
    """Raised when an optimistic-locked rule mutation sees an outdated expected_version."""

    def __init__(self, expected_version: int, actual_version: int) -> None:
        super().__init__(
            error_code="BSR_STALE_RULE_VERSION",
            message=f"Rule version conflict: expected version {expected_version}, active version is {actual_version}",
            http_status=400,
            detail={"expected_version": expected_version, "actual_version": actual_version},
        )


class RuleOverlapError(BiogasStoreError):
    """Raised when a rule effective window overlaps an active non-superseded window."""

    def __init__(self, message: str, detail: dict[str, Any] | None = None) -> None:
        super().__init__(
            error_code="BSR_RULE_WINDOW_OVERLAP",
            message=message,
            http_status=400,
            detail=detail,
        )


class ReadOnlyStorageError(BiogasStoreError):
    """Raised when SQLite or JSON atomic persistence hits a read-only or invalid parent path."""

    def __init__(self, target_path: str, reason: str) -> None:
        super().__init__(
            error_code="BSR_READONLY_STORAGE",
            message=f"Storage path '{target_path}' is not writable: {reason}",
            http_status=400,
            detail={"target_path": target_path, "reason": reason},
        )


class InvalidGraphCycleError(BiogasStoreError):
    """Raised when a rule or stage dependency graph contains a directed cycle."""

    def __init__(self, cycles: list[list[str]]) -> None:
        super().__init__(
            error_code="BSR_DEPENDENCY_CYCLE",
            message=f"Detected cyclic dependency across {len(cycles)} strongly connected component(s)",
            http_status=400,
            detail={"cycles": cycles},
        )


class TrialPlanNotFoundError(BiogasStoreError):
    """Raised when shipment confirmation references an unknown or unpersisted trial plan."""

    def __init__(self, request_id: str) -> None:
        super().__init__(
            error_code="BSR_TRIAL_PLAN_NOT_FOUND",
            message=f"No persisted trial allocation plan for request '{request_id}'",
            http_status=404,
            detail={"request_id": request_id},
        )


class InsufficientStockError(BiogasStoreError):
    """Raised when a write transaction would ship more drums than a batch's available remainder."""

    def __init__(self, batch_id: str, requested: int, available: int) -> None:
        super().__init__(
            error_code="BSR_INSUFFICIENT_STOCK",
            message=(
                f"Batch '{batch_id}' cannot ship {requested} drums: only {available} available"
            ),
            http_status=409,
            detail={"batch_id": batch_id, "requested_drums": requested, "available_drums": available},
        )


def utc_now_iso() -> str:
    """Return current UTC timestamp in canonical ISO-8601 Z format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def compute_config_hash(policy_payload: dict[str, Any], code_salt: str = ENGINE_CODE_SALT) -> str:
    """Compute canonical SHA-256 fingerprint combining code salt and sorted JSON policy."""
    canonical = json.dumps(
        {"code_salt": code_salt, "policy": policy_payload},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def detect_dependency_cycles(graph: dict[str, list[str]]) -> list[list[str]]:
    """Iterative non-recursive Tarjan SCC detector returning any cycle components."""
    nodes = sorted(set(graph.keys()) | {dst for targets in graph.values() for dst in targets})
    index_counter = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    on_stack: set[str] = set()
    scc_stack: list[str] = []
    cycles: list[list[str]] = []

    for start in nodes:
        if start in indices:
            continue
        call_stack: list[tuple[str, list[str], int]] = [
            (start, sorted(graph.get(start, [])), 0)
        ]
        indices[start] = lowlink[start] = index_counter
        index_counter += 1
        scc_stack.append(start)
        on_stack.add(start)

        while call_stack:
            node, neighbors, idx = call_stack[-1]
            if idx < len(neighbors):
                nxt = neighbors[idx]
                call_stack[-1] = (node, neighbors, idx + 1)
                if nxt not in indices:
                    indices[nxt] = lowlink[nxt] = index_counter
                    index_counter += 1
                    scc_stack.append(nxt)
                    on_stack.add(nxt)
                    call_stack.append((nxt, sorted(graph.get(nxt, [])), 0))
                elif nxt in on_stack:
                    lowlink[node] = min(lowlink[node], indices[nxt])
            else:
                call_stack.pop()
                if call_stack:
                    parent = call_stack[-1][0]
                    lowlink[parent] = min(lowlink[parent], lowlink[node])
                if lowlink[node] == indices[node]:
                    comp: list[str] = []
                    while True:
                        member = scc_stack.pop()
                        on_stack.remove(member)
                        comp.append(member)
                        if member == node:
                            break
                    if len(comp) > 1 or (comp[0] in graph.get(comp[0], [])):
                        cycles.append(sorted(comp))
    return cycles


def atomic_write_json(target_path: Path | str, payload: Any) -> dict[str, Any]:
    """Write JSON atomically via NamedTemporaryFile + fsync + os.replace."""
    dest = Path(target_path)
    tmp_path: Path | None = None
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        serialized = json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(dest.parent),
            prefix=f".{dest.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
        return {
            "path": str(dest),
            "bytes_written": len(serialized.encode("utf-8")),
            "atomic_replace": True,
        }
    except (OSError, PermissionError, NotADirectoryError) as exc:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise ReadOnlyStorageError(str(dest), str(exc)) from exc


class ConfigInvalidationHub:
    """Thread-safe config_hash cache registry with multi-module invalidation tracking."""

    def __init__(self, active_config_hash: str = "") -> None:
        self._lock = threading.RLock()
        self._active_config_hash = active_config_hash
        self._module_caches: dict[str, dict[str, tuple[str, Any]]] = {}
        self._invalidation_count = 0
        self._last_invalidated_modules: list[str] = []

    @property
    def active_config_hash(self) -> str:
        with self._lock:
            return self._active_config_hash

    def bind_config_hash(self, config_hash: str, modules_to_invalidate: tuple[str, ...] = ()) -> dict[str, Any]:
        with self._lock:
            previous_hash = self._active_config_hash
            evicted: dict[str, int] = {}
            if previous_hash != config_hash:
                self._active_config_hash = config_hash
                self._invalidation_count += 1
                self._last_invalidated_modules = list(modules_to_invalidate)
                for mod_name in modules_to_invalidate:
                    cache = self._module_caches.get(mod_name, {})
                    evicted[mod_name] = len(cache)
                    self._module_caches[mod_name] = {}
            return {
                "previous_hash": previous_hash,
                "active_config_hash": self._active_config_hash,
                "invalidated": previous_hash != config_hash,
                "evicted_entries": evicted,
                "invalidation_epoch": self._invalidation_count,
            }

    def get_cached(self, module_name: str, cache_key: str, expected_config_hash: str) -> Any | None:
        with self._lock:
            if expected_config_hash != self._active_config_hash:
                return None
            entry = self._module_caches.get(module_name, {}).get(cache_key)
            if entry is None:
                return None
            entry_hash, value = entry
            if entry_hash != expected_config_hash:
                self._module_caches[module_name].pop(cache_key, None)
                return None
            return value

    def put_cached(self, module_name: str, cache_key: str, config_hash: str, value: Any) -> bool:
        with self._lock:
            if config_hash != self._active_config_hash:
                return False
            self._module_caches.setdefault(module_name, {})[cache_key] = (config_hash, value)
            return True

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "active_config_hash": self._active_config_hash,
                "invalidation_epoch": self._invalidation_count,
                "last_invalidated_modules": list(self._last_invalidated_modules),
                "module_entry_counts": {k: len(v) for k, v in self._module_caches.items()},
            }


class BioWalStore:
    """SQLite WAL persistence engine with BEGIN IMMEDIATE transactions and read-only guard."""

    def __init__(self, db_path: Path | str, invalidation_hub: ConfigInvalidationHub | None = None) -> None:
        self.db_path = Path(db_path)
        self.lock = threading.RLock()
        self.invalidation_hub = invalidation_hub or ConfigInvalidationHub()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.execute("PRAGMA foreign_keys=ON;")
            return conn
        except (sqlite3.Error, OSError, NotADirectoryError) as exc:
            raise ReadOnlyStorageError(str(self.db_path), str(exc)) from exc

    def _init_schema(self) -> None:
        def _setup(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS rule_pointer (
                    pointer_id INTEGER PRIMARY KEY CHECK (pointer_id = 1),
                    active_version INTEGER NOT NULL,
                    active_config_hash TEXT NOT NULL,
                    updated_at_utc TEXT NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS rule_revisions (
                    version INTEGER PRIMARY KEY,
                    config_hash TEXT NOT NULL,
                    policy_json TEXT NOT NULL,
                    effective_from_utc TEXT NOT NULL,
                    effective_until_utc TEXT NOT NULL,
                    status TEXT NOT NULL,
                    parent_version INTEGER,
                    reason TEXT NOT NULL,
                    created_at_utc TEXT NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS shipment_ledger (
                    ledger_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    request_id TEXT NOT NULL,
                    plant_id TEXT NOT NULL,
                    rule_version INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    outcome_status TEXT NOT NULL,
                    live_pool_json TEXT NOT NULL,
                    quarantine_json TEXT NOT NULL,
                    allocation_json TEXT NOT NULL,
                    created_at_utc TEXT NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS invalidation_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    from_version INTEGER,
                    to_version INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    affected_modules_json TEXT NOT NULL,
                    created_at_utc TEXT NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS strain_stock_ledger (
                    batch_id TEXT PRIMARY KEY,
                    consortium_name TEXT NOT NULL,
                    regime TEXT NOT NULL,
                    initial_drums INTEGER NOT NULL,
                    available_drums INTEGER NOT NULL,
                    reserved_drums INTEGER NOT NULL DEFAULT 0,
                    shipped_drums INTEGER NOT NULL DEFAULT 0,
                    updated_at_utc TEXT NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS stock_movement_journal (
                    movement_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    request_id TEXT NOT NULL,
                    writeoff_no TEXT,
                    batch_id TEXT NOT NULL,
                    movement_type TEXT NOT NULL,
                    drums_delta INTEGER NOT NULL,
                    balance_after INTEGER NOT NULL,
                    reason TEXT NOT NULL,
                    created_at_utc TEXT NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS trial_allocation_plans (
                    request_id TEXT PRIMARY KEY,
                    plant_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    rule_version INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    request_json TEXT NOT NULL,
                    custom_batches_json TEXT,
                    alloc_plan_json TEXT NOT NULL,
                    gate_outcome_json TEXT NOT NULL,
                    created_at_utc TEXT NOT NULL,
                    confirmed_at_utc TEXT
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS writeoff_orders (
                    writeoff_no TEXT PRIMARY KEY,
                    request_id TEXT NOT NULL UNIQUE,
                    plant_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    rule_version INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    target_drums INTEGER NOT NULL,
                    total_shipped_drums INTEGER NOT NULL,
                    retained_drums INTEGER NOT NULL,
                    reallocated_drums INTEGER NOT NULL,
                    shortfall_drums INTEGER NOT NULL,
                    lines_json TEXT NOT NULL,
                    quarantine_json TEXT NOT NULL,
                    trial_snapshot_json TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    created_at_utc TEXT NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_writeoff_idempotency_key
                ON writeoff_orders (idempotency_key);
                """
            )

        self.run_write_tx(_setup)

    def run_write_tx(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        with self.lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                result = fn(conn)
                conn.execute("COMMIT;")
                return result
            except BiogasStoreError:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            except (sqlite3.Error, OSError) as exc:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise ReadOnlyStorageError(str(self.db_path), str(exc)) from exc
            finally:
                conn.close()

    def run_read(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        with self.lock:
            conn = self._connect()
            try:
                return fn(conn)
            except (sqlite3.Error, OSError) as exc:
                raise ReadOnlyStorageError(str(self.db_path), str(exc)) from exc
            finally:
                conn.close()

    def export_json_with_fallback(
        self,
        primary_path: Path | str,
        payload: Any,
        fallback_path: Path | str | None = None,
    ) -> dict[str, Any]:
        try:
            meta = atomic_write_json(primary_path, payload)
            meta["used_fallback"] = False
            return meta
        except ReadOnlyStorageError as primary_err:
            if fallback_path is None:
                raise
            meta = atomic_write_json(fallback_path, payload)
            meta["used_fallback"] = True
            meta["primary_error"] = primary_err.to_dict()
            return meta

    def journal_mode(self) -> str:
        def _q(conn: sqlite3.Connection) -> str:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]) if row else "unknown"

        return self.run_read(_q)
