"""Clipped IPS scoring, masked Welford normalization, and shifted Decimal LogSumExp/Softmax."""

from __future__ import annotations

import math
from decimal import Decimal, ROUND_HALF_UP, localcontext
from typing import Sequence

from biogas_strain_recall.bio_rule_vault.contracts import ActivePolicySnapshot
from biogas_strain_recall.thermal_kill_gate.contracts import EligibleCultureCandidate
from .contracts import RankedStrainEntry, StrainRankResult

PROB_QUANTUM = Decimal("1e-18")


def welford_standardize_masked(values: Sequence[float], mask: Sequence[bool], eps: float = 1e-9) -> list[float]:
    """Single-pass Welford mean/variance normalization over masked active positions only."""
    count = 0
    mean = 0.0
    m2 = 0.0
    for val, is_valid in zip(values, mask):
        if not is_valid:
            continue
        count += 1
        delta = val - mean
        mean += delta / float(count)
        delta2 = val - mean
        m2 += delta * delta2
    if count <= 1:
        return [0.0 for _ in values]
    variance = max(0.0, m2 / float(count))
    denom = math.sqrt(variance + eps)
    return [((val - mean) / denom) if is_valid else 0.0 for val, is_valid in zip(values, mask)]


def shifted_logsumexp_and_decimal_softmax(
    logits: Sequence[float],
    mask: Sequence[bool] | None = None,
    temperature: float = 1.0,
) -> tuple[float, list[Decimal]]:
    """Compute overflow-safe shifted LogSumExp and exact-unity Decimal softmax over active entries."""
    if not logits:
        return 0.0, []
    active_mask = list(mask) if mask is not None else [True] * len(logits)
    if len(active_mask) != len(logits):
        raise ValueError("mask length must match logits length")
    active_indices = [idx for idx, flag in enumerate(active_mask) if flag]
    if not active_indices:
        return 0.0, [Decimal("0") for _ in logits]

    temp = max(1e-6, float(temperature))
    scaled = [float(logits[idx]) / temp for idx in active_indices]
    if any(not math.isfinite(x) for x in scaled):
        raise ValueError("Non-finite logit encountered at unmasked position")

    max_val = max(scaled)
    shifted_exps = [math.exp(x - max_val) for x in scaled]
    lse_val = max_val + math.log(sum(shifted_exps))

    with localcontext() as ctx:
        ctx.prec = 60
        max_dec = Decimal(str(max_val))
        dec_exps: list[Decimal] = []
        for val in scaled:
            diff_dec = Decimal(str(val)) - max_dec
            if diff_dec < Decimal("-2500"):
                dec_exps.append(Decimal("0"))
            else:
                dec_exps.append(diff_dec.exp())
        total_exp = sum(dec_exps)
        if total_exp <= Decimal("0"):
            uniform = (Decimal("1") / Decimal(len(active_indices))).quantize(PROB_QUANTUM, rounding=ROUND_HALF_UP)
            probs_active = [uniform for _ in active_indices]
        else:
            probs_active = [
                (item / total_exp).quantize(PROB_QUANTUM, rounding=ROUND_HALF_UP)
                for item in dec_exps
            ]
        residual = Decimal("1") - sum(probs_active)
        if residual != Decimal("0") and probs_active:
            peak_pos = max(range(len(probs_active)), key=lambda i: (probs_active[i], -i))
            probs_active[peak_pos] = probs_active[peak_pos] + residual

    full_probs = [Decimal("0") for _ in logits]
    for pos, prob in zip(active_indices, probs_active):
        full_probs[pos] = prob
    return lse_val, full_probs


def compute_clipped_ips(
    observed_propensity: float,
    historical_conversion: float,
    propensity_floor: float,
    weight_cap: float,
) -> tuple[float, float, float]:
    """Return (clipped_propensity, capped_ips_weight, ips_debiased_utility)."""
    safe_obs = max(0.0, float(observed_propensity))
    clipped = max(safe_obs, float(propensity_floor))
    raw_weight = 1.0 / clipped
    capped_weight = min(raw_weight, float(weight_cap))
    utility = max(0.0, float(historical_conversion)) * capped_weight
    return clipped, capped_weight, utility


