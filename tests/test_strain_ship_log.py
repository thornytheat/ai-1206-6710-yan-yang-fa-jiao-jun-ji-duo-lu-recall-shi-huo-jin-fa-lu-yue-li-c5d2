"""Unit tests for strain_ship_log archival, config_hash cache invalidation, and atomic export."""

from __future__ import annotations

import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from biogas_strain_recall.bio_rule_vault import ActivePolicySnapshot, RulePolicyParams
from biogas_strain_recall.core import BioWalStore, ReadOnlyStorageError, compute_config_hash
from biogas_strain_recall.culture_tri_hit import CultureRecallCandidate, StrainBatchRecord
from biogas_strain_recall.digester_req_in import parse_digester_request
from biogas_strain_recall.drum_quota_alloc import DrumAllocationLine, DrumAllocationPlan
from biogas_strain_recall.strain_ship_log import StrainShipLogService
from biogas_strain_recall.thermal_kill_gate import QuarantineTicket, ThermalGateOutcome


def _policy(max_temp: float, ver: int) -> ActivePolicySnapshot:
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
        reason="ship_test",
        params=params,
    )


def _sample_req(req_id: str = "REQ-SHIP-01"):
    return parse_digester_request(
        {
            "request_id": req_id,
            "plant_id": "WWTP-ARCHIVE-01",
            "temperature_regime": "mesophilic",
            "target_temp_c": 37.0,
            "cod_load_mg_l": 20000.0,
            "vfa_tolerance_mg_l": 3000.0,
            "ammonia_nh4_mg_l": 1500.0,
            "ph_target": 7.1,
            "target_drums": 6,
            "requested_at_utc": "2026-12-06T06:00:00Z",
            "transit_eta_hours": 16.0,
            "ambient_route_temp_c": 8.0,
            "substrate_tags": ["brewery_spent"],
        }
    )


def _sample_gate_and_plan(req_id: str, pol: ActivePolicySnapshot, quarantine_only: bool = False):
    ticket = QuarantineTicket(
        ticket_id="QRN-ABC1234567",
        request_id=req_id,
        batch_id="B-COOKED",
        consortium_name="HeatDamaged-L2",
        quarantined_drums=5,
        severity="CRITICAL",
        reason_codes=("THERMAL_EXCURSION_OVERHEAT",),
        peak_observed_temp_c=15.0,
        thermal_excursion_hours=6.0,
        total_transit_hours=30.0,
        viability_cfu_ratio=0.40,
        rule_version=pol.rule_version,
        config_hash=pol.config_hash,
    )
    if quarantine_only:
        gate = ThermalGateOutcome(
            request_id=req_id,
            status="ALL_BATCHES_QUARANTINED",
            rule_version=pol.rule_version,
            config_hash=pol.config_hash,
            eligible=(),
            quarantined=(ticket,),
        )
        plan = DrumAllocationPlan(
            request_id=req_id,
            status="NO_ELIGIBLE_DRUMS",
            target_drums=6,
            total_available_drums=0,
            total_allocated_drums=0,
            shortfall_drums=6,
            conservation_verified=True,
            lines=(),
        )
        return gate, plan

    gate = ThermalGateOutcome(
        request_id=req_id,
        status="ELIGIBLE_POOL_READY",
        rule_version=pol.rule_version,
        config_hash=pol.config_hash,
        eligible=(),
        quarantined=(ticket,),
    )
    line = DrumAllocationLine(
        batch_id="B-LIVE",
        consortium_name="Methanosaeta-M4",
        rank=1,
        available_drums=10,
        allocated_drums=6,
        share_weight_decimal=Decimal("1"),
        exact_quota_decimal=Decimal("6"),
        remainder_decimal=Decimal("0"),
        capped_by_stock=False,
    )
    plan = DrumAllocationPlan(
        request_id=req_id,
        status="FULL_QUOTA_CONSERVED",
        target_drums=6,
        total_available_drums=10,
        total_allocated_drums=6,
        shortfall_drums=0,
        conservation_verified=True,
        lines=(line,),
    )
    return gate, plan


