"""Unit tests for strain_ips_rank IPS debiasing, shifted Decimal softmax, and batch invariance."""

from __future__ import annotations

import math
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from biogas_strain_recall.bio_rule_vault import ActivePolicySnapshot, RulePolicyParams
from biogas_strain_recall.core import BioWalStore, compute_config_hash
from biogas_strain_recall.culture_tri_hit import CultureRecallCandidate, StrainBatchRecord
from biogas_strain_recall.strain_ips_rank import BatchRankInput, StrainIpsRankService
from biogas_strain_recall.thermal_kill_gate import EligibleCultureCandidate


def _policy(prop_floor: float = 0.08, cap: float = 12.5, temp: float = 1.0) -> ActivePolicySnapshot:
    params = RulePolicyParams(
        max_transit_temp_c=10.5,
        max_thermal_excursion_hours=4.0,
        max_transit_duration_hours=72.0,
        min_viability_cfu_ratio=0.65,
        allow_thermophilic_buffer_c=2.0,
        ips_propensity_floor=prop_floor,
        ips_weight_cap=cap,
        softmax_temperature=temp,
        rrf_k=60,
    )
    return ActivePolicySnapshot(
        rule_version=1,
        config_hash=compute_config_hash(params.to_canonical_dict()),
        effective_from_utc="2026-01-01T00:00:00Z",
        effective_until_utc="2027-01-01T00:00:00Z",
        status="ACTIVE",
        reason="ips_test",
        params=params,
    )


def _eligible(
    batch_id: str,
    rrf: float,
    propensity: float,
    conv_rate: float,
    viability_margin: float = 0.5,
    headroom: float = 0.3,
) -> EligibleCultureCandidate:
    batch = StrainBatchRecord(
        batch_id=batch_id,
        consortium_name=f"Consortium-{batch_id}",
        regime="mesophilic",
        substrate_affinities={"brewery_spent": 2.5},
        methanogen_vector=(0.8, 0.5, 0.7, 0.6, 0.5, 0.4),
        cod_ceiling_mg_l=32000.0,
        vfa_ceiling_mg_l=4800.0,
        ammonia_ceiling_mg_l=3000.0,
        ph_min=6.5,
        ph_max=8.0,
        ferment_ready_utc="2026-12-01T00:00:00Z",
        expiry_utc="2026-12-25T00:00:00Z",
        peak_transit_temp_c=6.5,
        thermal_excursion_hours=0.5,
        transit_hours_to_hub=15.0,
        viability_cfu_ratio=0.92,
        available_drums=10,
        historical_exposure_slot=1,
        observed_propensity=propensity,
        historical_conversion_rate=conv_rate,
    )
    rec = CultureRecallCandidate(
        batch=batch,
        substrate_bm25_raw=2.5,
        methanogen_cosine_raw=0.90,
        transit_proximity_raw=45.0,
        path_ranks={"substrate_bm25": 1},
        rrf_score=rrf,
        load_headroom_ratio=headroom,
    )
    return EligibleCultureCandidate(
        recall_candidate=rec,
        viability_margin=viability_margin,
        remaining_shelf_hours=300.0,
        total_transit_hours=30.0,
        effective_temp_ceiling_c=10.5,
    )


