"""Validation and normalization routines for anaerobic digester payloads."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any

from .contracts import (
    DEFAULT_METHANOGEN_PROFILE,
    DigesterParseError,
    NormalizedDigesterRequest,
    REGIME_TEMP_LIMITS,
)


def parse_strict_utc(raw_ts: Any, request_id: str = "") -> tuple[datetime, str]:
    """Parse an ISO-8601 timestamp with mandatory timezone offset and convert to UTC."""
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        raise DigesterParseError(
            "BSR_INVALID_TIMESTAMP",
            "requested_at_utc must be a non-empty ISO-8601 string with timezone",
            request_id=request_id,
        )
    text = raw_ts.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise DigesterParseError(
            "BSR_INVALID_TIMESTAMP",
            f"Unparseable ISO-8601 timestamp '{raw_ts}'",
            request_id=request_id,
            detail={"raw_ts": raw_ts},
        ) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise DigesterParseError(
            "BSR_NAIVE_TIMESTAMP",
            f"Naive timestamp '{raw_ts}' lacks explicit UTC or offset designator",
            request_id=request_id,
            detail={"raw_ts": raw_ts},
        )
    utc_dt = parsed.astimezone(timezone.utc)
    return utc_dt, utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def coerce_positive_float(payload: dict[str, Any], key: str, request_id: str, allow_zero: bool = False) -> float:
    """Validate finite numeric scalar against strict lower bound."""
    if key not in payload:
        raise DigesterParseError(
            "BSR_MISSING_FIELD",
            f"Missing required field '{key}'",
            request_id=request_id,
            detail={"field": key},
        )
    raw = payload[key]
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise DigesterParseError(
            "BSR_INVALID_NUMBER",
            f"Field '{key}' must be a numeric value",
            request_id=request_id,
            detail={"field": key, "value": raw},
        )
    val = float(raw)
    if not math.isfinite(val):
        raise DigesterParseError(
            "BSR_NON_FINITE",
            f"Field '{key}' must be finite",
            request_id=request_id,
            detail={"field": key},
        )
    if (allow_zero and val < 0.0) or (not allow_zero and val <= 0.0):
        op = ">=" if allow_zero else ">"
        raise DigesterParseError(
            "BSR_OUT_OF_RANGE",
            f"Field '{key}' must be {op} 0",
            request_id=request_id,
            detail={"field": key, "value": val},
        )
    return val


def normalize_substrates(raw_tags: Any, request_id: str) -> tuple[str, ...]:
    """Deduplicate and canonicalize effluent substrate tags while preserving order."""
    if not isinstance(raw_tags, list) or not raw_tags:
        raise DigesterParseError(
            "BSR_EMPTY_SUBSTRATES",
            "substrate_tags must be a non-empty list of substrate identifiers",
            request_id=request_id,
        )
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in raw_tags:
        if not isinstance(item, str):
            continue
        tag = item.strip().lower().replace(" ", "_")
        if tag and tag not in seen:
            seen.add(tag)
            cleaned.append(tag)
    if not cleaned:
        raise DigesterParseError(
            "BSR_EMPTY_SUBSTRATES",
            "substrate_tags contained no valid non-empty tags",
            request_id=request_id,
        )
    return tuple(cleaned)


def normalize_methanogen_vector(raw_vec: Any, request_id: str) -> tuple[float, ...]:
    """Validate 6-dimensional methanogen functional profile vector."""
    if raw_vec is None:
        return DEFAULT_METHANOGEN_PROFILE
    if not isinstance(raw_vec, list) or len(raw_vec) != 6:
        raise DigesterParseError(
            "BSR_INVALID_PROFILE_VECTOR",
            "desired_methanogen_profile must have length 6",
            request_id=request_id,
            detail={"expected_dim": 6},
        )
    parsed: list[float] = []
    for idx, elem in enumerate(raw_vec):
        if isinstance(elem, bool) or not isinstance(elem, (int, float)) or not math.isfinite(float(elem)):
            raise DigesterParseError(
                "BSR_INVALID_PROFILE_VECTOR",
                f"desired_methanogen_profile[{idx}] must be a finite number",
                request_id=request_id,
            )
        parsed.append(max(0.0, float(elem)))
    norm_sq = sum(x * x for x in parsed)
    if norm_sq <= 1e-12:
        return DEFAULT_METHANOGEN_PROFILE
    return tuple(parsed)


def compute_stress_index(cod_load: float, vfa_tol: float, ammonia_nh4: float, regime: str) -> float:
    """Compute dimensionless anaerobic inhibitory stress score in [0, 2.0]."""
    cod_ref = 30000.0 if regime == "mesophilic" else 42000.0
    vfa_ref = 4500.0 if regime == "mesophilic" else 6500.0
    nh4_ref = 3000.0 if regime == "mesophilic" else 3500.0
    raw = 0.40 * (cod_load / cod_ref) + 0.35 * (vfa_tol / vfa_ref) + 0.25 * (ammonia_nh4 / nh4_ref)
    return round(min(2.0, max(0.0, raw)), 6)


def validate_and_build_request(payload: dict[str, Any]) -> NormalizedDigesterRequest:
    """Parse raw dictionary into NormalizedDigesterRequest."""
    if not isinstance(payload, dict):
        raise DigesterParseError("BSR_INVALID_PAYLOAD", "Request payload must be a JSON object")
    req_id = str(payload.get("request_id", "")).strip()
    plant_id = str(payload.get("plant_id", "")).strip()
    if not req_id or not plant_id:
        raise DigesterParseError(
            "BSR_MISSING_IDENTITY",
            "Both request_id and plant_id must be non-empty strings",
            request_id=req_id,
        )
    regime = str(payload.get("temperature_regime", "")).strip().lower()
    if regime not in REGIME_TEMP_LIMITS:
        raise DigesterParseError(
            "BSR_INVALID_REGIME",
            f"Unsupported temperature_regime '{regime}'; expected mesophilic or thermophilic",
            request_id=req_id,
            detail={"temperature_regime": regime},
        )
    target_temp = coerce_positive_float(payload, "target_temp_c", req_id)
    low_c, high_c = REGIME_TEMP_LIMITS[regime]
    warnings: list[str] = []
    if target_temp < low_c or target_temp > high_c:
        warnings.append(f"TEMP_OUTSIDE_{regime.upper()}_BAND")
    cod_load = coerce_positive_float(payload, "cod_load_mg_l", req_id)
    vfa_tol = coerce_positive_float(payload, "vfa_tolerance_mg_l", req_id, allow_zero=True)
    ammonia = coerce_positive_float(payload, "ammonia_nh4_mg_l", req_id, allow_zero=True)
    ph_target = coerce_positive_float(payload, "ph_target", req_id)
    if ph_target < 4.5 or ph_target > 9.5:
        raise DigesterParseError(
            "BSR_PH_OUT_OF_BOUNDS",
            f"ph_target {ph_target} outside biological range [4.5, 9.5]",
            request_id=req_id,
        )
    raw_drums = payload.get("target_drums")
    if isinstance(raw_drums, bool) or not isinstance(raw_drums, int) or raw_drums <= 0:
        raise DigesterParseError(
            "BSR_INVALID_DRUMS",
            "target_drums must be a positive integer",
            request_id=req_id,
            detail={"target_drums": raw_drums},
        )
    utc_dt, utc_iso = parse_strict_utc(payload.get("requested_at_utc"), request_id=req_id)
    transit_eta = coerce_positive_float(payload, "transit_eta_hours", req_id)
    ambient_temp = payload.get("ambient_route_temp_c")
    if isinstance(ambient_temp, bool) or not isinstance(ambient_temp, (int, float)) or not math.isfinite(float(ambient_temp)):
        raise DigesterParseError(
            "BSR_INVALID_NUMBER",
            "ambient_route_temp_c must be a finite number",
            request_id=req_id,
        )
    tags = normalize_substrates(payload.get("substrate_tags"), req_id)
    vec = normalize_methanogen_vector(payload.get("desired_methanogen_profile"), req_id)
    stress = compute_stress_index(cod_load, vfa_tol, ammonia, regime)
    return NormalizedDigesterRequest(
        request_id=req_id,
        plant_id=plant_id,
        temperature_regime=regime,
        target_temp_c=target_temp,
        cod_load_mg_l=cod_load,
        vfa_tolerance_mg_l=vfa_tol,
        ammonia_nh4_mg_l=ammonia,
        ph_target=ph_target,
        target_drums=raw_drums,
        requested_at_utc=utc_dt,
        requested_at_iso=utc_iso,
        transit_eta_hours=transit_eta,
        ambient_route_temp_c=float(ambient_temp),
        substrate_tags=tags,
        desired_methanogen_profile=vec,
        stress_index=stress,
        warnings=tuple(warnings),
    )