class TestStrainShipLog(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = BioWalStore(self.root / "ship.sqlite3")
        self.svc = StrainShipLogService(store=self.store)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_archive_live_pool_and_quarantine_ticket(self) -> None:
        pol = _policy(10.5, 1)
        self.store.invalidation_hub.bind_config_hash(pol.config_hash, ())
        gate, plan = _sample_gate_and_plan("REQ-SHIP-01", pol)
        rec = self.svc.archive_fulfillment(_sample_req("REQ-SHIP-01"), pol, gate, plan)
        self.assertEqual(rec.outcome_status, "LIVE_POOL_FULL_SHIPMENT")
        self.assertEqual(len(rec.live_pool), 1)
        self.assertEqual(len(rec.quarantine_tickets), 1)

    def test_quarantine_only_archive_status(self) -> None:
        pol = _policy(10.5, 1)
        self.store.invalidation_hub.bind_config_hash(pol.config_hash, ())
        gate, plan = _sample_gate_and_plan("REQ-QONLY", pol, quarantine_only=True)
        rec = self.svc.archive_fulfillment(_sample_req("REQ-QONLY"), pol, gate, plan)
        self.assertEqual(rec.outcome_status, "QUARANTINE_ONLY_NO_SHIPMENT")
        self.assertEqual(rec.allocation_summary["total_allocated_drums"], 0)

    def test_config_hash_invalidation_purges_cached_shiplog_summary(self) -> None:
        pol_v1 = _policy(10.5, 1)
        self.store.invalidation_hub.bind_config_hash(pol_v1.config_hash, ())
        gate, plan = _sample_gate_and_plan("REQ-C1", pol_v1)
        self.svc.archive_fulfillment(_sample_req("REQ-C1"), pol_v1, gate, plan)

        s1 = self.svc.get_ledger_summary(pol_v1)
        s2 = self.svc.get_ledger_summary(pol_v1)
        self.assertFalse(s1.cache_hit)
        self.assertTrue(s2.cache_hit)

        pol_v2 = _policy(8.0, 2)
        self.store.invalidation_hub.bind_config_hash(pol_v2.config_hash, ("strain_ship_log",))
        s3 = self.svc.get_ledger_summary(pol_v2, only_active_hash=True)
        self.assertFalse(s3.cache_hit)
        self.assertEqual(s3.active_config_hash, pol_v2.config_hash)
        self.assertEqual(s3.total_records, 0)

    def test_atomic_json_export_writes_valid_snapshot(self) -> None:
        pol = _policy(10.5, 1)
        self.store.invalidation_hub.bind_config_hash(pol.config_hash, ())
        gate, plan = _sample_gate_and_plan("REQ-EXP", pol)
        self.svc.archive_fulfillment(_sample_req("REQ-EXP"), pol, gate, plan)
        out_file = self.root / "exports" / "ledger_snapshot.json"
        res = self.svc.export_ledger(pol, primary_path=out_file)
        self.assertTrue(res["export"]["atomic_replace"])
        self.assertFalse(res["export"]["used_fallback"])
        loaded = json.loads(out_file.read_text(encoding="utf-8"))
        self.assertEqual(loaded["total_allocated_drums"], 6)

    def test_readonly_parent_file_triggers_fallback_export_without_chmod(self) -> None:
        pol = _policy(10.5, 1)
        self.store.invalidation_hub.bind_config_hash(pol.config_hash, ())
        blocker_file = self.root / "regular_file_blocker"
        blocker_file.write_text("occupied", encoding="utf-8")
        unwritable_primary = blocker_file / "cannot_create_dir" / "ledger.json"
        fallback = self.root / "fallback_ledger.json"

        res = self.svc.export_ledger(pol, primary_path=unwritable_primary, fallback_path=fallback)
        self.assertTrue(res["export"]["used_fallback"])
        self.assertEqual(res["export"]["primary_error"]["error_code"], "BSR_READONLY_STORAGE")
        self.assertTrue(fallback.is_file())

    def test_unwritable_store_path_raises_structured_readonly_error(self) -> None:
        blocker_file = self.root / "db_parent_blocker"
        blocker_file.write_text("occupied", encoding="utf-8")
        with self.assertRaises(ReadOnlyStorageError) as ctx:
            BioWalStore(blocker_file / "nested.sqlite3")
        self.assertEqual(ctx.exception.error_code, "BSR_READONLY_STORAGE")


if __name__ == "__main__":
    unittest.main()
