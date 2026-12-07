"""Unit tests for digester_req_in request validation and UTC normalization."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from biogas_strain_recall.digester_req_in import (
    DigesterParseError,
    DigesterRequestService,
    normalize_utc_timestamp,
    parse_digester_request,
)


def _valid_payload() -> dict:
    return {
        "request_id": "REQ-TEST-01",
        "plant_id": "WWTP-NORTH-01",
        "temperature_regime": "mesophilic",
        "target_temp_c": 37.5,
        "cod_load_mg_l": 22000.0,
        "vfa_tolerance_mg_l": 3500.0,
        "ammonia_nh4_mg_l": 1800.0,
        "ph_target": 7.2,
        "target_drums": 10,
        "requested_at_utc": "2026-12-06T14:00:00+08:00",
        "transit_eta_hours": 18.0,
        "ambient_route_temp_c": 8.0,
        "substrate_tags": ["Brewery_Spent", "starch_slurry", "brewery_spent"],
        "desired_methanogen_profile": [0.9, 0.5, 0.8, 0.6, 0.5, 0.4],
    }


class TestDigesterReqIn(unittest.TestCase):
    def test_timezone_offset_normalized_to_canonical_utc(self) -> None:
        req = parse_digester_request(_valid_payload())
        self.assertEqual(req.requested_at_iso, "2026-12-06T06:00:00Z")
        dt_z, iso_z = normalize_utc_timestamp("2026-12-06T06:00:00Z")
        self.assertEqual(req.requested_at_utc, dt_z)
        self.assertEqual(iso_z, "2026-12-06T06:00:00Z")

    def test_naive_timestamp_rejected_with_error_code(self) -> None:
        payload = _valid_payload()
        payload["requested_at_utc"] = "2026-12-06T06:00:00"
        with self.assertRaises(DigesterParseError) as ctx:
            parse_digester_request(payload)
        self.assertEqual(ctx.exception.error_code, "BSR_NAIVE_TIMESTAMP")

    def test_substrate_tags_deduplicated_preserving_order(self) -> None:
        req = parse_digester_request(_valid_payload())
        self.assertEqual(req.substrate_tags, ("brewery_spent", "starch_slurry"))

    def test_invalid_ph_and_non_positive_drums_rejected(self) -> None:
        bad_ph = _valid_payload()
        bad_ph["ph_target"] = 10.2
        with self.assertRaises(DigesterParseError) as ctx_ph:
            parse_digester_request(bad_ph)
        self.assertEqual(ctx_ph.exception.error_code, "BSR_PH_OUT_OF_BOUNDS")

        bad_drums = _valid_payload()
        bad_drums["target_drums"] = 0
        with self.assertRaises(DigesterParseError) as ctx_dr:
            parse_digester_request(bad_drums)
        self.assertEqual(ctx_dr.exception.error_code, "BSR_INVALID_DRUMS")

    def test_regime_temperature_band_warning_emitted(self) -> None:
        payload = _valid_payload()
        payload["target_temp_c"] = 47.0
        req = parse_digester_request(payload)
        self.assertIn("TEMP_OUTSIDE_MESOPHILIC_BAND", req.warnings)

    def test_batch_ingestion_isolates_malformed_items_and_reads_file(self) -> None:
        svc = DigesterRequestService()
        good = _valid_payload()
        bad = _valid_payload()
        bad["request_id"] = "REQ-BAD-TZ"
        bad["requested_at_utc"] = "2026-12-06 06:00:00"
        report = svc.ingest_batch([good, bad])
        self.assertEqual(report.total_received, 2)
        self.assertEqual(len(report.accepted), 1)
        self.assertEqual(len(report.rejected), 1)
        self.assertEqual(report.rejected[0]["error_code"], "BSR_NAIVE_TIMESTAMP")

        with tempfile.TemporaryDirectory() as tmpdir:
            p = Path(tmpdir) / "reqs.json"
            p.write_text('[{"request_id": "R1", "plant_id": "P1", "temperature_regime": "thermophilic", '
                         '"target_temp_c": 55.0, "cod_load_mg_l": 30000, "vfa_tolerance_mg_l": 4000, '
                         '"ammonia_nh4_mg_l": 2000, "ph_target": 7.4, "target_drums": 4, '
                         '"requested_at_utc": "2026-12-06T06:00:00Z", "transit_eta_hours": 12.0, '
                         '"ambient_route_temp_c": 8.0, "substrate_tags": ["high_vfa"]}]', encoding="utf-8")
            file_rep = svc.ingest_json_file(p)
            summary = svc.summarize_stress_profile(file_rep.accepted)
            self.assertEqual(summary["count"], 1)
            self.assertEqual(summary["total_target_drums"], 4)


if __name__ == "__main__":
    unittest.main()
