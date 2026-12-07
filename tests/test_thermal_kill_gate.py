"""Unit tests for thermal_kill_gate half-open UTC intervals and quarantine tickets."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from biogas_strain_recall.bio_rule_vault import ActivePolicySnapshot, RulePolicyParams
from biogas_strain_recall.core import BioWalStore, compute_config_hash
from biogas_strain_recall.culture_tri_hit import CultureRecallCandidate, StrainBatchRecord
from biogas_strain_recall.digester_req_in import parse_digester_request
from biogas_strain_recall.thermal_kill_gate import ThermalKillGateService


def _policy(max_temp: float = 10.5, ver: int = 1) -> ActivePolicySnapshot:
    params = RulePolicyParams(
        max_transit_temp_c=max_temp,
        max_thermal_excursion_hours=4.0,
        max_transit_duration_hours=72.0,
        min_viability_cfu_ratio=0.65,
        allow_thermophilic_buffer_c=2.0,
        ips_propensity_floor=0.08,
        ips_weight_cap=12.5,
        softmax_temperature=1.0,
        rrf_k=60,
    )
    return ActivePolicySnapshot(
        rule_version=ver,
        config_hash=compute_config_hash(params.to_canonical_dict()),
        effective_from_utc="2026-01-01T00:00:00Z",
        effective_until_utc="2027-01-01T00:00:00Z",
        status="ACTIVE",
        reason="unit_test",
        params=params,
    )


def _cand(
    batch_id: str,
    ready: str = "2026-12-01T00:00:00Z",
    expiry: str = "2026-12-10T00:00:00Z",
    peak_temp: float = 6.5,
    exc_hours: float = 0.5,
    transit_hub: float = 16.0,
    cfu: float = 0.92,
    regime: str = "mesophilic",
) -> CultureRecallCandidate:
    batch = StrainBatchRecord(
        batch_id=batch_id,
        consortium_name=f"Strain-{batch_id}",
        regime=regime,
        substrate_affinities={"brewery_spent": 3.0},
        methanogen_vector=(0.8, 0.6, 0.7, 0.6, 0.5, 0.4),
        cod_ceiling_mg_l=30000.0,
        vfa_ceiling_mg_l=4500.0,
        ammonia_ceiling_mg_l=3000.0,
        ph_min=6.5,
        ph_max=8.0,
        ferment_ready_utc=ready,
        expiry_utc=expiry,
        peak_transit_temp_c=peak_temp,
        thermal_excursion_hours=exc_hours,
        transit_hours_to_hub=transit_hub,
        viability_cfu_ratio=cfu,
        available_drums=10,
        historical_exposure_slot=1,
        observed_propensity=0.5,
        historical_conversion_rate=0.35,
    )
    return CultureRecallCandidate(
        batch=batch,
        substrate_bm25_raw=3.2,
        methanogen_cosine_raw=0.95,
        transit_proximity_raw=40.0,
        path_ranks={"substrate_bm25": 1},
        rrf_score=0.015,
        load_headroom_ratio=0.30,
    )


def _req(ts_utc: str = "2026-12-06T06:00:00Z", ambient_c: float = 7.0, eta_h: float = 18.0):
    return parse_digester_request(
        {
            "request_id": "REQ-GATE-01",
            "plant_id": "WWTP-GATE",
            "temperature_regime": "mesophilic",
            "target_temp_c": 37.5,
            "cod_load_mg_l": 20000.0,
            "vfa_tolerance_mg_l": 3000.0,
            "ammonia_nh4_mg_l": 1800.0,
            "ph_target": 7.2,
            "target_drums": 8,
            "requested_at_utc": ts_utc,
            "transit_eta_hours": eta_h,
            "ambient_route_temp_c": ambient_c,
            "substrate_tags": ["brewery_spent"],
        }
    )


class TestThermalKillGate(unittest.TestCase):
    def test_half_open_expiry_boundary_exact_cutoff_quarantined(self) -> None:
        svc = ThermalKillGateService()
        pol = _policy()
        boundary_cand = _cand("B-EXP-BOUNDARY", ready="2026-12-01T00:00:00Z", expiry="2026-12-06T06:00:00Z")
        at_start = svc.evaluate(_req("2026-12-01T00:00:00Z"), [boundary_cand], pol)
        at_end = svc.evaluate(_req("2026-12-06T06:00:00Z"), [boundary_cand], pol)
        self.assertEqual(len(at_start.eligible), 1)
        self.assertEqual(len(at_end.eligible), 0)
        self.assertEqual(at_end.status, "ALL_BATCHES_QUARANTINED")
        self.assertIn("CULTURE_WINDOW_EXPIRED", at_end.quarantined[0].reason_codes)

    def test_adjacent_intervals_cover_exact_boundary_without_gap_or_double_count(self) -> None:
        svc = ThermalKillGateService()
        pol = _policy()
        lot_a = _cand("LOT-A", ready="2026-12-01T00:00:00Z", expiry="2026-12-06T06:00:00Z")
        lot_b = _cand("LOT-B", ready="2026-12-06T06:00:00Z", expiry="2026-12-12T00:00:00Z")
        out = svc.evaluate(_req("2026-12-06T06:00:00Z"), [lot_a, lot_b], pol)
        self.assertEqual([e.recall_candidate.batch.batch_id for e in out.eligible], ["LOT-B"])
        self.assertEqual([q.batch_id for q in out.quarantined], ["LOT-A"])

    def test_thermal_excursion_and_low_cfu_generate_critical_ticket(self) -> None:
        svc = ThermalKillGateService()
        pol = _policy()
        cooked = _cand("B-COOKED", peak_temp=16.8, exc_hours=9.2, cfu=0.35)
        out = svc.evaluate(_req(), [cooked], pol)
        self.assertEqual(out.status, "ALL_BATCHES_QUARANTINED")
        t = out.quarantined[0]
        self.assertEqual(t.severity, "CRITICAL")
        self.assertIn("THERMAL_EXCURSION_OVERHEAT", t.reason_codes)
        self.assertIn("EXCURSION_DURATION_EXCEEDED", t.reason_codes)
        self.assertIn("CFU_VIABILITY_BELOW_FLOOR", t.reason_codes)

    def test_empty_recall_candidates_safe_guard(self) -> None:
        svc = ThermalKillGateService()
        out = svc.evaluate(_req(), [], _policy())
        self.assertEqual(out.status, "EMPTY_RECALL_POOL")
        self.assertEqual(out.eligible, ())
        self.assertEqual(out.quarantined, ())

    def test_config_hash_cache_hit_and_invalidation_on_tightened_policy(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = BioWalStore(Path(tmpdir) / "gate.sqlite3")
            svc = ThermalKillGateService(store=store)
            pol_v1 = _policy(max_temp=10.5, ver=1)
            store.invalidation_hub.bind_config_hash(pol_v1.config_hash, ())
            warm = _cand("B-WARM", peak_temp=9.2)
            first = svc.evaluate(_req(), [warm], pol_v1)
            second = svc.evaluate(_req(), [warm], pol_v1)
            self.assertFalse(first.cache_hit)
            self.assertTrue(second.cache_hit)
            self.assertEqual(len(second.eligible), 1)

            pol_v2 = _policy(max_temp=8.0, ver=2)
            inv = store.invalidation_hub.bind_config_hash(pol_v2.config_hash, ("thermal_kill_gate",))
            self.assertTrue(inv["invalidated"])
            third = svc.evaluate(_req(), [warm], pol_v2)
            self.assertFalse(third.cache_hit)
            self.assertEqual(third.status, "ALL_BATCHES_QUARANTINED")

    def test_summarize_quarantine_reasons_aggregates_locked_drums(self) -> None:
        svc = ThermalKillGateService()
        pol = _policy()
        out = svc.evaluate(_req(), [_cand("B1", peak_temp=17.0), _cand("B2", transit_hub=65.0)], pol)
        summary = svc.summarize_quarantine_reasons(out)
        self.assertEqual(summary["locked_drums"], 20)
        self.assertEqual(summary["reason_counts"]["THERMAL_EXCURSION_OVERHEAT"], 1)
        self.assertEqual(summary["reason_counts"]["TRANSIT_SLA_EXCEEDED"], 1)


if __name__ == "__main__":
    unittest.main()
