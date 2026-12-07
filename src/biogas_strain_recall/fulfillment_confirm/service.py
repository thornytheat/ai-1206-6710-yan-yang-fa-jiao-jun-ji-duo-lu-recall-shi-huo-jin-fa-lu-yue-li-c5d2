"""Public facade for trial-plan persistence and idempotent, stock-conserving shipment confirmation."""

from __future__ import annotations

import sqlite3
from typing import Any, Callable, Sequence

from biogas_strain_recall.bio_rule_vault.contracts import ActivePolicySnapshot
from biogas_strain_recall.core import BioWalStore
from biogas_strain_recall.culture_tri_hit.contracts import StrainBatchRecord
from biogas_strain_recall.drum_quota_alloc.contracts import DrumAllocationPlan
from .confirm_engine import FulfillmentConfirmEngine, build_writeoff_no
from .contracts import (
    StockReconciliationSummary,
    TrialAllocationPlan,
    WriteOffOrder,
)
from .fulfillment_store import FulfillmentStore


class FulfillmentConfirmService:
    """Service owning trial plans, warehouse stock, and idempotent write-off confirmations."""

    def __init__(
        self,
        *,
        store: BioWalStore,
        req_service: Any,
        rule_vault: Any,
        tri_hit: Any,
        thermal_gate: Any,
        ips_rank: Any,
        drum_alloc: Any,
    ) -> None:
        self._store = store
        self._req_service = req_service
        self._rule_vault = rule_vault
        self._tri_hit = tri_hit
        self._thermal_gate = thermal_gate
        self._ips_rank = ips_rank
        self._drum_alloc = drum_alloc
        self.persistence = FulfillmentStore(store=store)
        self._engine = FulfillmentConfirmEngine(
            req_service=req_service,
            tri_hit=tri_hit,
            thermal_gate=thermal_gate,
            ips_rank=ips_rank,
            drum_alloc=drum_alloc,
            fulfillment_store=self.persistence,
        )

    # ----------------------------------------------------------------- trials

    def persist_trial(
        self,
        *,
        request_payload: dict[str, Any],
        custom_batches: list[dict[str, Any]] | None,
        alloc_plan: Any,
        gate_outcome: Any,
        policy: ActivePolicySnapshot,
    ) -> TrialAllocationPlan:
        """Persist a trial allocation. Trial plans never touch warehouse stock."""
        return self.persistence.save_trial(
            request_payload=request_payload,
            custom_batches=custom_batches,
            alloc_plan=alloc_plan.to_dict(),
            gate_outcome=gate_outcome.to_dict(),
            rule_version=policy.rule_version,
            config_hash=policy.config_hash,
        )

    def get_trial(self, request_id: str) -> TrialAllocationPlan | None:
        return self.persistence.get_trial(request_id)

    def get_writeoff(self, request_id: str) -> WriteOffOrder | None:
        return self.persistence.get_writeoff(request_id)

    # ------------------------------------------------------------------ stock

    def initialize_stock_from_catalog(
        self, batches: Sequence[StrainBatchRecord | dict[str, Any]]
    ) -> None:
        raw = [b.to_dict() if isinstance(b, StrainBatchRecord) else dict(b) for b in batches]
        self.persistence.ensure_stock_initialized(raw)

    def stock_summary(self) -> StockReconciliationSummary:
        return self.persistence.stock_summary()

    # -------------------------------------------------------------- confirm

    def confirm_shipment(
        self,
        request_id: str,
        *,
        default_batches_provider: Callable[[], Sequence[StrainBatchRecord]],
        idempotency_key: str | None = None,
    ) -> WriteOffOrder:
        """Confirm a persisted trial into a write-off order inside one BEGIN IMMEDIATE transaction.

        Retrying with the same request_id returns the original order and never deducts twice:
        the idempotency lookup happens inside the same serialized write transaction.
        """
        idempotency_key = idempotency_key or request_id

        def _tx(conn: sqlite3.Connection) -> WriteOffOrder:
            # Idempotency first: a lost receipt retry must replay the original voucher untouched.
            existing = self.persistence.tx_get_writeoff(conn, request_id)
            if existing is None and idempotency_key != request_id:
                existing = self.persistence.tx_get_writeoff_by_idempotency_key(conn, idempotency_key)
            if existing is not None:
                return existing

            trial = self.persistence.tx_get_trial(conn, request_id)
            policy = self._rule_vault.current_policy()
            request = self._req_service.ingest_single(trial.request_payload)

            catalog = (
                tuple(StrainBatchRecord.from_dict(item) for item in trial.custom_batches)
                if trial.custom_batches is not None
                else tuple(default_batches_provider())
            )
            self._ensure_catalog_balances(conn, catalog)
            balances_before = self.persistence.tx_fetch_balances(conn)

            # Re-evaluate current prohibition/expiry rules against every recalled batch.
            recall_res = self._tri_hit.recall(
                request=request,
                batches=catalog,
                top_k=len(catalog) if catalog else 20,
                rrf_k_override=policy.params.rrf_k,
            )
            gate_res = self._thermal_gate.evaluate(
                request=request,
                candidates=recall_res.candidates,
                policy=policy,
                use_cache=False,
            )

            decisions, _, deficit = self._engine.plan_retention(
                trial=trial,
                gate_outcome=gate_res,
                balances=balances_before,
                catalog=catalog,
            )

            if deficit <= 0:
                realloc_plan = DrumAllocationPlan(
                    request_id=request.request_id,
                    status="NO_DEFICIT",
                    target_drums=0,
                    total_available_drums=0,
                    total_allocated_drums=0,
                    shortfall_drums=0,
                    conservation_verified=True,
                    lines=(),
                )
            else:
                _, gate_res, _, realloc_plan = self._engine.reallocate_deficit(
                    request=request,
                    policy=policy,
                    batches=catalog,
                    balances=balances_before,
                    decisions=decisions,
                    deficit_drums=deficit,
                )

            deductions = self._collect_deductions(decisions, realloc_plan)
            writeoff_no = build_writeoff_no(request.request_id)
            balances_after = self.persistence.tx_deduct(
                conn,
                request_id=request.request_id,
                writeoff_no=writeoff_no,
                deductions=deductions,
            )
            order = self._engine.assemble_order(
                request=request,
                policy=policy,
                trial=trial,
                decisions=decisions,
                realloc_plan=realloc_plan,
                gate_res=gate_res,
                balances_before=balances_before,
                balances_after=balances_after,
                idempotency_key=idempotency_key,
            )
            self.persistence.tx_insert_writeoff(conn, order)
            self.persistence.tx_mark_trial_confirmed(conn, request.request_id)
            return order

        return self._store.run_write_tx(_tx)

    def _ensure_catalog_balances(
        self,
        conn: sqlite3.Connection,
        catalog: Sequence[StrainBatchRecord],
    ) -> None:
        from biogas_strain_recall.core.bio_wal_store import utc_now_iso

        now_iso = utc_now_iso()
        existing = {
            str(row["batch_id"])
            for row in conn.execute("SELECT batch_id FROM strain_stock_ledger").fetchall()
        }
        for batch in catalog:
            if batch.batch_id in existing:
                continue
            conn.execute(
                """
                INSERT OR IGNORE INTO strain_stock_ledger (
                    batch_id, consortium_name, regime, initial_drums,
                    available_drums, reserved_drums, shipped_drums, updated_at_utc
                ) VALUES (?, ?, ?, ?, ?, 0, 0, ?)
                """,
                (
                    batch.batch_id,
                    batch.consortium_name,
                    batch.regime,
                    batch.available_drums,
                    batch.available_drums,
                    now_iso,
                ),
            )

    @staticmethod
    def _collect_deductions(decisions: Sequence[Any], realloc_plan: Any) -> dict[str, int]:
        deductions: dict[str, int] = {}
        for decision in decisions:
            deductions[decision.batch_id] = decision.retained_drums
        for line in realloc_plan.lines:
            deductions[line.batch_id] = deductions.get(line.batch_id, 0) + int(
                line.allocated_drums
            )
        return {batch_id: drums for batch_id, drums in deductions.items() if drums > 0}
