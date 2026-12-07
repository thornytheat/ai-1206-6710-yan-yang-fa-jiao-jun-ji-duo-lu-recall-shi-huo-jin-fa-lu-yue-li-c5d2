"""Unit tests for bio_rule_vault SQLite WAL optimistic locking, overlap checks, and rollback."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from biogas_strain_recall.bio_rule_vault import BioRuleVaultService, RuleValidationError
from biogas_strain_recall.core import (
    BioWalStore,
    InvalidGraphCycleError,
    RuleOverlapError,
    StaleRuleVersionError,
)


def _policy_dict(max_temp: float = 9.0, ips_floor: float = 0.12) -> dict:
    return {
        "max_transit_temp_c": max_temp,
        "max_thermal_excursion_hours": 3.5,
        "max_transit_duration_hours": 60.0,
        "min_viability_cfu_ratio": 0.70,
        "allow_thermophilic_buffer_c": 2.0,
        "ips_propensity_floor": ips_floor,
        "ips_weight_cap": 10.0,
        "softmax_temperature": 1.0,
        "rrf_k": 60,
    }


class TestBioRuleVault(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "rules.sqlite3"
        self.store = BioWalStore(self.db_path)
        cfg = Path(__file__).resolve().parents[1] / "configs" / "viability_policies.json"
        self.vault = BioRuleVaultService(store=self.store, default_config_path=cfg)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_wal_mode_enabled_and_initial_version_bootstrapped(self) -> None:
        self.assertEqual(self.store.journal_mode().lower(), "wal")
        snap = self.vault.current_policy()
        self.assertEqual(snap.rule_version, 1)
        self.assertEqual(len(snap.config_hash), 64)

    def test_stale_expected_version_rejected_by_optimistic_lock(self) -> None:
        receipt = self.vault.publish(
            expected_version=1,
            policy_params=_policy_dict(max_temp=8.5),
            effective_from_utc="2026-12-01T00:00:00Z",
            effective_until_utc="2027-02-01T00:00:00Z",
            reason="tighten_winter_chain",
        )
        self.assertEqual(receipt.active_version, 2)
        with self.assertRaises(StaleRuleVersionError) as ctx:
            self.vault.publish(
                expected_version=1,
                policy_params=_policy_dict(max_temp=7.0),
                effective_from_utc="2026-12-02T00:00:00Z",
                effective_until_utc="2027-02-01T00:00:00Z",
                reason="stale_attempt",
            )
        self.assertEqual(ctx.exception.error_code, "BSR_STALE_RULE_VERSION")
        self.assertEqual(self.vault.current_policy().rule_version, 2)

    def test_overlapping_non_superseded_window_rejected_while_adjacent_allowed(self) -> None:
        # Publish v2 without superseding v1 ([2026-01-01, 2027-01-01)) -> overlaps v1!
        with self.assertRaises(RuleOverlapError) as ctx:
            self.vault.publish(
                expected_version=1,
                policy_params=_policy_dict(max_temp=8.0),
                effective_from_utc="2026-06-01T00:00:00Z",
                effective_until_utc="2027-06-01T00:00:00Z",
                supersede_active=False,
                allow_overlap_audit=False,
            )
        self.assertEqual(ctx.exception.error_code, "BSR_RULE_WINDOW_OVERLAP")

        # Adjacent half-open [2027-01-01T00:00:00Z, 2028-01-01T00:00:00Z) does NOT overlap!
        receipt = self.vault.publish(
            expected_version=1,
            policy_params=_policy_dict(max_temp=8.0),
            effective_from_utc="2027-01-01T00:00:00Z",
            effective_until_utc="2028-01-01T00:00:00Z",
            supersede_active=False,
        )
        self.assertEqual(receipt.active_version, 2)
        self.assertEqual(receipt.overlap_conflicts, ())

    def test_cyclic_rule_dependency_dag_detected_without_recursion_error(self) -> None:
        with self.assertRaises(InvalidGraphCycleError) as ctx:
            self.vault.publish(
                expected_version=1,
                policy_params=_policy_dict(),
                effective_from_utc="2026-12-01T00:00:00Z",
                effective_until_utc="2027-01-01T00:00:00Z",
                rule_dependency_dag={
                    "thermal_gate": ["ips_rank"],
                    "ips_rank": ["quota_alloc"],
                    "quota_alloc": ["thermal_gate"],
                },
            )
        self.assertEqual(ctx.exception.error_code, "BSR_DEPENDENCY_CYCLE")

    def test_rollback_restores_prior_config_hash_and_invalidates_modules(self) -> None:
        v1 = self.vault.current_policy()
        pub_rec = self.vault.publish(
            expected_version=1,
            policy_params=_policy_dict(max_temp=7.5, ips_floor=0.18),
            effective_from_utc="2026-12-01T00:00:00Z",
            effective_until_utc="2027-01-01T00:00:00Z",
        )
        self.assertNotEqual(pub_rec.config_hash, v1.config_hash)
        self.assertEqual(
            pub_rec.invalidated_modules,
            ("thermal_kill_gate", "strain_ips_rank", "strain_ship_log"),
        )

        rb_rec = self.vault.rollback(expected_version=2, target_version=1, reason="revert_v1")
        self.assertEqual(rb_rec.active_version, 3)
        self.assertEqual(rb_rec.config_hash, v1.config_hash)
        self.assertEqual(self.vault.current_policy().params.max_transit_temp_c, v1.params.max_transit_temp_c)

    def test_invalid_policy_bounds_rejected(self) -> None:
        bad = _policy_dict()
        bad["ips_propensity_floor"] = 0.0
        with self.assertRaises(RuleValidationError) as ctx:
            self.vault.publish(
                expected_version=1,
                policy_params=bad,
                effective_from_utc="2026-12-01T00:00:00Z",
                effective_until_utc="2027-01-01T00:00:00Z",
            )
        self.assertEqual(ctx.exception.error_code, "BSR_INVALID_POLICY")


if __name__ == "__main__":
    unittest.main()
