"""Public service facade for integer drum quota allocation across ranked batches."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Sequence

from biogas_strain_recall.strain_ips_rank.contracts import RankedStrainEntry, StrainRankResult
from .contracts import DrumAllocationPlan
from .hamilton_allocator import allocate_drums_hamilton


class DrumQuotaAllocService:
    """Service allocating integer HDPE culture drums while conserving target totals."""

    def allocate_from_rank_result(
        self,
        rank_result: StrainRankResult,
        target_drums: int,
    ) -> DrumAllocationPlan:
        return allocate_drums_hamilton(
            request_id=rank_result.request_id,
            ranked_entries=rank_result.ranked_entries,
            target_drums=target_drums,
        )

    def allocate_entries(
        self,
        request_id: str,
        ranked_entries: Sequence[RankedStrainEntry],
        target_drums: int,
    ) -> DrumAllocationPlan:
        return allocate_drums_hamilton(
            request_id=request_id,
            ranked_entries=ranked_entries,
            target_drums=target_drums,
        )

    def verify_allocation_invariants(self, plan: DrumAllocationPlan) -> dict[str, Any]:
        sum_lines = sum(line.allocated_drums for line in plan.lines)
        stock_bounds_ok = all(0 <= line.allocated_drums <= line.available_drums for line in plan.lines)
        expected_total = min(plan.target_drums, plan.total_available_drums) if plan.lines else 0
        exact_conservation = (sum_lines == plan.total_allocated_drums == expected_total)
        return {
            "request_id": plan.request_id,
            "stock_bounds_ok": stock_bounds_ok,
            "exact_conservation": exact_conservation,
            "allocated_drums": sum_lines,
            "expected_drums": expected_total,
        }

    def compare_naive_rounding_drift(
        self,
        ranked_entries: Sequence[RankedStrainEntry],
        target_drums: int,
    ) -> dict[str, int]:
        """Diagnostic contrasting naive per-row round() sum against conserved Hamilton sum."""
        naive_sum = 0
        for entry in ranked_entries:
            quota = Decimal(target_drums) * entry.probability_decimal
            naive_sum += min(entry.available_drums, int(quota.to_integral_value()))
        conserved = allocate_drums_hamilton("drift-check", ranked_entries, target_drums)
        return {
            "target_drums": target_drums,
            "naive_round_sum": naive_sum,
            "hamilton_conserved_sum": conserved.total_allocated_drums,
            "drift": naive_sum - conserved.total_allocated_drums,
        }
