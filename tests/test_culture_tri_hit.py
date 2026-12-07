"""Unit tests for culture_tri_hit heterogeneous three-path recall and RRF fusion."""

from __future__ import annotations

import unittest
from pathlib import Path

from biogas_strain_recall.culture_tri_hit import CultureTriHitService, StrainBatchRecord
from biogas_strain_recall.digester_req_in import parse_digester_request


def _make_req(regime: str = "mesophilic", cod: float = 20000.0, tags: list[str] | None = None):
    return parse_digester_request(
        {
            "request_id": "REQ-TRI-01",
            "plant_id": "WWTP-TRI-PLANT",
            "temperature_regime": regime,
            "target_temp_c": 37.0 if regime == "mesophilic" else 55.0,
            "cod_load_mg_l": cod,
            "vfa_tolerance_mg_l": 3200.0,
            "ammonia_nh4_mg_l": 1800.0,
            "ph_target": 7.2,
            "target_drums": 10,
            "requested_at_utc": "2026-12-06T06:00:00Z",
            "transit_eta_hours": 18.0,
            "ambient_route_temp_c": 8.0,
            "substrate_tags": tags or ["brewery_spent", "starch_slurry"],
            "desired_methanogen_profile": [0.9, 0.5, 0.8, 0.6, 0.5, 0.3],
        }
    )


def _sample_batches() -> list[StrainBatchRecord]:
    cfg_dir = Path(__file__).resolve().parents[1] / "sample_data"
    svc = CultureTriHitService()
    return list(svc.load_batches(cfg_dir / "culture_inventory_batches.json"))


class TestCultureTriHit(unittest.TestCase):
    def setUp(self) -> None:
        cfg_path = Path(__file__).resolve().parents[1] / "configs" / "strain_catalog_weights.json"
        self.svc = CultureTriHitService(weights_config_path=cfg_path)
        self.batches = _sample_batches()

    def test_heterogeneous_scale_invariance_under_1000x_multiplier(self) -> None:
        req = _make_req()
        baseline = self.svc.recall(req, self.batches, top_k=10)
        scaled_bm25 = self.svc.recall(
            req,
            self.batches,
            top_k=10,
            path_scale_factors={"substrate_bm25": 1000.0, "methanogen_cosine": 0.01, "transit_viability": 500.0},
        )
        self.assertEqual(baseline.status, "RECALL_HIT")
        self.assertEqual(
            [c.batch.batch_id for c in baseline.candidates],
            [c.batch.batch_id for c in scaled_bm25.candidates],
        )
        self.assertEqual(
            [round(c.rrf_score, 12) for c in baseline.candidates],
            [round(c.rrf_score, 12) for c in scaled_bm25.candidates],
        )

    def test_empty_inventory_pool_returns_safe_status(self) -> None:
        req = _make_req()
        res = self.svc.recall(req, [])
        self.assertEqual(res.status, "EMPTY_RECALL_POOL")
        self.assertEqual(res.candidates, ())

    def test_extreme_load_zero_hit_guard(self) -> None:
        req = _make_req(cod=150000.0, tags=["unmatched_chemical"])
        res = self.svc.recall(req, self.batches)
        self.assertEqual(res.status, "EMPTY_RECALL_POOL")
        self.assertEqual(len(res.candidates), 0)

    def test_regime_isolation_excludes_thermophilic_for_mesophilic_query(self) -> None:
        req = _make_req(regime="mesophilic")
        res = self.svc.recall(req, self.batches)
        self.assertTrue(all(c.batch.regime == "mesophilic" for c in res.candidates))

    def test_offline_evaluation_handles_empty_positive_ground_truth_without_div_zero(self) -> None:
        summary_empty = self.svc.evaluate_offline(
            predictions_by_query={"Q1": ["B1", "B2"], "Q2": ["B3"]},
            positives_by_query={"Q1": set(), "Q2": set()},
            k=3,
        )
        self.assertEqual(summary_empty.status, "NO_POSITIVE_GROUND_TRUTH")
        self.assertEqual(summary_empty.empty_ground_truth_queries, 2)
        self.assertEqual(summary_empty.mean_ndcg_at_k, 0.0)

        summary_mixed = self.svc.evaluate_offline(
            predictions_by_query={"Q1": ["B1", "B2"], "Q2": ["B3"]},
            positives_by_query={"Q1": {"B1"}, "Q2": set()},
            k=2,
        )
        self.assertEqual(summary_mixed.status, "OK")
        self.assertEqual(summary_mixed.evaluated_queries, 1)
        self.assertAlmostEqual(summary_mixed.mean_ndcg_at_k, 1.0, places=9)

    def test_rrf_k_override_changes_score_smoothly_preserving_top_hit(self) -> None:
        req = _make_req()
        r60 = self.svc.recall(req, self.batches, rrf_k_override=60)
        r10 = self.svc.recall(req, self.batches, rrf_k_override=10)
        self.assertGreater(r10.candidates[0].rrf_score, r60.candidates[0].rrf_score)
        self.assertEqual(r10.candidates[0].batch.batch_id, r60.candidates[0].batch.batch_id)


if __name__ == "__main__":
    unittest.main()
