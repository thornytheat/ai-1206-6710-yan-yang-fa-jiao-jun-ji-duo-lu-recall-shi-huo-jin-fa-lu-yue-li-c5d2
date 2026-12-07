"""End-to-end integration tests covering CLI, HTTP server, sample data, and multi-module propagation."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from biogas_strain_recall.cli import BiogasRecallPipeline
from biogas_strain_recall.server import create_server


def _http_json(url: str, method: str = "GET", body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class TestEndToEndBiogasRecall(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "e2e.sqlite3"
        self.repo_root = Path(__file__).resolve().parents[1]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_nominal_and_degraded_sample_pipelines_execute_cleanly(self) -> None:
        pipeline = BiogasRecallPipeline(db_path=self.db_path)
        nominal = pipeline.run_nominal_demo()
        self.assertEqual(nominal["processed_count"], 2)
        for out in nominal["outcomes"]:
            self.assertTrue(out["drum_allocation"]["conservation_verified"])
            self.assertEqual(
                out["drum_allocation"]["total_allocated_drums"],
                out["request"]["target_drums"],
            )
            self.assertGreaterEqual(out["thermal_gate"]["quarantined_count"], 1)

        degraded = pipeline.run_degraded_demo()
        self.assertEqual(degraded["total_received"], 3)
        self.assertEqual(degraded["accepted_count"], 2)
        self.assertEqual(degraded["rejected_count"], 1)
        self.assertEqual(degraded["rejected_requests"][0]["error_code"], "BSR_NAIVE_TIMESTAMP")

    def test_cross_module_config_hash_propagation_on_publish_and_rollback(self) -> None:
        pipeline = BiogasRecallPipeline(db_path=self.db_path)
        req_payload = json.loads(
            (self.repo_root / "sample_data" / "digester_requests_nominal.json").read_text(encoding="utf-8")
        )[0]

        res_v1 = pipeline.execute_recall(req_payload)
        hash_v1 = res_v1["policy"]["config_hash"]
        self.assertEqual(res_v1["policy"]["rule_version"], 1)
        # Prime thermal_gate, ips_rank, and ship_log caches for v1
        _ = pipeline.execute_recall(req_payload, archive=False)
        _ = pipeline.ship_log.get_ledger_summary(pipeline.rule_vault.current_policy())

        # Publish tightened transit temp limit (10.5 -> 8.0) so BIO-MESO-2026-005 (9.8C) gets quarantined
        v1_params = pipeline.rule_vault.current_policy().params.to_canonical_dict()
        v1_params["max_transit_temp_c"] = 8.0
        pub = pipeline.rule_vault.publish(
            expected_version=1,
            policy_params=v1_params,
            effective_from_utc="2026-12-01T00:00:00Z",
            effective_until_utc="2027-01-01T00:00:00Z",
            reason="cold_chain_tighten",
        )
        self.assertNotEqual(pub.config_hash, hash_v1)
        self.assertEqual(
            set(pub.invalidated_modules),
            {"thermal_kill_gate", "strain_ips_rank", "strain_ship_log"},
        )

        res_v2 = pipeline.execute_recall(req_payload)
        self.assertEqual(res_v2["policy"]["rule_version"], 2)
        self.assertFalse(res_v2["thermal_gate"]["cache_hit"])
        self.assertFalse(res_v2["ips_ranking"]["cache_hit"])
        quarantined_ids_v2 = {q["batch_id"] for q in res_v2["thermal_gate"]["quarantined"]}
        self.assertIn("BIO-MESO-2026-005", quarantined_ids_v2)

        rb = pipeline.rule_vault.rollback(expected_version=2, target_version=1, reason="restore_baseline")
        self.assertEqual(rb.config_hash, hash_v1)
        res_v3 = pipeline.execute_recall(req_payload)
        quarantined_ids_v3 = {q["batch_id"] for q in res_v3["thermal_gate"]["quarantined"]}
        self.assertNotIn("BIO-MESO-2026-005", quarantined_ids_v3)

    def test_http_server_roundtrip_all_endpoints_and_error_codes(self) -> None:
        server = create_server(host="127.0.0.1", port=0, db_path=str(self.db_path))
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"
            st_h, health = _http_json(f"{base}/healthz")
            self.assertEqual(st_h, 200)
            self.assertEqual(health["status"], "ok")
            self.assertEqual(health["wal_mode"].lower(), "wal")

            st_r, routes = _http_json(f"{base}/routes")
            self.assertEqual(st_r, 200)
            paths = {item["path"] for item in routes["routes"]}
            self.assertIn("/api/strain/recall", paths)
            self.assertIn("/api/strain/rules/publish", paths)

            req_payload = json.loads(
                (self.repo_root / "sample_data" / "digester_requests_nominal.json").read_text(encoding="utf-8")
            )[0]
            st_rec, rec_out = _http_json(f"{base}/api/strain/recall", method="POST", body=req_payload)
            self.assertEqual(st_rec, 200)
            self.assertEqual(rec_out["drum_allocation"]["total_allocated_drums"], 15)

            # Invalid naive timestamp must return HTTP 400 with structured error_code
            bad_req = dict(req_payload)
            bad_req["requested_at_utc"] = "2026-12-06T06:00:00"
            st_bad, bad_out = _http_json(f"{base}/api/strain/recall", method="POST", body=bad_req)
            self.assertEqual(st_bad, 400)
            self.assertEqual(bad_out["error_code"], "BSR_NAIVE_TIMESTAMP")

            # Publish -> stale publish 400 -> rollback -> shiplog
            st_pub, pub_out = _http_json(
                f"{base}/api/strain/rules/publish",
                method="POST",
                body={
                    "expected_version": 1,
                    "policy_params": {
                        "max_transit_temp_c": 8.0,
                        "max_thermal_excursion_hours": 3.0,
                        "max_transit_duration_hours": 60.0,
                        "min_viability_cfu_ratio": 0.70,
                        "ips_propensity_floor": 0.10,
                        "ips_weight_cap": 10.0,
                    },
                    "effective_from_utc": "2026-12-01T00:00:00Z",
                    "effective_until_utc": "2027-01-01T00:00:00Z",
                },
            )
            self.assertEqual(st_pub, 200)
            self.assertEqual(pub_out["active_version"], 2)

            st_stale, stale_out = _http_json(
                f"{base}/api/strain/rules/publish",
                method="POST",
                body={
                    "expected_version": 1,
                    "policy_params": {"max_transit_temp_c": 7.0, "max_thermal_excursion_hours": 3.0,
                                      "max_transit_duration_hours": 60.0, "min_viability_cfu_ratio": 0.7,
                                      "ips_propensity_floor": 0.1, "ips_weight_cap": 10.0},
                    "effective_from_utc": "2026-12-01T00:00:00Z",
                    "effective_until_utc": "2027-01-01T00:00:00Z",
                },
            )
            self.assertEqual(st_stale, 400)
            self.assertEqual(stale_out["error_code"], "BSR_STALE_RULE_VERSION")

            st_rb, rb_out = _http_json(
                f"{base}/api/strain/rules/rollback",
                method="POST",
                body={"expected_version": 2, "target_version": 1},
            )
            self.assertEqual(st_rb, 200)
            self.assertEqual(rb_out["active_version"], 3)

            st_log, log_out = _http_json(f"{base}/api/strain/shiplog?only_active_hash=true")
            self.assertEqual(st_log, 200)
            self.assertGreaterEqual(log_out["ledger"]["total_records"], 1)
        finally:
            server.shutdown()
            server.server_close()

    def test_cli_demo_and_degraded_subcommands_via_subprocess(self) -> None:
        env = {"PYTHONPATH": str(self.repo_root / "src"), "PATH": "/usr/bin:/bin:/usr/local/bin"}
        proc_demo = subprocess.run(
            [sys.executable, "-m", "biogas_strain_recall.cli", "--db-path", str(self.db_path), "demo"],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        demo_json = json.loads(proc_demo.stdout)
        self.assertEqual(demo_json["mode"], "nominal_demo")
        self.assertEqual(demo_json["processed_count"], 2)

        proc_deg = subprocess.run(
            [sys.executable, "-m", "biogas_strain_recall.cli", "--db-path", str(self.db_path), "degraded"],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        deg_json = json.loads(proc_deg.stdout)
        self.assertEqual(deg_json["mode"], "degraded_demo")
        self.assertEqual(deg_json["rejected_count"], 1)

    def test_cli_recall_publish_rollback_and_shiplog_export(self) -> None:
        env = {"PYTHONPATH": str(self.repo_root / "src"), "PATH": "/usr/bin:/bin:/usr/local/bin"}
        req_file = self.root / "single_req.json"
        nominal_items = json.loads(
            (self.repo_root / "sample_data" / "digester_requests_nominal.json").read_text(encoding="utf-8")
        )
        req_file.write_text(json.dumps(nominal_items[1]), encoding="utf-8")

        proc_rec = subprocess.run(
            [sys.executable, "-m", "biogas_strain_recall.cli", "--db-path", str(self.db_path),
             "recall", "--request-file", str(req_file)],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        rec_out = json.loads(proc_rec.stdout)
        self.assertEqual(rec_out["request"]["temperature_regime"], "thermophilic")
        self.assertEqual(rec_out["drum_allocation"]["total_allocated_drums"], 10)

        export_file = self.root / "cli_shiplog.json"
        proc_log = subprocess.run(
            [sys.executable, "-m", "biogas_strain_recall.cli", "--db-path", str(self.db_path),
             "shiplog", "--export-path", str(export_file)],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        log_out = json.loads(proc_log.stdout)
        self.assertTrue(log_out["export"]["atomic_replace"])
        self.assertTrue(export_file.is_file())

    def test_http_unknown_route_and_malformed_json_return_structured_errors(self) -> None:
        server = create_server(host="127.0.0.1", port=0, db_path=str(self.db_path))
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"
            st_404, body_404 = _http_json(f"{base}/api/strain/nonexistent")
            self.assertEqual(st_404, 404)
            self.assertEqual(body_404["error_code"], "BSR_NOT_FOUND")

            req = urllib.request.Request(
                f"{base}/api/strain/recall",
                data=b"{bad json",
                headers={"Content-Type": "application/json", "Content-Length": "9"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(ctx.exception.code, 400)
            err_body = json.loads(ctx.exception.read().decode("utf-8"))
            self.assertEqual(err_body["error_code"], "BSR_MALFORMED_JSON")
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
