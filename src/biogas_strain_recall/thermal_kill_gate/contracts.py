"""Contracts for eligible live-culture candidates and thermal-inactivation isolation tickets."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from biogas_strain_recall.culture_tri_hit.contracts import CultureRecallCandidate


@dataclass(frozen=True)
class EligibleCultureCandidate:
    """Culture batch passing all viability, half-open expiry, and cold-chain gates."""

    recall_candidate: CultureRecallCandidate
    viability_margin: float
    remaining_shelf_hours: float
    total_transit_hours: float
    effective_temp_ceiling_c: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.recall_candidate.batch.batch_id,
            "consortium_name": self.recall_candidate.batch.consortium_name,
            "regime": self.recall_candidate.batch.regime,
            "viability_margin": round(self.viability_margin, 6),
            "remaining_shelf_hours": round(self.remaining_shelf_hours, 3),
            "total_transit_hours": round(self.total_transit_hours, 3),
            "effective_temp_ceiling_c": round(self.effective_temp_ceiling_c, 2),
            "available_drums": self.recall_candidate.batch.available_drums,
            "rrf_score": round(self.recall_candidate.rrf_score, 8),
        }


@dataclass(frozen=True)
class QuarantineTicket:
    """Inactivation or expiry isolation ticket banning shipment of damaged culture drums."""

    ticket_id: str
    request_id: str
    batch_id: str
    consortium_name: str
    quarantined_drums: int
    severity: str
    reason_codes: tuple[str, ...]
    peak_observed_temp_c: float
    thermal_excursion_hours: float
    total_transit_hours: float
    viability_cfu_ratio: float
    rule_version: int
    config_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "request_id": self.request_id,
            "batch_id": self.batch_id,
            "consortium_name": self.consortium_name,
            "quarantined_drums": self.quarantined_drums,
            "severity": self.severity,
            "reason_codes": list(self.reason_codes),
            "peak_observed_temp_c": round(self.peak_observed_temp_c, 2),
            "thermal_excursion_hours": round(self.thermal_excursion_hours, 2),
            "total_transit_hours": round(self.total_transit_hours, 2),
            "viability_cfu_ratio": round(self.viability_cfu_ratio, 4),
            "rule_version": self.rule_version,
            "config_hash": self.config_hash,
        }


@dataclass(frozen=True)
class ThermalGateOutcome:
    """Gate output separating live eligible batches from quarantined batches."""

    request_id: str
    status: str
    rule_version: int
    config_hash: str
    eligible: tuple[EligibleCultureCandidate, ...]
    quarantined: tuple[QuarantineTicket, ...]
    cache_hit: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "status": self.status,
            "rule_version": self.rule_version,
            "config_hash": self.config_hash,
            "cache_hit": self.cache_hit,
            "eligible_count": len(self.eligible),
            "quarantined_count": len(self.quarantined),
            "eligible": [item.to_dict() for item in self.eligible],
            "quarantined": [ticket.to_dict() for ticket in self.quarantined],
        }
