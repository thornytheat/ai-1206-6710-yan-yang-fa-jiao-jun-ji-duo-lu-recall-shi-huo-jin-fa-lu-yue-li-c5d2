"""Shipment confirmation engine: retain prepared drums, re-recall deficits, deduct stock atomically."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from typing import Any, Sequence

from biogas_strain_recall.bio_rule_vault.contracts import ActivePolicySnapshot
from biogas_strain_recall.core.bio_wal_store import utc_now_iso
from biogas_strain_recall.culture_tri_hit.contracts import StrainBatchRecord
from biogas_strain_recall.digester_req_in.contracts import NormalizedDigesterRequest
from biogas_strain_recall.strain_ips_rank.contracts import RankedStrainEntry
from biogas_strain_recall.thermal_kill_gate.contracts import EligibleCultureCandidate
from .contracts import StockBatchBalance, TrialAllocationPlan, WriteOffLine, WriteOffOrder
from .fulfillment_store import FulfillmentStore

SOURCE_RETAINED = "RETAINED"
SOURCE_RETAINED_PARTIAL = "RETAINED_PARTIAL"
SOURCE_REALLOCATED = "REALLOCATED"


@dataclass(frozen=True)
class RetentionDecision:
    """Per-trial-batch decision describing which prepared drums survive current stock and rules."""

    batch_id: str
    consortium_name: str
    regime: str
    trial_drums: int
    retained_drums: int
    eligible_now: bool
    available_drums: int
    source: str
    lost_drums: int


def build_writeoff_no(request_id: str) -> str:
    digest = hashlib.sha256(f"writeoff:{request_id}".encode("utf-8")).hexdigest()[:12].upper()
    return f"WO-{digest}"


class FulfillmentConfirmEngine:
    """Domain engine deciding retained vs re-recalled drums and assembling write-off vouchers."""

    def __init__(
        self,
        *,
        req_service: Any,
        tri_hit: Any,
        thermal_gate: Any,
        ips_rank: Any,
        drum_alloc: Any,
        fulfillment_store: FulfillmentStore,
    ) -> None:
        self._req_service = req_service
        self._tri_hit = tri_hit
        self._thermal_gate = thermal_gate
        self._ips_rank = ips_rank
        self._drum_alloc = drum_alloc
        self._store = fulfillment_store

    # ----------------------------------------------------------- public steps

    def plan_retention(
        self,
        trial: TrialAllocationPlan,
        gate_outcome: Any,
        balances: dict[str, StockBatchBalance],
        catalog: Sequence[StrainBatchRecord] = (),
    ) -> tuple[list[RetentionDecision], list[dict[str, Any]], int]:
        """Decide which prepared drums stay; everything else becomes a re-recall deficit.

        Re-runs the current thermal/expiry prohibition rules on every trial batch so newly
        banned drums are released instead of shipped, then clips surviving lines to the
        warehouse remainder without reshuffling the prepared allocation.
        """
        catalog_map = {batch.batch_id: batch for batch in catalog}
        decisions: list[RetentionDecision] = []
        quarantine_tickets: list[dict[str, Any]] = [t.to_dict() for t in gate_outcome.quarantined]
        eligible_ids = {c.recall_candidate.batch.batch_id for c in gate_outcome.eligible}
        trial_lines = trial.alloc_plan.get("lines", [])

        for line in trial_lines:
            trial_drums = int(line.get("allocated_drums", 0))
            if trial_drums <= 0:
                continue
            batch_id = str(line["batch_id"])
            catalog_batch = catalog_map.get(batch_id)
            consortium = (
                catalog_batch.consortium_name
                if catalog_batch is not None
                else str(line.get("consortium_name", ""))
            )
            regime = catalog_batch.regime if catalog_batch is not None else str(line.get("regime", "unknown"))
            balance = balances.get(batch_id)
            available = balance.available_drums if balance is not None else 0
            eligible_now = batch_id in eligible_ids
            if not eligible_now:
                retained = 0
                source = SOURCE_REALLOCATED
            elif available <= 0:
                retained = 0
                source = SOURCE_REALLOCATED
            else:
                retained = min(trial_drums, available)
                source = SOURCE_RETAINED if retained == trial_drums else SOURCE_RETAINED_PARTIAL
            decisions.append(
                RetentionDecision(
                    batch_id=batch_id,
                    consortium_name=consortium,
                    regime=regime,
                    trial_drums=trial_drums,
                    retained_drums=retained,
                    eligible_now=eligible_now,
                    available_drums=available,
                    source=source,
                    lost_drums=trial_drums - retained,
                )
            )
        deficit = sum(d.lost_drums for d in decisions)
        return decisions, quarantine_tickets, deficit

    def reallocate_deficit(
        self,
        request: NormalizedDigesterRequest,
        policy: ActivePolicySnapshot,
        batches: Sequence[StrainBatchRecord],
        balances: dict[str, StockBatchBalance],
        decisions: Sequence[RetentionDecision],
        deficit_drums: int,
    ) -> tuple[list[RankedStrainEntry], Any, Any, Any]:
        """Re-run the full recall -> current prohibition gate -> IPS -> Hamilton path for the deficit."""
        recall_res = self._tri_hit.recall(
            request=request,
            batches=batches,
            top_k=len(batches) if batches else 20,
            rrf_k_override=policy.params.rrf_k,
        )
        gate_res = self._thermal_gate.evaluate(
            request=request,
            candidates=recall_res.candidates,
            policy=policy,
            use_cache=False,
        )
        retained_by_batch = {d.batch_id: d.retained_drums for d in decisions}
        adjusted_candidates: list[EligibleCultureCandidate] = []
        for eligible in gate_res.eligible:
            batch_id = eligible.recall_candidate.batch.batch_id
            balance = balances.get(batch_id)
            current_available = balance.available_drums if balance is not None else 0
            headroom = max(0, current_available - retained_by_batch.get(batch_id, 0))
            if headroom <= 0:
                continue
            adjusted_batch = replace(
                eligible.recall_candidate.batch,
                available_drums=headroom,
            )
            adjusted_recall = replace(eligible.recall_candidate, batch=adjusted_batch)
            adjusted_candidates.append(replace(eligible, recall_candidate=adjusted_recall))

        rank_res = self._ips_rank.rank_single(
            request_id=request.request_id,
            eligible_candidates=tuple(adjusted_candidates),
            policy=policy,
            use_cache=False,
        )
        alloc_plan = self._drum_alloc.allocate_from_rank_result(
            rank_result=rank_res,
            target_drums=deficit_drums,
        )
        return list(rank_res.ranked_entries), gate_res, rank_res, alloc_plan

    def assemble_order(
        self,
        *,
        request: NormalizedDigesterRequest,
        policy: ActivePolicySnapshot,
        trial: TrialAllocationPlan,
        decisions: Sequence[RetentionDecision],
        realloc_plan: Any,
        gate_res: Any,
        balances_before: dict[str, StockBatchBalance],
        balances_after: dict[str, int],
        idempotency_key: str,
    ) -> WriteOffOrder:
        """Merge retained and re-recalled drums into one reconciled write-off voucher."""
        lines: list[WriteOffLine] = []
        realloc_by_batch = {
            str(line.batch_id): int(line.allocated_drums) for line in realloc_plan.lines
        }
        seen: set[str] = set()
        for decision in decisions:
            seen.add(decision.batch_id)
            reallocated = realloc_by_batch.pop(decision.batch_id, 0)
            shipped = decision.retained_drums + reallocated
            before = (
                balances_before[decision.batch_id].available_drums
                if decision.batch_id in balances_before
                else 0
            )
            source = decision.source
            if reallocated > 0 and decision.retained_drums > 0:
                source = SOURCE_RETAINED_PARTIAL
            elif reallocated > 0:
                source = SOURCE_REALLOCATED
            lines.append(
                WriteOffLine(
                    batch_id=decision.batch_id,
                    consortium_name=decision.consortium_name,
                    regime=decision.regime,
                    trial_allocated_drums=decision.trial_drums,
                    shipped_drums=shipped,
                    retained_drums=decision.retained_drums,
                    reallocated_drums=reallocated,
                    source=source,
                    available_before=before,
                    available_after=balances_after.get(decision.batch_id, before),
                )
            )
        for batch_id, reallocated in realloc_by_batch.items():
            if reallocated <= 0 or batch_id in seen:
                continue
            ranked_meta = self._find_batch_meta(gate_res, batch_id)
            before = (
                balances_before[batch_id].available_drums
                if batch_id in balances_before
                else 0
            )
            lines.append(
                WriteOffLine(
                    batch_id=batch_id,
                    consortium_name=ranked_meta[0],
                    regime=ranked_meta[1],
                    trial_allocated_drums=0,
                    shipped_drums=reallocated,
                    retained_drums=0,
                    reallocated_drums=reallocated,
                    source=SOURCE_REALLOCATED,
                    available_before=before,
                    available_after=balances_after.get(batch_id, before),
                )
            )

        lines.sort(key=lambda item: item.batch_id)
        total_shipped = sum(line.shipped_drums for line in lines)
        retained_total = sum(line.retained_drums for line in lines)
        reallocated_total = sum(line.reallocated_drums for line in lines)
        status = "WRITTEN_OFF_FULL" if total_shipped == request.target_drums else "WRITTEN_OFF_PARTIAL"
        return WriteOffOrder(
            writeoff_no=build_writeoff_no(request.request_id),
            request_id=request.request_id,
            plant_id=request.plant_id,
            status=status,
            rule_version=policy.rule_version,
            config_hash=policy.config_hash,
            target_drums=request.target_drums,
            total_shipped_drums=total_shipped,
            retained_drums=retained_total,
            reallocated_drums=reallocated_total,
            shortfall_drums=request.target_drums - total_shipped,
            lines=tuple(lines),
            quarantine_tickets=tuple(t.to_dict() for t in gate_res.quarantined),
            trial_snapshot={
                "trial_rule_version": trial.rule_version,
                "trial_config_hash": trial.config_hash,
                "trial_status": trial.status,
                "trial_created_at_utc": trial.created_at_utc,
                "trial_allocation": trial.alloc_plan,
            },
            idempotency_key=idempotency_key,
            created_at_utc=utc_now_iso(),
        )

    # ------------------------------------------------------------- helpers

    @staticmethod
    def _find_batch_meta(gate_res: Any, batch_id: str) -> tuple[str, str]:
        for eligible in gate_res.eligible:
            if eligible.recall_candidate.batch.batch_id == batch_id:
                batch = eligible.recall_candidate.batch
                return batch.consortium_name, batch.regime
        for ticket in gate_res.quarantined:
            if ticket.batch_id == batch_id:
                return ticket.consortium_name, "unknown"
        return "", "unknown"
