"""SQLite WAL rule persistence, window overlap detection, and DAG cycle validation."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from biogas_strain_recall.core import (
    BioWalStore,
    InvalidGraphCycleError,
    RuleOverlapError,
    StaleRuleVersionError,
    compute_config_hash,
    detect_dependency_cycles,
)
from .contracts import (
    ActivePolicySnapshot,
    INVALIDATED_DOWNSTREAM_MODULES,
    RuleMutationReceipt,
    RulePolicyParams,
    RuleValidationError,
)


def parse_utc_window_bound(raw_ts: str, label: str) -> tuple[datetime, str]:
    """Parse strict offset-aware ISO timestamp for rule effective intervals."""
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        raise RuleValidationError("BSR_INVALID_WINDOW", f"{label} must be an ISO-8601 UTC string")
    normalized = raw_ts.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise RuleValidationError("BSR_INVALID_WINDOW", f"Invalid timestamp for {label}: {raw_ts}") from exc
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise RuleValidationError("BSR_NAIVE_WINDOW_TS", f"{label} lacks timezone designator: {raw_ts}")
    utc_dt = dt.astimezone(timezone.utc)
    return utc_dt, utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def intervals_overlap_half_open(start_a: datetime, end_a: datetime, start_b: datetime, end_b: datetime) -> bool:
    """Return True iff half-open intervals [start_a, end_a) and [start_b, end_b) intersect."""
    return start_a < end_b and start_b < end_a


class RuleRegistryEngine:
    """Transactional rule revision store backed by BioWalStore."""

    def __init__(self, store: BioWalStore, default_config_path: Path | str | None = None) -> None:
        self.store = store
        self.default_config_path = Path(default_config_path) if default_config_path else None
        self._ensure_seeded()

    def _load_seed_policy(self) -> tuple[RulePolicyParams, str, str]:
        if self.default_config_path and self.default_config_path.is_file():
            raw = json.loads(self.default_config_path.read_text(encoding="utf-8"))
            initial = raw.get("initial_policy", raw)
            params = RulePolicyParams.from_dict(initial)
            eff_from = str(initial.get("effective_from_utc", "2026-01-01T00:00:00Z"))
            eff_until = str(initial.get("effective_until_utc", "2027-01-01T00:00:00Z"))
            return params, eff_from, eff_until
        params = RulePolicyParams(
            max_transit_temp_c=10.5,
            max_thermal_excursion_hours=4.0,
            max_transit_duration_hours=72.0,
            min_viability_cfu_ratio=0.65,
            allow_thermophilic_buffer_c=2.0,
            ips_propensity_floor=0.08,
            ips_weight_cap=12.5,
            softmax_temperature=1.0,
            rrf_k=60,
        )
        return params, "2026-01-01T00:00:00Z", "2027-01-01T00:00:00Z"

    def _ensure_seeded(self) -> None:
        params, eff_from, eff_until = self._load_seed_policy()
        canonical = params.to_canonical_dict()
        cfg_hash = compute_config_hash(canonical)
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        def _seed(conn: sqlite3.Connection) -> str:
            row = conn.execute("SELECT active_version, active_config_hash FROM rule_pointer WHERE pointer_id = 1").fetchone()
            if row is not None:
                return str(row["active_config_hash"])
            conn.execute(
                """
                INSERT INTO rule_revisions (
                    version, config_hash, policy_json, effective_from_utc,
                    effective_until_utc, status, parent_version, reason, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (1, cfg_hash, json.dumps(canonical, sort_keys=True), eff_from, eff_until, "ACTIVE", None, "bootstrap_default", now_iso),
            )
            conn.execute(
                """
                INSERT INTO rule_pointer (pointer_id, active_version, active_config_hash, updated_at_utc)
                VALUES (1, ?, ?, ?)
                """,
                (1, cfg_hash, now_iso),
            )
            return cfg_hash

        active_hash = self.store.run_write_tx(_seed)
        self.store.invalidation_hub.bind_config_hash(active_hash, ())

    def get_active_snapshot(self) -> ActivePolicySnapshot:
        def _query(conn: sqlite3.Connection) -> ActivePolicySnapshot:
            ptr = conn.execute("SELECT active_version, active_config_hash FROM rule_pointer WHERE pointer_id = 1").fetchone()
            if ptr is None:
                raise RuleValidationError("BSR_MISSING_POINTER", "Active rule pointer is missing")
            rev = conn.execute(
                "SELECT * FROM rule_revisions WHERE version = ?",
                (int(ptr["active_version"]),),
            ).fetchone()
            if rev is None:
                raise RuleValidationError("BSR_MISSING_REVISION", "Active rule revision record is missing")
            params = RulePolicyParams.from_dict(json.loads(rev["policy_json"]))
            return ActivePolicySnapshot(
                rule_version=int(rev["version"]),
                config_hash=str(rev["config_hash"]),
                effective_from_utc=str(rev["effective_from_utc"]),
                effective_until_utc=str(rev["effective_until_utc"]),
                status=str(rev["status"]),
                reason=str(rev["reason"]),
                params=params,
            )

        snapshot = self.store.run_read(_query)
        self.store.invalidation_hub.bind_config_hash(snapshot.config_hash, ())
        return snapshot

    def list_revisions(self) -> list[dict[str, Any]]:
        def _query(conn: sqlite3.Connection) -> list[dict[str, Any]]:
            ptr = conn.execute("SELECT active_version FROM rule_pointer WHERE pointer_id = 1").fetchone()
            active_ver = int(ptr["active_version"]) if ptr else -1
            rows = conn.execute(
                "SELECT version, config_hash, effective_from_utc, effective_until_utc, status, parent_version, reason, created_at_utc "
                "FROM rule_revisions ORDER BY version ASC"
            ).fetchall()
            return [
                {
                    "version": int(r["version"]),
                    "is_active": int(r["version"]) == active_ver,
                    "config_hash": str(r["config_hash"]),
                    "effective_from_utc": str(r["effective_from_utc"]),
                    "effective_until_utc": str(r["effective_until_utc"]),
                    "status": str(r["status"]),
                    "parent_version": r["parent_version"],
                    "reason": str(r["reason"]),
                    "created_at_utc": str(r["created_at_utc"]),
                }
                for r in rows
            ]

        return self.store.run_read(_query)

    def publish_rule(
        self,
        expected_version: int,
        policy_dict: dict[str, Any],
        effective_from_utc: str,
        effective_until_utc: str,
        reason: str = "policy_update",
        supersede_active: bool = True,
        allow_overlap_audit: bool = False,
        rule_dependency_dag: dict[str, list[str]] | None = None,
    ) -> RuleMutationReceipt:
        if rule_dependency_dag is not None:
            cycles = detect_dependency_cycles(rule_dependency_dag)
            if cycles:
                raise InvalidGraphCycleError(cycles)
        params = RulePolicyParams.from_dict(policy_dict)
        start_dt, start_iso = parse_utc_window_bound(effective_from_utc, "effective_from_utc")
        end_dt, end_iso = parse_utc_window_bound(effective_until_utc, "effective_until_utc")
        if start_dt >= end_dt:
            raise RuleValidationError(
                "BSR_INVALID_WINDOW",
                f"Half-open window requires effective_from_utc < effective_until_utc ({start_iso} >= {end_iso})",
            )
        canonical = params.to_canonical_dict()
        new_hash = compute_config_hash(canonical)
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        def _tx(conn: sqlite3.Connection) -> tuple[int, int, list[dict[str, Any]]]:
            ptr = conn.execute("SELECT active_version FROM rule_pointer WHERE pointer_id = 1").fetchone()
            actual_ver = int(ptr["active_version"]) if ptr else 0
            if actual_ver != expected_version:
                raise StaleRuleVersionError(expected_version=expected_version, actual_version=actual_ver)

            existing_active = conn.execute(
                "SELECT version, effective_from_utc, effective_until_utc, status FROM rule_revisions WHERE status = 'ACTIVE'"
            ).fetchall()
            overlaps: list[dict[str, Any]] = []
            for row in existing_active:
                if supersede_active and int(row["version"]) == actual_ver:
                    continue
                other_start, _ = parse_utc_window_bound(str(row["effective_from_utc"]), "existing_from")
                other_end, _ = parse_utc_window_bound(str(row["effective_until_utc"]), "existing_until")
                if intervals_overlap_half_open(start_dt, end_dt, other_start, other_end):
                    overlaps.append(
                        {
                            "conflicting_version": int(row["version"]),
                            "existing_from_utc": str(row["effective_from_utc"]),
                            "existing_until_utc": str(row["effective_until_utc"]),
                            "proposed_from_utc": start_iso,
                            "proposed_until_utc": end_iso,
                        }
                    )
            if overlaps and not allow_overlap_audit:
                raise RuleOverlapError(
                    f"Proposed effective window [{start_iso}, {end_iso}) overlaps {len(overlaps)} active rule window(s)",
                    detail={"overlaps": overlaps},
                )

            max_row = conn.execute("SELECT COALESCE(MAX(version), 0) AS max_v FROM rule_revisions").fetchone()
            next_ver = int(max_row["max_v"]) + 1
            if supersede_active:
                conn.execute("UPDATE rule_revisions SET status = 'SUPERSEDED' WHERE version = ?", (actual_ver,))
            status_tag = "OVERLAP_AUDITED" if overlaps else "ACTIVE"
            conn.execute(
                """
                INSERT INTO rule_revisions (
                    version, config_hash, policy_json, effective_from_utc,
                    effective_until_utc, status, parent_version, reason, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (next_ver, new_hash, json.dumps(canonical, sort_keys=True), start_iso, end_iso, status_tag, actual_ver, reason, now_iso),
            )
            conn.execute(
                "UPDATE rule_pointer SET active_version = ?, active_config_hash = ?, updated_at_utc = ? WHERE pointer_id = 1",
                (next_ver, new_hash, now_iso),
            )
            conn.execute(
                """
                INSERT INTO invalidation_events (from_version, to_version, config_hash, affected_modules_json, created_at_utc)
                VALUES (?, ?, ?, ?, ?)
                """,
                (actual_ver, next_ver, new_hash, json.dumps(list(INVALIDATED_DOWNSTREAM_MODULES)), now_iso),
            )
            return actual_ver, next_ver, overlaps

        prev_ver, new_ver, overlaps = self.store.run_write_tx(_tx)
        inv = self.store.invalidation_hub.bind_config_hash(new_hash, INVALIDATED_DOWNSTREAM_MODULES)
        return RuleMutationReceipt(
            action="publish",
            previous_version=prev_ver,
            active_version=new_ver,
            config_hash=new_hash,
            invalidated_modules=INVALIDATED_DOWNSTREAM_MODULES,
            evicted_cache_entries=inv["evicted_entries"],
            overlap_conflicts=tuple(overlaps),
        )

    def rollback_rule(
        self,
        expected_version: int,
        target_version: int,
        reason: str = "manual_rollback",
    ) -> RuleMutationReceipt:
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        def _tx(conn: sqlite3.Connection) -> tuple[int, int, str]:
            ptr = conn.execute("SELECT active_version FROM rule_pointer WHERE pointer_id = 1").fetchone()
            actual_ver = int(ptr["active_version"]) if ptr else 0
            if actual_ver != expected_version:
                raise StaleRuleVersionError(expected_version=expected_version, actual_version=actual_ver)
            target_row = conn.execute("SELECT * FROM rule_revisions WHERE version = ?", (target_version,)).fetchone()
            if target_row is None:
                raise RuleValidationError("BSR_TARGET_VERSION_NOT_FOUND", f"Rule version {target_version} does not exist")
            max_row = conn.execute("SELECT COALESCE(MAX(version), 0) AS max_v FROM rule_revisions").fetchone()
            new_ver = int(max_row["max_v"]) + 1
            restored_hash = str(target_row["config_hash"])
            conn.execute("UPDATE rule_revisions SET status = 'ROLLED_BACK_SUPERSEDED' WHERE version = ?", (actual_ver,))
            conn.execute(
                """
                INSERT INTO rule_revisions (
                    version, config_hash, policy_json, effective_from_utc,
                    effective_until_utc, status, parent_version, reason, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_ver,
                    restored_hash,
                    str(target_row["policy_json"]),
                    str(target_row["effective_from_utc"]),
                    str(target_row["effective_until_utc"]),
                    "ACTIVE",
                    target_version,
                    reason,
                    now_iso,
                ),
            )
            conn.execute(
                "UPDATE rule_pointer SET active_version = ?, active_config_hash = ?, updated_at_utc = ? WHERE pointer_id = 1",
                (new_ver, restored_hash, now_iso),
            )
            conn.execute(
                """
                INSERT INTO invalidation_events (from_version, to_version, config_hash, affected_modules_json, created_at_utc)
                VALUES (?, ?, ?, ?, ?)
                """,
                (actual_ver, new_ver, restored_hash, json.dumps(list(INVALIDATED_DOWNSTREAM_MODULES)), now_iso),
            )
            return actual_ver, new_ver, restored_hash

        prev_ver, new_ver, restored_hash = self.store.run_write_tx(_tx)
        inv = self.store.invalidation_hub.bind_config_hash(restored_hash, INVALIDATED_DOWNSTREAM_MODULES)
        return RuleMutationReceipt(
            action="rollback",
            previous_version=prev_ver,
            active_version=new_ver,
            config_hash=restored_hash,
            invalidated_modules=INVALIDATED_DOWNSTREAM_MODULES,
            evicted_cache_entries=inv["evicted_entries"],
            rolled_back_from_target=target_version,
        )
