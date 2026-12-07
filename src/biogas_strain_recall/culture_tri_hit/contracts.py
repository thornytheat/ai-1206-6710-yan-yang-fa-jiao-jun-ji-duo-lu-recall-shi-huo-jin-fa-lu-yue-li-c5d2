"""Data contracts for multi-path biogas strain inventory recall and RRF fusion."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class StrainBatchRecord:
    """Anaerobic culture drum batch inventory record with transit telemetry."""

    batch_id: str
    consortium_name: str
    regime: str
    substrate_affinities: dict[str, float]
    methanogen_vector: tuple[float, ...]
    cod_ceiling_mg_l: float
    vfa_ceiling_mg_l: float
    ammonia_ceiling_mg_l: float
    ph_min: float
    ph_max: float
    ferment_ready_utc: str
    expiry_utc: str
    peak_transit_temp_c: float
    thermal_excursion_hours: float
    transit_hours_to_hub: float
    viability_cfu_ratio: float
    available_drums: int
    historical_exposure_slot: int
    observed_propensity: float
    historical_conversion_rate: float

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> StrainBatchRecord:
        return cls(
            batch_id=str(raw["batch_id"]),
            consortium_name=str(raw["consortium_name"]),
            regime=str(raw["regime"]).strip().lower(),
            substrate_affinities={str(k).lower(): float(v) for k, v in (raw.get("substrate_affinities") or {}).items()},
            methanogen_vector=tuple(float(x) for x in raw["methanogen_vector"]),
            cod_ceiling_mg_l=float(raw["cod_ceiling_mg_l"]),
            vfa_ceiling_mg_l=float(raw["vfa_ceiling_mg_l"]),
            ammonia_ceiling_mg_l=float(raw["ammonia_ceiling_mg_l"]),
            ph_min=float(raw["ph_min"]),
            ph_max=float(raw["ph_max"]),
            ferment_ready_utc=str(raw["ferment_ready_utc"]),
            expiry_utc=str(raw["expiry_utc"]),
            peak_transit_temp_c=float(raw["peak_transit_temp_c"]),
            thermal_excursion_hours=float(raw["thermal_excursion_hours"]),
            transit_hours_to_hub=float(raw["transit_hours_to_hub"]),
            viability_cfu_ratio=float(raw["viability_cfu_ratio"]),
            available_drums=int(raw["available_drums"]),
            historical_exposure_slot=int(raw["historical_exposure_slot"]),
            observed_propensity=float(raw["observed_propensity"]),
            historical_conversion_rate=float(raw["historical_conversion_rate"]),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "consortium_name": self.consortium_name,
            "regime": self.regime,
            "substrate_affinities": dict(self.substrate_affinities),
            "methanogen_vector": list(self.methanogen_vector),
            "cod_ceiling_mg_l": self.cod_ceiling_mg_l,
            "vfa_ceiling_mg_l": self.vfa_ceiling_mg_l,
            "ammonia_ceiling_mg_l": self.ammonia_ceiling_mg_l,
            "ph_min": self.ph_min,
            "ph_max": self.ph_max,
            "ferment_ready_utc": self.ferment_ready_utc,
            "expiry_utc": self.expiry_utc,
            "peak_transit_temp_c": self.peak_transit_temp_c,
            "thermal_excursion_hours": self.thermal_excursion_hours,
            "transit_hours_to_hub": self.transit_hours_to_hub,
            "viability_cfu_ratio": self.viability_cfu_ratio,
            "available_drums": self.available_drums,
            "historical_exposure_slot": self.historical_exposure_slot,
            "observed_propensity": self.observed_propensity,
            "historical_conversion_rate": self.historical_conversion_rate,
        }


@dataclass(frozen=True)
class TriPathConfig:
    """Weights and BM25 parameters for three-path heterogeneous recall."""

    weight_substrate: float = 0.40
    weight_methanogen: float = 0.35
    weight_transit: float = 0.25
    bm25_k1: float = 1.5
    bm25_b: float = 0.75
    avg_substrate_terms: float = 4.0
    rrf_k: int = 60
    substrate_idf: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class CultureRecallCandidate:
    """Single batch candidate emitted by RRF fusion across the three recall paths."""

    batch: StrainBatchRecord
    substrate_bm25_raw: float
    methanogen_cosine_raw: float
    transit_proximity_raw: float
    path_ranks: dict[str, int]
    rrf_score: float
    load_headroom_ratio: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch.batch_id,
            "consortium_name": self.batch.consortium_name,
            "regime": self.batch.regime,
            "substrate_bm25_raw": round(self.substrate_bm25_raw, 6),
            "methanogen_cosine_raw": round(self.methanogen_cosine_raw, 6),
            "transit_proximity_raw": round(self.transit_proximity_raw, 6),
            "path_ranks": dict(self.path_ranks),
            "rrf_score": round(self.rrf_score, 8),
            "load_headroom_ratio": round(self.load_headroom_ratio, 6),
            "available_drums": self.batch.available_drums,
        }


@dataclass(frozen=True)
class TriPathRecallResult:
    """Output of three-path recall with explicit empty-pool status guard."""

    request_id: str
    status: str
    candidates: tuple[CultureRecallCandidate, ...]
    path_hit_counts: dict[str, int]
    empty_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "status": self.status,
            "candidate_count": len(self.candidates),
            "path_hit_counts": dict(self.path_hit_counts),
            "empty_reason": self.empty_reason,
            "candidates": [c.to_dict() for c in self.candidates],
        }


@dataclass(frozen=True)
class RecallEvaluationSummary:
    """Offline ranking evaluation with explicit zero-positive query counting."""

    status: str
    evaluated_queries: int
    empty_ground_truth_queries: int
    mean_ndcg_at_k: float
    mean_recall_at_k: float
    mean_mrr: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "evaluated_queries": self.evaluated_queries,
            "empty_ground_truth_queries": self.empty_ground_truth_queries,
            "mean_ndcg_at_k": round(self.mean_ndcg_at_k, 6),
            "mean_recall_at_k": round(self.mean_recall_at_k, 6),
            "mean_mrr": round(self.mean_mrr, 6),
        }