class TestStrainIpsRank(unittest.TestCase):
    def test_extreme_logits_shifted_softmax_no_nan_and_exact_decimal_unity(self) -> None:
        svc = StrainIpsRankService()
        lse_high, probs_high = svc.stable_softmax_decimal([520.0, 518.5, -490.0])
        self.assertTrue(math.isfinite(lse_high))
        self.assertTrue(all(p >= Decimal("0") for p in probs_high))
        self.assertEqual(sum(probs_high), Decimal("1"))

        lse_low, probs_low = svc.stable_softmax_decimal([-550.0, -551.0, -553.0])
        self.assertTrue(math.isfinite(lse_low))
        self.assertEqual(sum(probs_low), Decimal("1"))
        self.assertGreater(probs_low[0], probs_low[1])

    def test_ips_propensity_floor_clips_tiny_propensity_and_lifts_tail_batch(self) -> None:
        svc = StrainIpsRankService()
        pol = _policy(prop_floor=0.05, cap=12.5)
        head_top = _eligible("HEAD-TOP", rrf=0.024, propensity=0.90, conv_rate=0.28, viability_margin=0.50)
        head_mid = _eligible("HEAD-MID", rrf=0.016, propensity=0.85, conv_rate=0.26, viability_margin=0.50)
        tail_quality = _eligible("TAIL-HIGH-VIABILITY", rrf=0.0155, propensity=0.005, conv_rate=0.25, viability_margin=0.50)
        # Without position-bias correction (uniform propensity=0.85), tail sits behind head_mid
        tail_uncorrected = _eligible("TAIL-HIGH-VIABILITY", rrf=0.0155, propensity=0.85, conv_rate=0.25, viability_margin=0.50)

        naive_ranked = svc.rank_single("REQ-IPS-NAIVE", [head_top, head_mid, tail_uncorrected], pol)
        naive_tail = next(e for e in naive_ranked.ranked_entries if e.batch_id == "TAIL-HIGH-VIABILITY")
        naive_mid = next(e for e in naive_ranked.ranked_entries if e.batch_id == "HEAD-MID")
        self.assertGreater(naive_tail.rank, naive_mid.rank)

        debiased = svc.rank_single("REQ-IPS-01", [head_top, head_mid, tail_quality], pol)
        tail_entry = next(e for e in debiased.ranked_entries if e.batch_id == "TAIL-HIGH-VIABILITY")
        mid_entry = next(e for e in debiased.ranked_entries if e.batch_id == "HEAD-MID")
        self.assertLess(tail_entry.rank, mid_entry.rank)
        self.assertEqual(tail_entry.clipped_propensity, 0.05)
        self.assertEqual(tail_entry.ips_weight, 12.5)
        self.assertEqual(debiased.probability_sum_decimal, Decimal("1"))

    def test_batch_one_vs_padded_batch_invariance_within_1e_9(self) -> None:
        svc = StrainIpsRankService()
        pol = _policy()
        cands_a = [
            _eligible("A1", rrf=0.016, propensity=0.60, conv_rate=0.35, viability_margin=0.6),
            _eligible("A2", rrf=0.012, propensity=0.12, conv_rate=0.25, viability_margin=0.4),
            _eligible("A3", rrf=0.010, propensity=0.08, conv_rate=0.20, viability_margin=0.7),
        ]
        cands_b = [
            _eligible("B1", rrf=0.020, propensity=0.80, conv_rate=0.50, viability_margin=0.9),
        ]
        single_a = svc.rank_single("REQ-A", cands_a, pol)
        padded_out = svc.rank_padded_batch(
            [
                BatchRankInput(
                    request_id="REQ-A",
                    candidates=(cands_a[0], cands_a[1], cands_a[2], None, None),
                    mask=(True, True, True, False, False),
                ),
                BatchRankInput(
                    request_id="REQ-B",
                    candidates=(cands_b[0], cands_a[0], None, None, None),
                    mask=(True, False, False, False, False),
                ),
            ],
            policy=pol,
        )
        batched_a = padded_out.results[0]
        self.assertEqual(
            [e.batch_id for e in single_a.ranked_entries],
            [e.batch_id for e in batched_a.ranked_entries],
        )
        for s_entry, b_entry in zip(single_a.ranked_entries, batched_a.ranked_entries):
            self.assertLess(abs(s_entry.raw_logit - b_entry.raw_logit), 1e-9)
            self.assertLess(abs(s_entry.probability_float - b_entry.probability_float), 1e-9)

    def test_all_masked_and_empty_eligible_pool_guards(self) -> None:
        svc = StrainIpsRankService()
        pol = _policy()
        empty_res = svc.rank_single("REQ-EMPTY", [], pol)
        self.assertEqual(empty_res.status, "EMPTY_ELIGIBLE_POOL")
        self.assertEqual(empty_res.probability_sum_decimal, Decimal("0"))

        masked_batch = svc.rank_padded_batch(
            [BatchRankInput("REQ-MASKED", (_eligible("X1", 0.01, 0.5, 0.3), None), (False, False))],
            policy=pol,
        )
        self.assertEqual(masked_batch.results[0].status, "ALL_MASKED_PADDING")
        self.assertEqual(masked_batch.results[0].probability_sum_decimal, Decimal("0"))

    def test_single_candidate_zero_variance_welford_no_div_zero(self) -> None:
        svc = StrainIpsRankService()
        pol = _policy()
        sole = _eligible("SOLE-1", rrf=0.015, propensity=0.5, conv_rate=0.3)
        res = svc.rank_single("REQ-SOLE", [sole], pol)
        self.assertEqual(res.status, "RANKED_OK")
        self.assertEqual(res.ranked_entries[0].probability_decimal, Decimal("1"))

    def test_config_hash_cache_invalidation_on_propensity_floor_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = BioWalStore(Path(tmpdir) / "rank.sqlite3")
            svc = StrainIpsRankService(store=store)
            pol1 = _policy(prop_floor=0.08)
            store.invalidation_hub.bind_config_hash(pol1.config_hash, ())
            cands = [_eligible("C1", 0.015, 0.04, 0.3), _eligible("C2", 0.014, 0.5, 0.35)]
            r1 = svc.rank_single("REQ-C", cands, pol1)
            r2 = svc.rank_single("REQ-C", cands, pol1)
            self.assertFalse(r1.cache_hit)
            self.assertTrue(r2.cache_hit)

            pol2 = _policy(prop_floor=0.20)
            store.invalidation_hub.bind_config_hash(pol2.config_hash, ("strain_ips_rank",))
            r3 = svc.rank_single("REQ-C", cands, pol2)
            self.assertFalse(r3.cache_hit)
            self.assertEqual(r3.config_hash, pol2.config_hash)


if __name__ == "__main__":
    unittest.main()
