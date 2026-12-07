"""Public service facade for anaerobic digester request ingestion."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence

from .contracts import (
    DigesterParseError,
    DigesterQueryEnvelope,
    DigesterValidationReport,
    NormalizedDigesterRequest,
)
from .digester_parser import parse_strict_utc, validate_and_build_request


def normalize_utc_timestamp(raw_ts: str, request_id: str = "") -> tuple[datetime, str]:
    """Public helper converting an offset-aware ISO-8601 timestamp into UTC."""
    return parse_strict_utc(raw_ts, request_id=request_id)


def parse_digester_request(payload: dict[str, Any]) -> NormalizedDigesterRequest:
    """Public entry point parsing a single wastewater digester retrieval payload."""
    return validate_and_build_request(payload)


class DigesterRequestService:
    """Stateless ingestion service for single and batch anaerobic digester requests."""

    def ingest_single(self, payload: dict[str, Any]) -> NormalizedDigesterRequest:
        return validate_and_build_request(payload)

    def ingest_batch(self, payloads: list[dict[str, Any]]) -> DigesterValidationReport:
        if not isinstance(payloads, list):
            raise DigesterParseError("BSR_INVALID_BATCH", "Batch payloads must be a JSON list")
        accepted: list[NormalizedDigesterRequest] = []
        rejected: list[dict[str, Any]] = []
        for idx, item in enumerate(payloads):
            try:
                accepted.append(validate_and_build_request(item))
            except DigesterParseError as exc:
                err_dict = exc.to_dict()
                err_dict["index"] = idx
                rejected.append(err_dict)
        return DigesterValidationReport(
            accepted=tuple(accepted),
            rejected=tuple(rejected),
            total_received=len(payloads),
        )

    def ingest_json_file(self, json_path: Path | str) -> DigesterValidationReport:
        raw = json.loads(Path(json_path).read_text(encoding="utf-8"))
        payloads = raw if isinstance(raw, list) else [raw]
        return self.ingest_batch(payloads)

    def build_envelope(self, batch_id: str, payloads: list[dict[str, Any]]) -> DigesterQueryEnvelope:
        reqs = tuple(validate_and_build_request(item) for item in payloads)
        return DigesterQueryEnvelope(requests=reqs, batch_id=batch_id)

    def summarize_stress_profile(self, requests: Sequence[NormalizedDigesterRequest]) -> dict[str, Any]:
        if not requests:
            return {"count": 0, "max_stress_index": 0.0, "total_target_drums": 0, "regimes": {}}
        regimes: dict[str, int] = {}
        for req in requests:
            regimes[req.temperature_regime] = regimes.get(req.temperature_regime, 0) + 1
        return {
            "count": len(requests),
            "max_stress_index": max(req.stress_index for req in requests),
            "total_target_drums": sum(req.target_drums for req in requests),
            "regimes": regimes,
        }
