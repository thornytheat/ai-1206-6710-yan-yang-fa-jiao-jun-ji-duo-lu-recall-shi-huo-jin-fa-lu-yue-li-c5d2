"""Capacity-constrained Hamilton largest-remainder integer drum allocator."""

from __future__ import annotations

from decimal import Decimal, localcontext
from typing import Sequence

from biogas_strain_recall.strain_ips_rank.contracts import RankedStrainEntry
from .contracts import DrumAllocationLine, DrumAllocationPlan

QUOTA_QUANTUM = Decimal("1e-12")


def allocate_drums_hamilton(
    request_id: str,
    ranked_entries: Sequence[RankedStrainEntry],
    target_drums: int,
) -> DrumAllocationPlan:
    """Allocate integer drums via Hamilton largest-remainder with stock capacity caps."""
    if target_drums <= 0 or not ranked_entries:
        return DrumAllocationPlan(
            request_id=request_id,
            status="NO_ELIGIBLE_DRUMS",
            target_drums=max(0, int(target_drums)),
            total_available_drums=sum(max(0, e.available_drums) for e in ranked_entries),
            total_allocated_drums=0,
            shortfall_drums=max(0, int(target_drums)),
            conservation_verified=True,
            lines=(),
        )

    n = len(ranked_entries)
    caps = [max(0, int(entry.available_drums)) for entry in ranked_entries]
    total_available = sum(caps)
    if total_available == 0:
        return DrumAllocationPlan(
            request_id=request_id,
            status="ZERO_STOCK_AVAILABLE",
            target_drums=target_drums,
            total_available_drums=0,
            total_allocated_drums=0,
            shortfall_drums=target_drums,
            conservation_verified=True,
            lines=(),
        )

    weights = [
        entry.probability_decimal if entry.probability_decimal > Decimal("0") else Decimal("1e-18")
        for entry in ranked_entries
    ]
    allocated = [0] * n
    last_exact_quotas = [Decimal("0")] * n
    last_remainders = [Decimal("0")] * n
    remaining_target = min(int(target_drums), total_available)

    with localcontext() as ctx:
        ctx.prec = 50
        while remaining_target > 0:
            active_indices = [i for i in range(n) if allocated[i] < caps[i]]
            if not active_indices:
                break
            weight_sum = sum(weights[i] for i in active_indices)
            if weight_sum <= Decimal("0"):
                weight_sum = Decimal(len(active_indices))
                eff_weights = {i: Decimal("1") for i in active_indices}
            else:
                eff_weights = {i: weights[i] for i in active_indices}

            pass_floor_sum = 0
            remainder_pool: list[tuple[Decimal, Decimal, str, int]] = []
            for idx in active_indices:
                headroom = caps[idx] - allocated[idx]
                exact_q = (Decimal(remaining_target) * eff_weights[idx] / weight_sum).quantize(QUOTA_QUANTUM)
                last_exact_quotas[idx] = exact_q
                raw_floor = int(exact_q)
                assigned_floor = min(headroom, raw_floor)
                allocated[idx] += assigned_floor
                pass_floor_sum += assigned_floor
                if allocated[idx] < caps[idx]:
                    rem = exact_q - Decimal(raw_floor)
                    last_remainders[idx] = rem
                    remainder_pool.append((rem, weights[idx], ranked_entries[idx].batch_id, idx))
                else:
                    last_remainders[idx] = Decimal("0")

            remaining_target -= pass_floor_sum
            if remaining_target <= 0:
                break

            remainder_pool.sort(key=lambda item: (-item[0], -item[1], item[2]))
            progress = pass_floor_sum
            for _, _, _, idx in remainder_pool:
                if remaining_target <= 0:
                    break
                if allocated[idx] < caps[idx]:
                    allocated[idx] += 1
                    remaining_target -= 1
                    progress += 1
            if progress == 0:
                break

    total_allocated = sum(allocated)
    expected_total = min(int(target_drums), total_available)
    shortfall = max(0, int(target_drums) - total_allocated)
    conservation_ok = total_allocated == expected_total

    total_w = sum(weights, Decimal("0"))
    lines: list[DrumAllocationLine] = []
    for idx, entry in enumerate(ranked_entries):
        share_w = (weights[idx] / total_w).quantize(QUOTA_QUANTUM) if total_w > Decimal("0") else Decimal("0")
        lines.append(
            DrumAllocationLine(
                batch_id=entry.batch_id,
                consortium_name=entry.consortium_name,
                rank=entry.rank,
                available_drums=caps[idx],
                allocated_drums=allocated[idx],
                share_weight_decimal=share_w,
                exact_quota_decimal=last_exact_quotas[idx],
                remainder_decimal=last_remainders[idx],
                capped_by_stock=allocated[idx] >= caps[idx] and caps[idx] > 0,
            )
        )

    status = "FULL_QUOTA_CONSERVED" if shortfall == 0 else "PARTIAL_STOCK_SHORTFALL"
    return DrumAllocationPlan(
        request_id=request_id,
        status=status,
        target_drums=int(target_drums),
        total_available_drums=total_available,
        total_allocated_drums=total_allocated,
        shortfall_drums=shortfall,
        conservation_verified=conservation_ok,
        lines=tuple(lines),
    )
