"""Tests for trial persistence, idempotent write-off confirmation, stock conservation, and re-recall."""

from __future__ import annotations

import json
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory

from biogas_strain_recall.cli import BiogasRecallPipeline
from biogas_strain_recall.core import TrialPlanNotFoundError
from biogas_strain_recall.core.bio_wal_store import utc_now_iso
from biogas_strain_recall.server import create_server

REPO_ROOT = Path(__file__).resolve().parents[1]


def _http_json(url: str, method: str = "GET", body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class FulfillmentConfirmTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "fulfillment.sqlite3"
        self.pipeline = BiogasRecallPipeline(db_path=self.db_path)
        nominal = json.loads(
            (REPO_ROOT / "sample_data" / "digester_requests_nominal.json").read_text(encoding="utf-8")
        )
        self.req_meso, self.req_therm = nominal[0], nominal[1]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _adjust_stock(self, batch_id: str, consume: int) -> None:
        def _tx(conn):
            conn.execute(
                """
                UPDATE strain_stock_ledger
                SET available_drums = available_drums - ?,
                    shipped_drums = shipped_drums + ?,
                    updated_at_utc = ?
                WHERE batch_id = ?
                """,
                (consume, consume, utc_now_iso(), batch_id),
            )

        self.pipeline.store.run_write_tx(_tx)


class TestTrialDoesNotDeductStock(FulfillmentConfirmTestBase):
    def test_trial_persists_plan_but_keeps_warehouse_stock_untouched(self) -> None:
        # Register the catalog first so the baseline reflects the full warehouse.
        self.pipeline.fulfillment.initialize_stock_from_catalog(self.pipeline.default_batches())
        before = self.pipeline.fulfillment.stock_summary()
        trial = self.pipeline.execute_trial(self.req_meso)

        self.assertEqual(trial["trial_plan"]["status"], "TRIAL_READY")
        self.assertEqual(trial["trial_plan"]["request_id"], self.req_meso["request_id"])
        after = self.pipeline.fulfillment.stock_summary()
        self.assertEqual(after.total_available_drums, before.total_available_drums)
        self.assertEqual(after.total_shipped_drums, before.total_shipped_drums)
        self.assertEqual(after.total_initial_drums, before.total_initial_drums)
        # The trial allocation is retrievable afterwards for confirmation.
        persisted = self.pipeline.fulfillment.get_trial(self.req_meso["request_id"])
        self.assertIsNotNone(persisted)
        assert persisted is not None
        self.assertEqual(
            persisted.alloc_plan["total_allocated_drums"],
            self.req_meso["target_drums"],
        )
        self.assertIsNone(persisted.confirmed_at_utc)

    def test_trial_and_plain_recall_return_equivalent_allocation(self) -> None:
        recall = self.pipeline.execute_recall(self.req_meso, archive=False)
        trial = self.pipeline.execute_trial(self.req_meso)
        self.assertEqual(
            recall["drum_allocation"]["lines"],
            trial["drum_allocation"]["lines"],
        )


class TestWriteOffReconciliation(FulfillmentConfirmTestBase):
    def test_confirm_creates_reconciled_writeoff_and_deducts_stock(self) -> None:
        target = self.req_meso["target_drums"]
        self.pipeline.execute_trial(self.req_meso)
        before = self.pipeline.fulfillment.stock_summary()

        result = self.pipeline.confirm_trial_shipment(self.req_meso["request_id"])
        order = result["writeoff_order"]

        self.assertEqual(order["status"], "WRITTEN_OFF_FULL")
        self.assertEqual(order["total_shipped_drums"], target)
        self.assertEqual(order["shortfall_drums"], 0)
        self.assertTrue(order["reconciliation"]["matches_total_shipped"])
        self.assertTrue(order["reconciliation"]["stock_conservation"])
        # Every line's before/after delta equals shipped drums.
        for line in order["lines"]:
            self.assertEqual(
                line["available_before"] - line["available_after"],
                line["shipped_drums"],
            )
        after = self.pipeline.fulfillment.stock_summary()
        self.assertEqual(after.total_shipped_drums, target)
        self.assertEqual(
            before.total_available_drums - after.total_available_drums,
            target,
        )
        self.assertEqual(
            after.total_initial_drums,
            after.total_available_drums + after.total_shipped_drums,
        )

    def test_confirm_unknown_request_returns_structured_not_found(self) -> None:
        with self.assertRaises(TrialPlanNotFoundError) as ctx:
            self.pipeline.confirm_trial_shipment("REQ-MISSING")
        self.assertEqual(ctx.exception.error_code, "BSR_TRIAL_PLAN_NOT_FOUND")
        self.assertEqual(ctx.exception.http_status, 404)


class TestIdempotentConfirmation(FulfillmentConfirmTestBase):
    def test_retry_after_lost_receipt_returns_same_order_without_double_deduction(self) -> None:
        self.pipeline.execute_trial(self.req_meso)
        first = self.pipeline.confirm_trial_shipment(self.req_meso["request_id"])["writeoff_order"]
        stock_after_first = self.pipeline.fulfillment.stock_summary()

        second = self.pipeline.confirm_trial_shipment(self.req_meso["request_id"])["writeoff_order"]
        stock_after_retry = self.pipeline.fulfillment.stock_summary()

        self.assertEqual(second["writeoff_no"], first["writeoff_no"])
        self.assertEqual(second["idempotency_key"], first["idempotency_key"])
        self.assertEqual(second["lines"], first["lines"])
        self.assertEqual(
            stock_after_retry.total_available_drums,
            stock_after_first.total_available_drums,
        )
        self.assertEqual(
            stock_after_retry.total_shipped_drums,
            stock_after_first.total_shipped_drums,
        )

    def test_explicit_idempotency_key_retry_is_stable(self) -> None:
        self.pipeline.execute_trial(self.req_meso)
        first = self.pipeline.confirm_trial_shipment(
            self.req_meso["request_id"], idempotency_key="client-receipt-001"
        )["writeoff_order"]
        second = self.pipeline.confirm_trial_shipment(
            self.req_meso["request_id"], idempotency_key="client-receipt-001"
        )["writeoff_order"]
        self.assertEqual(first["writeoff_no"], second["writeoff_no"])
        self.assertEqual(first["idempotency_key"], "client-receipt-001")
        # Stock is deducted exactly once across the two keyed calls.
        self.assertEqual(
            self.pipeline.fulfillment.stock_summary().total_shipped_drums,
            self.req_meso["target_drums"],
        )


class TestConcurrentConfirmation(FulfillmentConfirmTestBase):
    def test_concurrent_confirms_never_ship_more_than_available_remainder(self) -> None:
        self.pipeline.execute_trial(self.req_meso)
        self.pipeline.execute_trial(self.req_therm)
        errors: list[tuple[str, str]] = []
        barrier = threading.Barrier(2)

        def _worker(req: dict) -> None:
            barrier.wait()
            try:
                self.pipeline.confirm_trial_shipment(req["request_id"])
            except Exception as exc:  # noqa: BLE001
                errors.append((req["request_id"], getattr(exc, "error_code", type(exc).__name__)))

        threads = [
            threading.Thread(target=_worker, args=(self.req_meso,)),
            threading.Thread(target=_worker, args=(self.req_therm,)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(errors, [])
        stock = self.pipeline.fulfillment.stock_summary()
        self.assertGreaterEqual(stock.total_available_drums, 0)
        for balance in stock.batches:
            self.assertGreaterEqual(balance.available_drums, 0)
        self.assertEqual(
            stock.total_initial_drums,
            stock.total_available_drums + stock.total_shipped_drums,
        )
        expected_shipped = self.req_meso["target_drums"] + self.req_therm["target_drums"]
        self.assertEqual(stock.total_shipped_drums, expected_shipped)

    def test_parallel_retry_of_same_order_deducts_exactly_once(self) -> None:
        self.pipeline.execute_trial(self.req_meso)
        order_numbers: list[str] = []
        barrier = threading.Barrier(4)
        lock = threading.Lock()

        def _worker() -> None:
            barrier.wait()
            order = self.pipeline.confirm_trial_shipment(self.req_meso["request_id"])["writeoff_order"]
            with lock:
                order_numbers.append(order["writeoff_no"])

        threads = [threading.Thread(target=_worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(len(order_numbers), 4)
        self.assertEqual(set(order_numbers), {order_numbers[0]})
        stock = self.pipeline.fulfillment.stock_summary()
        self.assertEqual(stock.total_shipped_drums, self.req_meso["target_drums"])

    def test_scarce_shared_stock_never_overships_under_concurrent_distinct_orders(self) -> None:
        batches = json.loads(
            (REPO_ROOT / "sample_data" / "culture_inventory_batches.json").read_text(encoding="utf-8")
        )
        for batch in batches:
            batch["available_drums"] = 2
        req_a = dict(self.req_meso, request_id="REQ-TIGHT-A", target_drums=10)
        req_b = dict(self.req_meso, request_id="REQ-TIGHT-B", target_drums=10)
        self.pipeline.execute_trial(req_a, custom_batches=batches)
        self.pipeline.execute_trial(req_b, custom_batches=batches)
        orders: dict[str, dict] = {}
        barrier = threading.Barrier(2)
        lock = threading.Lock()

        def _worker(req: dict) -> None:
            barrier.wait()
            order = self.pipeline.confirm_trial_shipment(req["request_id"])["writeoff_order"]
            with lock:
                orders[req["request_id"]] = order

        threads = [threading.Thread(target=_worker, args=(r,)) for r in (req_a, req_b)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        stock = self.pipeline.fulfillment.stock_summary()
        for balance in stock.batches:
            self.assertGreaterEqual(balance.available_drums, 0)
        self.assertEqual(
            stock.total_initial_drums,
            stock.total_available_drums + stock.total_shipped_drums,
        )
        combined_shipped = sum(o["total_shipped_drums"] for o in orders.values())
        self.assertLessEqual(combined_shipped, stock.total_initial_drums)
        self.assertEqual(combined_shipped, stock.total_shipped_drums)

    def test_conditional_deduct_raises_structured_conflict_on_overflow(self) -> None:
        from biogas_strain_recall.core import InsufficientStockError

        self.pipeline.execute_trial(self.req_meso)

        def _tx(conn):
            with self.assertRaises(InsufficientStockError) as ctx:
                self.pipeline.fulfillment.persistence.tx_deduct(
                    conn,
                    request_id="REQ-OVERFLOW",
                    writeoff_no="WO-OVERFLOW",
                    deductions={"BIO-MESO-2026-001": 9999},
                )
            self.assertEqual(ctx.exception.error_code, "BSR_INSUFFICIENT_STOCK")
            self.assertEqual(ctx.exception.http_status, 409)

        # The exception must not corrupt the connection or leave a committed movement.
        self.pipeline.store.run_write_tx(_tx)
        rows = self.pipeline.store.run_read(
            lambda conn: conn.execute(
                "SELECT COUNT(*) AS c FROM stock_movement_journal WHERE request_id = 'REQ-OVERFLOW'"
            ).fetchone()
        )
        self.assertEqual(int(rows["c"]), 0)


class TestStockDriftRetentionAndReallocation(FulfillmentConfirmTestBase):
    def test_partial_stock_drift_keeps_prepared_drums_and_reallocates_only_deficit(self) -> None:
        trial = self.pipeline.execute_trial(self.req_meso)
        trial_lines = {
            line["batch_id"]: line["allocated_drums"]
            for line in trial["drum_allocation"]["lines"]
        }
        target_batch = "BIO-MESO-2026-001"
        # Drain the whole batch between trial and confirm; its prepared drums must be re-recalled.
        self._adjust_stock(target_batch, trial_lines[target_batch] + 9)

        order = self.pipeline.confirm_trial_shipment(self.req_meso["request_id"])["writeoff_order"]
        self.assertEqual(order["status"], "WRITTEN_OFF_FULL")
        self.assertEqual(order["total_shipped_drums"], self.req_meso["target_drums"])
        self.assertGreater(order["reallocated_drums"], 0)

        by_batch = {line["batch_id"]: line for line in order["lines"]}
        drained = by_batch[target_batch]
        self.assertEqual(drained["source"], "REALLOCATED")
        self.assertEqual(drained["retained_drums"], 0)
        # Untouched batches keep their prepared allocation verbatim (no full-order reshuffle).
        for batch_id, trial_drums in trial_lines.items():
            if batch_id == target_batch:
                continue
            line = by_batch[batch_id]
            self.assertEqual(line["retained_drums"], trial_drums)
        self.assertTrue(order["reconciliation"]["stock_conservation"])

    def test_partial_remainder_clips_retained_line_without_reshuffling_others(self) -> None:
        trial = self.pipeline.execute_trial(self.req_meso)
        target_batch = "BIO-MESO-2026-001"
        trial_qty = next(
            line["allocated_drums"]
            for line in trial["drum_allocation"]["lines"]
            if line["batch_id"] == target_batch
        )
        # Leave only 2 of the 5 prepared drums available (initial stock for this batch is 14).
        initial = next(
            b.available_drums
            for b in self.pipeline.fulfillment.stock_summary().batches
            if b.batch_id == target_batch
        )
        self._adjust_stock(target_batch, initial - 2)

        order = self.pipeline.confirm_trial_shipment(self.req_meso["request_id"])["writeoff_order"]
        clipped = next(line for line in order["lines"] if line["batch_id"] == target_batch)
        self.assertEqual(clipped["source"], "RETAINED_PARTIAL")
        self.assertEqual(clipped["retained_drums"], 2)
        self.assertEqual(order["total_shipped_drums"], self.req_meso["target_drums"])
        self.assertEqual(order["shortfall_drums"], 0)
        self.assertTrue(order["reconciliation"]["matches_total_shipped"])

    def test_writes_movement_journal_per_deducted_batch(self) -> None:
        self.pipeline.execute_trial(self.req_meso)
        self.pipeline.confirm_trial_shipment(self.req_meso["request_id"])

        def _read(conn):
            return conn.execute(
                "SELECT batch_id, drums_delta, balance_after FROM stock_movement_journal "
                "WHERE request_id = ? ORDER BY batch_id",
                (self.req_meso["request_id"],),
            ).fetchall()

        rows = self.pipeline.store.run_read(_read)
        self.assertGreaterEqual(len(rows), 1)
        for row in rows:
            self.assertLess(int(row["drums_delta"]), 0)
            self.assertGreaterEqual(int(row["balance_after"]), 0)


class TestRuleDrivenReRecall(FulfillmentConfirmTestBase):
    def test_new_prohibition_rule_releases_banned_prepared_drums_and_re_recalls_deficit(self) -> None:
        trial = self.pipeline.execute_trial(self.req_meso)
        trial_005 = next(
            line["allocated_drums"]
            for line in trial["drum_allocation"]["lines"]
            if line["batch_id"] == "BIO-MESO-2026-005"
        )
        # Tighten excursion hours 4.0 -> 2.0 so only BIO-MESO-2026-005 (3.2h) gets quarantined.
        params = self.pipeline.rule_vault.current_policy().params.to_canonical_dict()
        params["max_thermal_excursion_hours"] = 2.0
        self.pipeline.rule_vault.publish(
            expected_version=1,
            policy_params=params,
            effective_from_utc="2026-12-01T00:00:00Z",
            effective_until_utc="2027-01-01T00:00:00Z",
            reason="tighten_excursion",
        )

        order = self.pipeline.confirm_trial_shipment(self.req_meso["request_id"])["writeoff_order"]
        quarantined = {ticket["batch_id"] for ticket in order["quarantine_tickets"]}
        self.assertIn("BIO-MESO-2026-005", quarantined)
        self.assertNotIn("BIO-MESO-2026-001", quarantined)

        by_batch = {line["batch_id"]: line for line in order["lines"]}
        self.assertEqual(by_batch["BIO-MESO-2026-005"]["retained_drums"], 0)
        self.assertEqual(by_batch["BIO-MESO-2026-005"]["source"], "REALLOCATED")
        # The banned batch's prepared drums are recovered from other eligible batches.
        self.assertEqual(order["reallocated_drums"], trial_005)
        self.assertEqual(order["total_shipped_drums"], self.req_meso["target_drums"])
        self.assertTrue(order["reconciliation"]["stock_conservation"])

    def test_all_batches_banned_produces_partial_writeoff_with_negative_no_balance(self) -> None:
        self.pipeline.execute_trial(self.req_meso)
        params = self.pipeline.rule_vault.current_policy().params.to_canonical_dict()
        params["max_transit_temp_c"] = 8.0
        self.pipeline.rule_vault.publish(
            expected_version=1,
            policy_params=params,
            effective_from_utc="2026-12-01T00:00:00Z",
            effective_until_utc="2027-01-01T00:00:00Z",
            reason="cold_chain_lockdown",
        )
        order = self.pipeline.confirm_trial_shipment(self.req_meso["request_id"])["writeoff_order"]
        self.assertEqual(order["status"], "WRITTEN_OFF_PARTIAL")
        self.assertEqual(order["total_shipped_drums"], 0)
        self.assertEqual(order["shortfall_drums"], self.req_meso["target_drums"])
        self.assertEqual(self.pipeline.fulfillment.stock_summary().total_shipped_drums, 0)


class TestFulfillmentHttpApi(FulfillmentConfirmTestBase):
    def test_trial_confirm_writeoff_stock_http_roundtrip_and_404(self) -> None:
        server = create_server(host="127.0.0.1", port=0, db_path=str(self.db_path))
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"
            st_trial, trial_out = _http_json(
                f"{base}/api/strain/trial", method="POST", body=self.req_meso
            )
            self.assertEqual(st_trial, 200)
            self.assertEqual(trial_out["trial_plan"]["status"], "TRIAL_READY")

            st_stock, stock_out = _http_json(f"{base}/api/strain/stock")
            self.assertEqual(st_stock, 200)
            self.assertEqual(stock_out["stock"]["total_shipped_drums"], 0)

            st_conf, conf_out = _http_json(
                f"{base}/api/strain/confirm",
                method="POST",
                body={"request_id": self.req_meso["request_id"]},
            )
            self.assertEqual(st_conf, 200)
            writeoff_no = conf_out["writeoff_order"]["writeoff_no"]

            st_retry, retry_out = _http_json(
                f"{base}/api/strain/confirm",
                method="POST",
                body={"request_id": self.req_meso["request_id"]},
            )
            self.assertEqual(st_retry, 200)
            self.assertEqual(retry_out["writeoff_order"]["writeoff_no"], writeoff_no)

            st_wo, wo_out = _http_json(
                f"{base}/api/strain/writeoff?request_id={self.req_meso['request_id']}"
            )
            self.assertEqual(st_wo, 200)
            self.assertEqual(wo_out["writeoff_order"]["writeoff_no"], writeoff_no)

            st_missing, missing_out = _http_json(
                f"{base}/api/strain/writeoff?request_id=NOPE"
            )
            self.assertEqual(st_missing, 404)
            self.assertEqual(missing_out["error_code"], "BSR_WRITEOFF_NOT_FOUND")
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
