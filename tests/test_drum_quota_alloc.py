"""Unit tests for drum_quota_alloc Hamilton largest-remainder conservation."""

from __future__ import annotations

import unittest
from decimal import Decimal

from biogas_strain_recall.culture_tri_hit import CultureRecallCandidate, StrainBatchRecord
from biogas_strain_recall.drum_quota_alloc import DrumQuotaAllocService
from biogas_strain_recall.strain_ips_rank import RankedStrainEntry
from biogas_strain_recall.thermal_kill_gate import EligibleCultureCandidate


def _ranked_entry(batch_id: str, rank: int, prob_str: str, stock: int) -> RankedStrainEntry:
    batch = StrainBatchRecord(
        batch_id=batch_id,
        consortium_name=f"Strain-{batch_id}",
        regime="mesophilic",
        substrate_affinities={"brewery_spent": 2.0},
        methanogen_vector=(0.8, 0.5, 0.7, 0.6, 0.5, 0.4),
        cod_ceiling_mg_l=30000.0,
        vfa_ceiling_mg_l=4500.0,
        ammonia_ceiling_mg_l=3000.0,
        ph_min=6.5,
        ph_max=8.0,
        ferment_ready_utc="2026-12-01T00:00:00Z",
        expiry_utc="2026-12-25T00:00:00Z",
        peak_transit_temp_c=6.5,
        thermal_excursion_hours=0.5,
        transit_hours_to_hub=15.0,
        viability_cfu_ratio=0.92,
        available_drums=stock,
        historical_exposure_slot=rank,
        observed_propensity=0.5,
        historical_conversion_rate=0.3,
    )
    rec = CultureRecallCandidate(
        batch=batch,
        substrate_bm25_raw=2.0,
        methanogen_cosine_raw=0.9,
        transit_proximity_raw=40.0,
        path_ranks={"substrate_bm25": rank},
        rrf_score=0.015,
        load_headroom_ratio=0.3,
    )
    elig = EligibleCultureCandidate(
        recall_candidate=rec,
        viability_margin=0.5,
        remaining_shelf_hours=200.0,
        total_transit_hours=25.0,
        effective_temp_ceiling_c=10.5,
    )
    p = Decimal(prob_str)
    return RankedStrainEntry(
        rank=rank,
        batch_id=batch_id,
        consortium_name=batch.consortium_name,
        available_drums=stock,
        observed_propensity=0.5,
        clipped_propensity=0.5,
        ips_weight=2.0,
        ips_debiased_utility=0.6,
        raw_logit=1.0,
        log_sum_exp=1.5,
        probability_decimal=p,
        probability_float=float(p),
        eligible_candidate=elig,
    )


class TestDrumQuotaAlloc(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = DrumQuotaAllocService()

    def test_hamilton_quota_conservation_against_naive_round_drift(self) -> None:
        # Three equal-third batches for target_drums=10: naive round() gives 3+3+3=9 (loses 1 drum!)
        entries = [
            _ranked_entry("B-1", 1, "0.3334", stock=10),
            _ranked_entry("B-2", 2, "0.3333", stock=10),
            _ranked_entry("B-3", 3, "0.3333", stock=10),
        ]
        drift_info = self.svc.compare_naive_rounding_drift(entries, target_drums=10)
        self.assertEqual(drift_info["naive_round_sum"], 9)
        self.assertEqual(drift_info["hamilton_conserved_sum"], 10)
        self.assertEqual(drift_info["drift"], -1)

        plan = self.svc.allocate_entries("REQ-CONSERVE", entries, target_drums=10)
        self.assertEqual(plan.total_allocated_drums, 10)
        self.assertTrue(plan.conservation_verified)
        self.assertEqual([line.allocated_drums for line in plan.lines], [4, 3, 3])

    def test_stock_cap_triggers_redistribution_still_conserving_target(self) -> None:
        entries = [
            _ranked_entry("B-TOP-LOW-STOCK", 1, "0.70", stock=3),
            _ranked_entry("B-MID", 2, "0.20", stock=8),
            _ranked_entry("B-TAIL", 3, "0.10", stock=8),
        ]
        plan = self.svc.allocate_entries("REQ-CAP", entries, target_drums=10)
        self.assertEqual(plan.status, "FULL_QUOTA_CONSERVED")
        self.assertEqual(plan.total_allocated_drums, 10)
        self.assertEqual(plan.lines[0].allocated_drums, 3)
        self.assertTrue(plan.lines[0].capped_by_stock)
        self.assertEqual(sum(l.allocated_drums for l in plan.lines), 10)

    def test_insufficient_total_stock_records_exact_shortfall(self) -> None:
        entries = [
            _ranked_entry("B-A", 1, "0.60", stock=4),
            _ranked_entry("B-B", 2, "0.40", stock=3),
        ]
        plan = self.svc.allocate_entries("REQ-SHORT", entries, target_drums=12)
        self.assertEqual(plan.status, "PARTIAL_STOCK_SHORTFALL")
        self.assertEqual(plan.total_allocated_drums, 7)
        self.assertEqual(plan.shortfall_drums, 5)
        self.assertTrue(plan.conservation_verified)

    def test_empty_candidates_and_zero_stock_safe_guards(self) -> None:
        empty_plan = self.svc.allocate_entries("REQ-NONE", [], target_drums=8)
        self.assertEqual(empty_plan.status, "NO_ELIGIBLE_DRUMS")
        self.assertEqual(empty_plan.total_allocated_drums, 0)

        zero_stock = self.svc.allocate_entries("REQ-ZSTOCK", [_ranked_entry("B-Z", 1, "1.0", stock=0)], 8)
        self.assertEqual(zero_stock.status, "ZERO_STOCK_AVAILABLE")
        self.assertEqual(zero_stock.shortfall_drums, 8)

    def test_deterministic_tie_breaking_across_equal_remainders(self) -> None:
        entries = [
            _ranked_entry("B-ZETA", 1, "0.50", stock=10),
            _ranked_entry("B-ALPHA", 2, "0.50", stock=10),
        ]
        plan = self.svc.allocate_entries("REQ-TIE", entries, target_drums=5)
        alloc_map = {l.batch_id: l.allocated_drums for l in plan.lines}
        self.assertEqual(alloc_map["B-ALPHA"], 3)
        self.assertEqual(alloc_map["B-ZETA"], 2)

    def test_verify_allocation_invariants_checks_bounds_and_sum(self) -> None:
        entries = [
            _ranked_entry("B-1", 1, "0.55", stock=6),
            _ranked_entry("B-2", 2, "0.45", stock=6),
        ]
        plan = self.svc.allocate_entries("REQ-INV", entries, target_drums=9)
        inv = self.svc.verify_allocation_invariants(plan)
        self.assertTrue(inv["stock_bounds_ok"])
        self.assertTrue(inv["exact_conservation"])
        self.assertEqual(inv["allocated_drums"], 9)


if __name__ == "__main__":
    unittest.main()
