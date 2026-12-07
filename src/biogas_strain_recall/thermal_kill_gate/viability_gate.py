"""Half-open UTC viability interval enforcement and thermal-inactivation quarantine evaluation."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Sequence

from biogas_strain_recall.bio_rule_vault.contracts import ActivePolicySnapshot
from biogas_strain_recall.culture_tri_hit.contracts import CultureRecallCandidate
from biogas_strain_recall.digester_req_in.contracts import NormalizedDigesterRequest
from .contracts import (
    EligibleCultureCandidate,
    QuarantineTicket,
    ThermalGateOutcome,
)


def parse_utc_iso(raw_ts: str) -> datetime:
    """Parse canonical ISO-8601 UTC timestamp into timezone-aware datetime."""
    text = raw_ts.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def is_within_half_open_utc(ts: datetime, start_utc: datetime, end_utc: datetime) -> bool:
    """Strict half-open membership check: start_utc <= ts < end_utc."""
    return start_utc <= ts < end_utc


def _build_ticket_id(request_id: str, batch_id: str, config_hash: str) -> str:
    digest = hashlib.sha256(f"{request_id}:{batch_id}:{config_hash}".encode("utf-8")).hexdigest()[:10].upper()
    return f"QRN-{digest}"


def evaluate_candidate_viability(
    request: NormalizedDigesterRequest,
    candidate: CultureRecallCandidate,
    policy: ActivePolicySnapshot,
) -> tuple[EligibleCultureCandidate | None, QuarantineTicket | None]:
    """Evaluate a single recalled batch against half-open windows and thermal inactivation rules."""
    batch = candidate.batch
    params = policy.params
    reasons: list[str] = []

    req_ts = request.requested_at_utc
    rule_start = parse_utc_iso(policy.effective_from_utc)
    rule_end = parse_utc_iso(policy.effective_until_utc)
    if not is_within_half_open_utc(req_ts, rule_start, rule_end):
        reasons.append("POLICY_WINDOW_INACTIVE")

    ready_ts = parse_utc_iso(batch.ferment_ready_utc)
    expiry_ts = parse_utc_iso(batch.expiry_utc)
    if req_ts < ready_ts:
        reasons.append("CULTURE_NOT_READY")
    elif req_ts >= expiry_ts:
        reasons.append("CULTURE_WINDOW_EXPIRED")

    temp_buffer = params.allow_thermophilic_buffer_c if batch.regime == "thermophilic" else 0.0
    effective_temp_ceiling = params.max_transit_temp_c + temp_buffer
    peak_observed_temp = max(batch.peak_transit_temp_c, request.ambient_route_temp_c)
    if peak_observed_temp > effective_temp_ceiling:
        reasons.append("THERMAL_EXCURSION_OVERHEAT")

    if batch.thermal_excursion_hours > params.max_thermal_excursion_hours:
        reasons.append("EXCURSION_DURATION_EXCEEDED")

    total_transit_hours = batch.transit_hours_to_hub + request.transit_eta_hours
    if total_transit_hours > params.max_transit_duration_hours:
        reasons.append("TRANSIT_SLA_EXCEEDED")

    if batch.viability_cfu_ratio < params.min_viability_cfu_ratio:
        reasons.append("CFU_VIABILITY_BELOW_FLOOR")

    if batch.available_drums <= 0:
        reasons.append("ZERO_DRUM_INVENTORY")

    if reasons:
        if (
            peak_observed_temp >= params.critical_temp_c
            or batch.thermal_excursion_hours >= params.critical_excursion_hours
            or "CULTURE_WINDOW_EXPIRED" in reasons
        ):
            severity = "CRITICAL"
        elif "THERMAL_EXCURSION_OVERHEAT" in reasons or "CFU_VIABILITY_BELOW_FLOOR" in reasons:
            severity = "HIGH"
        else:
            severity = "MEDIUM"

        ticket = QuarantineTicket(
            ticket_id=_build_ticket_id(request.request_id, batch.batch_id, policy.config_hash),
            request_id=request.request_id,
            batch_id=batch.batch_id,
            consortium_name=batch.consortium_name,
            quarantined_drums=max(0, batch.available_drums),
            severity=severity,
            reason_codes=tuple(reasons),
            peak_observed_temp_c=peak_observed_temp,
            thermal_excursion_hours=batch.thermal_excursion_hours,
            total_transit_hours=total_transit_hours,
            viability_cfu_ratio=batch.viability_cfu_ratio,
            rule_version=policy.rule_version,
            config_hash=policy.config_hash,
        )
        return None, ticket

    remaining_hours = (expiry_ts - req_ts).total_seconds() / 3600.0
    temp_margin = (effective_temp_ceiling - peak_observed_temp) / max(1.0, effective_temp_ceiling)
    cfu_margin = (batch.viability_cfu_ratio - params.min_viability_cfu_ratio) / max(
        0.05, 1.0 - params.min_viability_cfu_ratio
    )
    viability_margin = max(0.0, 0.55 * cfu_margin + 0.45 * temp_margin)
    eligible = EligibleCultureCandidate(
        recall_candidate=candidate,
        viability_margin=viability_margin,
        remaining_shelf_hours=remaining_hours,
        total_transit_hours=total_transit_hours,
        effective_temp_ceiling_c=effective_temp_ceiling,
    )
    return eligible, None


def run_thermal_gate(
    request: NormalizedDigesterRequest,
    candidates: Sequence[CultureRecallCandidate],
    policy: ActivePolicySnapshot,
) -> ThermalGateOutcome:
    """Filter recalled culture batches through strict half-open viability & thermal gates."""
    if not candidates:
        return ThermalGateOutcome(
            request_id=request.request_id,
            status="EMPTY_RECALL_POOL",
            rule_version=policy.rule_version,
            config_hash=policy.config_hash,
            eligible=(),
            quarantined=(),
            cache_hit=False,
        )

    eligible_list: list[EligibleCultureCandidate] = []
    quarantine_list: list[QuarantineTicket] = []
    for cand in candidates:
        ok_item, ticket = evaluate_candidate_viability(request, cand, policy)
        if ok_item is not None:
            eligible_list.append(ok_item)
        elif ticket is not None:
            quarantine_list.append(ticket)

    status = "ELIGIBLE_POOL_READY" if eligible_list else "ALL_BATCHES_QUARANTINED"
    return ThermalGateOutcome(
        request_id=request.request_id,
        status=status,
        rule_version=policy.rule_version,
        config_hash=policy.config_hash,
        eligible=tuple(eligible_list),
        quarantined=tuple(quarantine_list),
        cache_hit=False,
    )
