"""Public service facade for shipment archiving and config-hash-invalidated ledger queries."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from biogas_strain_recall.bio_rule_vault.contracts import ActivePolicySnapshot
from biogas_strain_recall.core import BioWalStore
from biogas_strain_recall.digester_req_in.contracts import NormalizedDigesterRequest
from biogas_strain_recall.drum_quota_alloc.contracts import DrumAllocationPlan
from biogas_strain_recall.thermal_kill_gate.contracts import ThermalGateOutcome
from .contracts import ShipmentArchiveRecord, ShipmentLedgerSummary
from .shipment_archive import ShipmentArchiveStore


class StrainShipLogService:
    """Service recording fulfillment pools and thermal quarantine tickets with config_hash caching."""

    MODULE_CACHE_NS = "strain_ship_log"

    def __init__(self, store: BioWalStore) -> None:
        self._store = store
        self._archive = ShipmentArchiveStore(store=store)

    def archive_fulfillment(
        self,
        request: NormalizedDigesterRequest,
        policy: ActivePolicySnapshot,
        gate_outcome: ThermalGateOutcome,
        alloc_plan: DrumAllocationPlan,
    ) -> ShipmentArchiveRecord:
        record = self._archive.record_fulfillment(
            request=request,
            policy=policy,
            gate_outcome=gate_outcome,
            alloc_plan=alloc_plan,
        )
        # Purge stale cached summaries for this module when ledger appends
        self._store.invalidation_hub.bind_config_hash(policy.config_hash, ())
        return record

    def get_ledger_summary(
        self,
        active_policy: ActivePolicySnapshot,
        request_id: str | None = None,
        only_active_hash: bool = False,
        limit: int = 50,
        use_cache: bool = True,
    ) -> ShipmentLedgerSummary:
        latest_id = self._latest_ledger_id()
        cache_key = f"{request_id or '*'}|{only_active_hash}|{limit}|{latest_id}|{active_policy.config_hash}"
        if use_cache:
            cached = self._store.invalidation_hub.get_cached(
                self.MODULE_CACHE_NS, cache_key, active_policy.config_hash
            )
            if isinstance(cached, ShipmentLedgerSummary):
                return ShipmentLedgerSummary(
                    active_rule_version=cached.active_rule_version,
                    active_config_hash=cached.active_config_hash,
                    total_records=cached.total_records,
                    active_hash_records=cached.active_hash_records,
                    total_allocated_drums=cached.total_allocated_drums,
                    total_quarantined_drums=cached.total_quarantined_drums,
                    quarantine_ticket_count=cached.quarantine_ticket_count,
                    records=cached.records,
                    cache_hit=True,
                )

        summary = self._archive.query_ledger(
            active_policy=active_policy,
            request_id=request_id,
            only_active_hash=only_active_hash,
            limit=limit,
        )
        if use_cache:
            self._store.invalidation_hub.put_cached(
                self.MODULE_CACHE_NS, cache_key, active_policy.config_hash, summary
            )
        return summary

    def _latest_ledger_id(self) -> int:
        row = self._store.run_read(
            lambda conn: conn.execute("SELECT COALESCE(MAX(ledger_id), 0) AS max_id FROM shipment_ledger").fetchone()
        )
        return int(row["max_id"]) if row else 0

    def export_ledger(
        self,
        active_policy: ActivePolicySnapshot,
        primary_path: Path | str,
        fallback_path: Path | str | None = None,
        only_active_hash: bool = False,
    ) -> dict[str, Any]:
        summary = self.get_ledger_summary(
            active_policy=active_policy,
            only_active_hash=only_active_hash,
            use_cache=False,
        )
        export_meta = self._archive.export_snapshot_json(
            summary=summary,
            primary_path=primary_path,
            fallback_path=fallback_path,
        )
        return {
            "export": export_meta,
            "summary": summary.to_dict(),
        }
