"""SQLite WAL shipment & quarantine archival and atomic JSON snapshot export."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from biogas_strain_recall.bio_rule_vault.contracts import ActivePolicySnapshot
from biogas_strain_recall.core import BioWalStore
from biogas_strain_recall.digester_req_in.contracts import NormalizedDigesterRequest
from biogas_strain_recall.drum_quota_alloc.contracts import DrumAllocationPlan
from biogas_strain_recall.thermal_kill_gate.contracts import ThermalGateOutcome
from .contracts import ShipmentArchiveRecord, ShipmentLedgerSummary


def _derive_outcome_status(gate_outcome: ThermalGateOutcome, alloc_plan: DrumAllocationPlan) -> str:
    if gate_outcome.status == "EMPTY_RECALL_POOL":
        return "EMPTY_RECALL_POOL"
    if gate_outcome.status == "ALL_BATCHES_QUARANTINED":
        return "QUARANTINE_ONLY_NO_SHIPMENT"
    if alloc_plan.status == "PARTIAL_STOCK_SHORTFALL":
        return "LIVE_POOL_PARTIAL_SHIPMENT"
    if alloc_plan.total_allocated_drums > 0:
        return "LIVE_POOL_FULL_SHIPMENT"
    return alloc_plan.status


class ShipmentArchiveStore:
    """Persistent archival engine for live-culture pools and inactivation isolation tickets."""

    def __init__(self, store: BioWalStore) -> None:
        self.store = store

    def record_fulfillment(
        self,
        request: NormalizedDigesterRequest,
        policy: ActivePolicySnapshot,
        gate_outcome: ThermalGateOutcome,
        alloc_plan: DrumAllocationPlan,
    ) -> ShipmentArchiveRecord:
        outcome_status = _derive_outcome_status(gate_outcome, alloc_plan)
        live_pool = [line.to_dict() for line in alloc_plan.lines if line.allocated_drums > 0]
        quarantined = [ticket.to_dict() for ticket in gate_outcome.quarantined]
        alloc_summary = {
            "target_drums": alloc_plan.target_drums,
            "total_available_drums": alloc_plan.total_available_drums,
            "total_allocated_drums": alloc_plan.total_allocated_drums,
            "shortfall_drums": alloc_plan.shortfall_drums,
            "conservation_verified": alloc_plan.conservation_verified,
            "allocation_status": alloc_plan.status,
        }
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        def _insert(conn: sqlite3.Connection) -> int:
            cur = conn.execute(
                """
                INSERT INTO shipment_ledger (
                    request_id, plant_id, rule_version, config_hash, outcome_status,
                    live_pool_json, quarantine_json, allocation_json, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    request.request_id,
                    request.plant_id,
                    policy.rule_version,
                    policy.config_hash,
                    outcome_status,
                    json.dumps(live_pool, ensure_ascii=False),
                    json.dumps(quarantined, ensure_ascii=False),
                    json.dumps(alloc_summary, ensure_ascii=False),
                    now_iso,
                ),
            )
            return int(cur.lastrowid)

        ledger_id = self.store.run_write_tx(_insert)
        # Invalidate cached ledger summaries matching current config_hash after new append
        self.store.invalidation_hub.bind_config_hash(policy.config_hash, ())
        return ShipmentArchiveRecord(
            ledger_id=ledger_id,
            request_id=request.request_id,
            plant_id=request.plant_id,
            rule_version=policy.rule_version,
            config_hash=policy.config_hash,
            outcome_status=outcome_status,
            live_pool=live_pool,
            quarantine_tickets=quarantined,
            allocation_summary=alloc_summary,
            created_at_utc=now_iso,
        )

    def query_ledger(
        self,
        active_policy: ActivePolicySnapshot,
        request_id: str | None = None,
        only_active_hash: bool = False,
        limit: int = 50,
    ) -> ShipmentLedgerSummary:
        def _select(conn: sqlite3.Connection) -> list[ShipmentArchiveRecord]:
            clauses: list[str] = []
            params: list[Any] = []
            if request_id:
                clauses.append("request_id = ?")
                params.append(request_id)
            if only_active_hash:
                clauses.append("config_hash = ?")
                params.append(active_policy.config_hash)
            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            params.append(max(1, min(500, int(limit))))
            rows = conn.execute(
                f"SELECT * FROM shipment_ledger {where_sql} ORDER BY ledger_id DESC LIMIT ?",
                tuple(params),
            ).fetchall()
            records: list[ShipmentArchiveRecord] = []
            for row in rows:
                records.append(
                    ShipmentArchiveRecord(
                        ledger_id=int(row["ledger_id"]),
                        request_id=str(row["request_id"]),
                        plant_id=str(row["plant_id"]),
                        rule_version=int(row["rule_version"]),
                        config_hash=str(row["config_hash"]),
                        outcome_status=str(row["outcome_status"]),
                        live_pool=json.loads(row["live_pool_json"]),
                        quarantine_tickets=json.loads(row["quarantine_json"]),
                        allocation_summary=json.loads(row["allocation_json"]),
                        created_at_utc=str(row["created_at_utc"]),
                    )
                )
            return records

        records = self.store.run_read(_select)
        active_hash_count = sum(1 for r in records if r.config_hash == active_policy.config_hash)
        total_alloc = sum(int(r.allocation_summary.get("total_allocated_drums", 0)) for r in records)
        total_q_drums = sum(
            sum(int(t.get("quarantined_drums", 0)) for t in r.quarantine_tickets)
            for r in records
        )
        total_q_tickets = sum(len(r.quarantine_tickets) for r in records)
        return ShipmentLedgerSummary(
            active_rule_version=active_policy.rule_version,
            active_config_hash=active_policy.config_hash,
            total_records=len(records),
            active_hash_records=active_hash_count,
            total_allocated_drums=total_alloc,
            total_quarantined_drums=total_q_drums,
            quarantine_ticket_count=total_q_tickets,
            records=tuple(records),
            cache_hit=False,
        )

    def export_snapshot_json(
        self,
        summary: ShipmentLedgerSummary,
        primary_path: Path | str,
        fallback_path: Path | str | None = None,
    ) -> dict[str, Any]:
        payload = summary.to_dict()
        return self.store.export_json_with_fallback(
            primary_path=primary_path,
            payload=payload,
            fallback_path=fallback_path,
        )