def rank_eligible_strains(
    request_id: str,
    candidates: Sequence[EligibleCultureCandidate | None],
    policy: ActivePolicySnapshot,
    mask: Sequence[bool] | None = None,
    logit_weights: dict[str, float] | None = None,
) -> StrainRankResult:
    """Rank masked eligible live-culture batches using per-request IPS + shifted softmax."""
    if not candidates:
        return StrainRankResult(
            request_id=request_id,
            status="EMPTY_ELIGIBLE_POOL",
            rule_version=policy.rule_version,
            config_hash=policy.config_hash,
            probability_sum_decimal=Decimal("0"),
            ranked_entries=(),
            cache_hit=False,
        )

    effective_mask = list(mask) if mask is not None else [c is not None for c in candidates]
    if len(effective_mask) != len(candidates):
        raise ValueError("mask length must equal candidates length")

    active_positions = [i for i, (c, m) in enumerate(zip(candidates, effective_mask)) if m and c is not None]
    if not active_positions:
        return StrainRankResult(
            request_id=request_id,
            status="ALL_MASKED_PADDING",
            rule_version=policy.rule_version,
            config_hash=policy.config_hash,
            probability_sum_decimal=Decimal("0"),
            ranked_entries=(),
            cache_hit=False,
        )

    weights = logit_weights or {
        "rrf_fusion": 3.40,
        "ips_utility": 2.10,
        "viability_margin": 1.65,
        "load_headroom": 1.25,
    }
    params = policy.params

    rrf_vals: list[float] = []
    ips_utils: list[float] = []
    ips_meta: list[tuple[float, float, float] | None] = []
    active_cands: list[EligibleCultureCandidate] = []
    active_flags: list[bool] = []

    for cand, flag in zip(candidates, effective_mask):
        if flag and cand is not None:
            clipped, ips_w, ips_u = compute_clipped_ips(
                observed_propensity=cand.recall_candidate.batch.observed_propensity,
                historical_conversion=cand.recall_candidate.batch.historical_conversion_rate,
                propensity_floor=params.ips_propensity_floor,
                weight_cap=params.ips_weight_cap,
            )
            rrf_vals.append(cand.recall_candidate.rrf_score)
            ips_utils.append(ips_u)
            ips_meta.append((clipped, ips_w, ips_u))
            active_cands.append(cand)
            active_flags.append(True)
        else:
            # Padded positions must NEVER leak into Welford stats or softmax
            rrf_vals.append(0.0)
            ips_utils.append(0.0)
            ips_meta.append(None)
            active_flags.append(False)

    rrf_norm = welford_standardize_masked(rrf_vals, active_flags)
    ips_norm = welford_standardize_masked(ips_utils, active_flags)

    logits_full: list[float] = []
    for idx, flag in enumerate(active_flags):
        if not flag:
            logits_full.append(-1.0e9)
            continue
        cand = candidates[idx]
        assert cand is not None
        logit = (
            float(weights.get("rrf_fusion", 3.40)) * rrf_norm[idx]
            + float(weights.get("ips_utility", 2.10)) * ips_norm[idx]
            + float(weights.get("viability_margin", 1.65)) * cand.viability_margin
            + float(weights.get("load_headroom", 1.25)) * cand.recall_candidate.load_headroom_ratio
        )
        logits_full.append(logit)

    lse_val, probs_full = shifted_logsumexp_and_decimal_softmax(
        logits=logits_full,
        mask=active_flags,
        temperature=params.softmax_temperature,
    )

    sortable: list[tuple[EligibleCultureCandidate, float, float, float, float, Decimal]] = []
    for idx, flag in enumerate(active_flags):
        if not flag:
            continue
        cand = candidates[idx]
        meta = ips_meta[idx]
        assert cand is not None and meta is not None
        clipped, ips_w, ips_u = meta
        sortable.append((cand, clipped, ips_w, ips_u, logits_full[idx], probs_full[idx]))

    sortable.sort(key=lambda row: (-row[5], -round(row[4], 12), row[0].recall_candidate.batch.batch_id))

    entries: list[RankedStrainEntry] = []
    for rank_idx, (cand, clipped, ips_w, ips_u, logit_val, prob_dec) in enumerate(sortable, 1):
        batch = cand.recall_candidate.batch
        entries.append(
            RankedStrainEntry(
                rank=rank_idx,
                batch_id=batch.batch_id,
                consortium_name=batch.consortium_name,
                available_drums=batch.available_drums,
                observed_propensity=batch.observed_propensity,
                clipped_propensity=clipped,
                ips_weight=ips_w,
                ips_debiased_utility=ips_u,
                raw_logit=logit_val,
                log_sum_exp=lse_val,
                probability_decimal=prob_dec,
                probability_float=float(prob_dec),
                eligible_candidate=cand,
            )
        )

    prob_sum = sum((e.probability_decimal for e in entries), Decimal("0"))
    return StrainRankResult(
        request_id=request_id,
        status="RANKED_OK",
        rule_version=policy.rule_version,
        config_hash=policy.config_hash,
        probability_sum_decimal=prob_sum,
        ranked_entries=tuple(entries),
        cache_hit=False,
    )
