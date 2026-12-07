"""Contracts for IPS-debiased strain ranking and padded batch inference."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from biogas_strain_recall.thermal_kill_gate.contracts import EligibleCultureCandidate


@dataclass(frozen=True)
class RankedStrainEntry:
    """Single IPS-debiased ranked live-culture batch with exact Decimal probability."""

    rank: int
    batch_id: str
    consortium_name: str
    available_drums: int
    observed_propensity: float
    clipped_propensity: float
    ips_weight: float
    ips_debiased_utility: float
    raw_logit: float
    log_sum_exp: float
    probability_decimal: Decimal
    probability_float: float
    eligible_candidate: EligibleCultureCandidate

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "batch_id": self.batch_id,
            "consortium_name": self.consortium_name,
            "available_drums": self.available_drums,
            "observed_propensity": round(self.observed_propensity, 6),
            "clipped_propensity": round(self.clipped_propensity, 6),
            "ips_weight": round(self.ips_weight, 6),
            "ips_debiased_utility": round(self.ips_debiased_utility, 6),
            "raw_logit": round(self.raw_logit, 9),
            "log_sum_exp": round(self.log_sum_exp, 9),
            "probability_decimal": str(self.probability_decimal),
            "probability_float": self.probability_float,
        }


@dataclass(frozen=True)
class StrainRankResult:
    """Ranked output for one anaerobic digester request bound to active config_hash."""

    request_id: str
    status: str
    rule_version: int
    config_hash: str
    probability_sum_decimal: Decimal
    ranked_entries: tuple[RankedStrainEntry, ...]
    cache_hit: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "status": self.status,
            "rule_version": self.rule_version,
            "config_hash": self.config_hash,
            "cache_hit": self.cache_hit,
            "probability_sum_decimal": str(self.probability_sum_decimal),
            "ranked_count": len(self.ranked_entries),
            "ranked_entries": [entry.to_dict() for entry in self.ranked_entries],
        }


@dataclass(frozen=True)
class BatchRankInput:
    """Single padded row inside a dynamic multi-request batch ranking call."""

    request_id: str
    candidates: tuple[EligibleCultureCandidate | None, ...]
    mask: tuple[bool, ...]


@dataclass(frozen=True)
class BatchRankOutput:
    """Batch ranking result preserving strict batch=1 vs padded batch equivalence."""

    rule_version: int
    config_hash: str
    results: tuple[StrainRankResult, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_version": self.rule_version,
            "config_hash": self.config_hash,
            "batch_size": len(self.results),
            "results": [res.to_dict() for res in self.results],
        }
