"""Contracts and error structures for wastewater anaerobic digester requests."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

REGIME_TEMP_LIMITS: dict[str, tuple[float, float]] = {
    "mesophilic": (30.0, 44.0),
    "thermophilic": (48.0, 62.0),
}

DEFAULT_METHANOGEN_PROFILE: tuple[float, ...] = (0.75, 0.70, 0.75, 0.65, 0.60, 0.45)


class DigesterParseError(ValueError):
    """Structured error raised when a digester retrieval request fails validation."""

    def __init__(self, error_code: str, message: str, request_id: str = "", detail: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message
        self.request_id = request_id
        self.detail = detail or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "error_code": self.error_code,
            "message": self.message,
            "request_id": self.request_id,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class NormalizedDigesterRequest:
    """Validated and UTC-normalized wastewater anaerobic digester request."""

    request_id: str
    plant_id: str
    temperature_regime: str
    target_temp_c: float
    cod_load_mg_l: float
    vfa_tolerance_mg_l: float
    ammonia_nh4_mg_l: float
    ph_target: float
    target_drums: int
    requested_at_utc: datetime
    requested_at_iso: str
    transit_eta_hours: float
    ambient_route_temp_c: float
    substrate_tags: tuple[str, ...]
    desired_methanogen_profile: tuple[float, ...]
    stress_index: float
    warnings: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "plant_id": self.plant_id,
            "temperature_regime": self.temperature_regime,
            "target_temp_c": self.target_temp_c,
            "cod_load_mg_l": self.cod_load_mg_l,
            "vfa_tolerance_mg_l": self.vfa_tolerance_mg_l,
            "ammonia_nh4_mg_l": self.ammonia_nh4_mg_l,
            "ph_target": self.ph_target,
            "target_drums": self.target_drums,
            "requested_at_utc": self.requested_at_iso,
            "transit_eta_hours": self.transit_eta_hours,
            "ambient_route_temp_c": self.ambient_route_temp_c,
            "substrate_tags": list(self.substrate_tags),
            "desired_methanogen_profile": list(self.desired_methanogen_profile),
            "stress_index": self.stress_index,
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class DigesterValidationReport:
    """Batch ingestion report separating valid requests from rejected malformed items."""

    accepted: tuple[NormalizedDigesterRequest, ...]
    rejected: tuple[dict[str, Any], ...]
    total_received: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_received": self.total_received,
            "accepted_count": len(self.accepted),
            "rejected_count": len(self.rejected),
            "accepted": [item.to_dict() for item in self.accepted],
            "rejected": list(self.rejected),
        }


@dataclass(frozen=True)
class DigesterQueryEnvelope:
    """Optional multi-request envelope preserving padding mask flags for downstream batch ranking."""

    requests: tuple[NormalizedDigesterRequest, ...]
    batch_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "count": len(self.requests),
            "requests": [req.to_dict() for req in self.requests],
        }
