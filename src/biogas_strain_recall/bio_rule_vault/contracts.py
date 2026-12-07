"""Public contracts for viability/inactivation rule snapshots and mutations."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

INVALIDATED_DOWNSTREAM_MODULES: tuple[str, ...] = (
    "thermal_kill_gate",
    "strain_ips_rank",
    "strain_ship_log",
)


class RuleValidationError(ValueError):
    """Raised when policy parameters or effective intervals are invalid."""

    def __init__(self, error_code: str, message: str, detail: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message
        self.detail = detail or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "error_code": self.error_code,
            "message": self.message,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class RulePolicyParams:
    """Typed viability, thermal quarantine, and IPS ranking policy parameters."""

    max_transit_temp_c: float
    max_thermal_excursion_hours: float
    max_transit_duration_hours: float
    min_viability_cfu_ratio: float
    allow_thermophilic_buffer_c: float
    ips_propensity_floor: float
    ips_weight_cap: float
    softmax_temperature: float
    rrf_k: int
    critical_temp_c: float = 16.0
    critical_excursion_hours: float = 8.0

    def to_canonical_dict(self) -> dict[str, Any]:
        return {
            "max_transit_temp_c": round(float(self.max_transit_temp_c), 6),
            "max_thermal_excursion_hours": round(float(self.max_thermal_excursion_hours), 6),
            "max_transit_duration_hours": round(float(self.max_transit_duration_hours), 6),
            "min_viability_cfu_ratio": round(float(self.min_viability_cfu_ratio), 6),
            "allow_thermophilic_buffer_c": round(float(self.allow_thermophilic_buffer_c), 6),
            "ips_propensity_floor": round(float(self.ips_propensity_floor), 6),
            "ips_weight_cap": round(float(self.ips_weight_cap), 6),
            "softmax_temperature": round(float(self.softmax_temperature), 6),
            "rrf_k": int(self.rrf_k),
            "critical_temp_c": round(float(self.critical_temp_c), 6),
            "critical_excursion_hours": round(float(self.critical_excursion_hours), 6),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> RulePolicyParams:
        if not isinstance(raw, dict):
            raise RuleValidationError("BSR_INVALID_POLICY", "Policy payload must be a JSON object")
        thresholds = raw.get("quarantine_severity_thresholds") or {}
        try:
            params = cls(
                max_transit_temp_c=float(raw["max_transit_temp_c"]),
                max_thermal_excursion_hours=float(raw["max_thermal_excursion_hours"]),
                max_transit_duration_hours=float(raw["max_transit_duration_hours"]),
                min_viability_cfu_ratio=float(raw["min_viability_cfu_ratio"]),
                allow_thermophilic_buffer_c=float(raw.get("allow_thermophilic_buffer_c", 2.0)),
                ips_propensity_floor=float(raw["ips_propensity_floor"]),
                ips_weight_cap=float(raw["ips_weight_cap"]),
                softmax_temperature=float(raw.get("softmax_temperature", 1.0)),
                rrf_k=int(raw.get("rrf_k", 60)),
                critical_temp_c=float(raw.get("critical_temp_c", thresholds.get("critical_temp_c", 16.0))),
                critical_excursion_hours=float(
                    raw.get("critical_excursion_hours", thresholds.get("critical_excursion_hours", 8.0))
                ),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise RuleValidationError("BSR_INVALID_POLICY", f"Malformed policy field: {exc}") from exc
        if params.ips_propensity_floor <= 0.0 or params.ips_propensity_floor > 1.0:
            raise RuleValidationError("BSR_INVALID_POLICY", "ips_propensity_floor must be in (0, 1]")
        if params.ips_weight_cap < 1.0:
            raise RuleValidationError("BSR_INVALID_POLICY", "ips_weight_cap must be >= 1.0")
        if params.softmax_temperature <= 0.0:
            raise RuleValidationError("BSR_INVALID_POLICY", "softmax_temperature must be > 0")
        if params.min_viability_cfu_ratio < 0.0 or params.min_viability_cfu_ratio > 1.0:
            raise RuleValidationError("BSR_INVALID_POLICY", "min_viability_cfu_ratio must be in [0, 1]")
        if params.rrf_k <= 0:
            raise RuleValidationError("BSR_INVALID_POLICY", "rrf_k must be positive")
        return params


@dataclass(frozen=True)
class ActivePolicySnapshot:
    """Active versioned policy snapshot bound to canonical config_hash."""

    rule_version: int
    config_hash: str
    effective_from_utc: str
    effective_until_utc: str
    status: str
    reason: str
    params: RulePolicyParams

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_version": self.rule_version,
            "config_hash": self.config_hash,
            "effective_from_utc": self.effective_from_utc,
            "effective_until_utc": self.effective_until_utc,
            "status": self.status,
            "reason": self.reason,
            "params": self.params.to_canonical_dict(),
        }


@dataclass(frozen=True)
class RuleMutationReceipt:
    """Receipt returned by rule publish or rollback with invalidation metadata."""

    action: str
    previous_version: int
    active_version: int
    config_hash: str
    invalidated_modules: tuple[str, ...]
    evicted_cache_entries: dict[str, int]
    overlap_conflicts: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    rolled_back_from_target: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "previous_version": self.previous_version,
            "active_version": self.active_version,
            "config_hash": self.config_hash,
            "invalidated_modules": list(self.invalidated_modules),
            "evicted_cache_entries": dict(self.evicted_cache_entries),
            "overlap_conflicts": list(self.overlap_conflicts),
            "rolled_back_from_target": self.rolled_back_from_target,
        }
