"""SQLite persistence for warehouse stock balances, trial plans, and write-off orders."""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Sequence

from biogas_strain_recall.core import BioWalStore, InsufficientStockError, TrialPlanNotFoundError
from biogas_strain_recall.core.bio_wal_store import utc_now_iso
from .contracts import (
    StockBatchBalance,
    StockReconciliationSummary,
    TrialAllocationPlan,
    WriteOffLine,
    WriteOffOrder,
)


class FulfillmentStore:
    """Stock ledger, movement journal, trial plan, and write-off order storage over BioWalStore."""

    def __init__(self, store: BioWalStore) -> None:
        self.store = store

    # ------------------------------------------------------------------ stock

    def ensure_stock_initialized(self, batches: Sequence[dict[str, Any]]) -> None:
        """Insert stock rows for catalog batches that are not tracked yet; never reset balances."""

        def _upsert(conn: sqlite3.Connection) -> None:
            now_iso = utc_now_iso()
            for item in batches:
                batch_id = str(item["batch_id"])
                drums = max(0, int(item["available_drums"]))
                conn.execute(
                    """
                    INSERT OR IGNORE INTO strain_stock_ledger (
                        batch_id, consortium_name, regime, initial_drums,
                        available_drums, reserved_drums, shipped_drums, updated_at_utc
                    ) VALUES (?, ?, ?, ?, ?, 0, 0, ?)
                    """,
                    (
                        batch_id,
                        str(item["consortium_name"]),
                        str(item["regime"]),
                        drums,
                        drums,
                        now_iso,
                    ),
                )

        self.store.run_write_tx(_upsert)

    def list_balances(self) -> list[StockBatchBalance]:
        def _select(conn: sqlite3.Connection) -> list[StockBatchBalance]:
            rows = conn.execute(
                "SELECT * FROM strain_stock_ledger ORDER BY batch_id ASC"
            ).fetchall()
            return [self._row_to_balance(row) for row in rows]

        return self.store.run_read(_select)

    def stock_summary(self) -> StockReconciliationSummary:
        balances = self.list_balances()
        return StockReconciliationSummary(
            batches=tuple(balances),
            total_initial_drums=sum(b.initial_drums for b in balances),
            total_available_drums=sum(b.available_drums for b in balances),
            total_shipped_drums=sum(b.shipped_drums for b in balances),
        )

    def tx_fetch_balances(self, conn: sqlite3.Connection) -> dict[str, StockBatchBalance]:
        rows = conn.execute("SELECT * FROM strain_stock_ledger").fetchall()
        return {str(row["batch_id"]): self._row_to_balance(row) for row in rows}

    def tx_deduct(
        self,
        conn: sqlite3.Connection,
        request_id: str,
        writeoff_no: str,
        deductions: dict[str, int],
    ) -> dict[str, int]:
        """Authoritatively deduct drums inside an open write tx; fail the whole tx on overflow."""
        balances_after: dict[str, int] = {}
        now_iso = utc_now_iso()
        for batch_id, drums in deductions.items():
            if drums <= 0:
                row = conn.execute(
                    "SELECT available_drums FROM strain_stock_ledger WHERE batch_id = ?",
                    (batch_id,),
                ).fetchone()
                balances_after[batch_id] = int(row["available_drums"]) if row else 0
                continue
            cur = conn.execute(
                """
                UPDATE strain_stock_ledger
                SET available_drums = available_drums - ?,
                    shipped_drums = shipped_drums + ?,
                    updated_at_utc = ?
                WHERE batch_id = ? AND available_drums >= ?
                """,
                (drums, drums, now_iso, batch_id, drums),
            )
            if cur.rowcount == 0:
                row = conn.execute(
                    "SELECT available_drums FROM strain_stock_ledger WHERE batch_id = ?",
                    (batch_id,),
                ).fetchone()
                available = int(row["available_drums"]) if row else 0
                raise InsufficientStockError(batch_id, drums, available)
            row = conn.execute(
                "SELECT available_drums FROM strain_stock_ledger WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()
            balances_after[batch_id] = int(row["available_drums"])
            conn.execute(
                """
                INSERT INTO stock_movement_journal (
                    request_id, writeoff_no, batch_id, movement_type,
                    drums_delta, balance_after, reason, created_at_utc
                ) VALUES (?, ?, ?, 'SHIP_OUT', ?, ?, 'writeoff_confirmation', ?)
                """,
                (request_id, writeoff_no, batch_id, -drums, balances_after[batch_id], now_iso),
            )
        return balances_after

    # ------------------------------------------------------------------ trials

    def save_trial(
        self,
        *,
        request_payload: dict[str, Any],
        custom_batches: list[dict[str, Any]] | None,
        alloc_plan: dict[str, Any],
        gate_outcome: dict[str, Any],
        rule_version: int,
        config_hash: str,
    ) -> TrialAllocationPlan:
        request_id = str(request_payload["request_id"])
        plant_id = str(request_payload["plant_id"])
        now_iso = utc_now_iso()

        def _upsert(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                INSERT INTO trial_allocation_plans (
                    request_id, plant_id, status, rule_version, config_hash,
                    request_json, custom_batches_json, alloc_plan_json,
                    gate_outcome_json, created_at_utc, confirmed_at_utc
                ) VALUES (?, ?, 'TRIAL_READY', ?, ?, ?, ?, ?, ?, ?, NULL)
                ON CONFLICT(request_id) DO UPDATE SET
                    status = excluded.status,
                    rule_version = excluded.rule_version,
                    config_hash = excluded.config_hash,
                    request_json = excluded.request_json,
                    custom_batches_json = excluded.custom_batches_json,
                    alloc_plan_json = excluded.alloc_plan_json,
                    gate_outcome_json = excluded.gate_outcome_json,
                    created_at_utc = excluded.created_at_utc,
                    confirmed_at_utc = NULL
                """,
                (
                    request_id,
                    plant_id,
                    rule_version,
                    config_hash,
                    json.dumps(request_payload, ensure_ascii=False),
                    json.dumps(custom_batches, ensure_ascii=False) if custom_batches is not None else None,
                    json.dumps(alloc_plan, ensure_ascii=False),
                    json.dumps(gate_outcome, ensure_ascii=False),
                    now_iso,
                ),
            )

        self.store.run_write_tx(_upsert)
        return TrialAllocationPlan(
            request_id=request_id,
            plant_id=plant_id,
            status="TRIAL_READY",
            rule_version=rule_version,
            config_hash=config_hash,
            request_payload=request_payload,
            custom_batches=custom_batches,
            alloc_plan=alloc_plan,
            gate_outcome=gate_outcome,
            created_at_utc=now_iso,
        )

    def get_trial(self, request_id: str) -> TrialAllocationPlan | None:
        def _select(conn: sqlite3.Connection) -> TrialAllocationPlan | None:
            row = conn.execute(
                "SELECT * FROM trial_allocation_plans WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            return self._row_to_trial(row) if row else None

        return self.store.run_read(_select)

    def tx_get_trial(self, conn: sqlite3.Connection, request_id: str) -> TrialAllocationPlan:
        row = conn.execute(
            "SELECT * FROM trial_allocation_plans WHERE request_id = ?",
            (request_id,),
        ).fetchone()
        if row is None:
            raise TrialPlanNotFoundError(request_id)
        return self._row_to_trial(row)

    def tx_mark_trial_confirmed(self, conn: sqlite3.Connection, request_id: str) -> None:
        conn.execute(
            "UPDATE trial_allocation_plans SET status = 'CONFIRMED', confirmed_at_utc = ? WHERE request_id = ?",
            (utc_now_iso(), request_id),
        )

    # ---------------------------------------------------------------- writeoff

    def get_writeoff(self, request_id: str) -> WriteOffOrder | None:
        def _select(conn: sqlite3.Connection) -> WriteOffOrder | None:
            row = conn.execute(
                "SELECT * FROM writeoff_orders WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            return self._row_to_writeoff(row) if row else None

        return self.store.run_read(_select)

    def tx_get_writeoff(self, conn: sqlite3.Connection, request_id: str) -> WriteOffOrder | None:
        row = conn.execute(
            "SELECT * FROM writeoff_orders WHERE request_id = ?",
            (request_id,),
        ).fetchone()
        return self._row_to_writeoff(row) if row else None

    def tx_get_writeoff_by_idempotency_key(
        self, conn: sqlite3.Connection, idempotency_key: str
    ) -> WriteOffOrder | None:
        row = conn.execute(
            "SELECT * FROM writeoff_orders WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
        return self._row_to_writeoff(row) if row else None

    def tx_insert_writeoff(self, conn: sqlite3.Connection, order: WriteOffOrder) -> None:
        conn.execute(
            """
            INSERT INTO writeoff_orders (
                writeoff_no, request_id, plant_id, status, rule_version, config_hash,
                target_drums, total_shipped_drums, retained_drums, reallocated_drums,
                shortfall_drums, lines_json, quarantine_json, trial_snapshot_json,
                idempotency_key, created_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                order.writeoff_no,
                order.request_id,
                order.plant_id,
                order.status,
                order.rule_version,
                order.config_hash,
                order.target_drums,
                order.total_shipped_drums,
                order.retained_drums,
                order.reallocated_drums,
                order.shortfall_drums,
                json.dumps([line.to_dict() for line in order.lines], ensure_ascii=False),
                json.dumps([dict(t) for t in order.quarantine_tickets], ensure_ascii=False),
                json.dumps(order.trial_snapshot, ensure_ascii=False),
                order.idempotency_key,
                order.created_at_utc,
            ),
        )

    # ------------------------------------------------------------- row mapping

    @staticmethod
    def _row_to_balance(row: sqlite3.Row) -> StockBatchBalance:
        return StockBatchBalance(
            batch_id=str(row["batch_id"]),
            consortium_name=str(row["consortium_name"]),
            regime=str(row["regime"]),
            initial_drums=int(row["initial_drums"]),
            available_drums=int(row["available_drums"]),
            reserved_drums=int(row["reserved_drums"]),
            shipped_drums=int(row["shipped_drums"]),
            updated_at_utc=str(row["updated_at_utc"]),
        )

    @staticmethod
    def _row_to_trial(row: sqlite3.Row) -> TrialAllocationPlan:
        custom_raw = row["custom_batches_json"]
        return TrialAllocationPlan(
            request_id=str(row["request_id"]),
            plant_id=str(row["plant_id"]),
            status=str(row["status"]),
            rule_version=int(row["rule_version"]),
            config_hash=str(row["config_hash"]),
            request_payload=json.loads(row["request_json"]),
            custom_batches=json.loads(custom_raw) if custom_raw else None,
            alloc_plan=json.loads(row["alloc_plan_json"]),
            gate_outcome=json.loads(row["gate_outcome_json"]),
            created_at_utc=str(row["created_at_utc"]),
            confirmed_at_utc=row["confirmed_at_utc"],
        )

    @staticmethod
    def _row_to_writeoff(row: sqlite3.Row) -> WriteOffOrder:
        lines_raw = json.loads(row["lines_json"])
        lines = tuple(
            WriteOffLine(
                batch_id=str(item["batch_id"]),
                consortium_name=str(item["consortium_name"]),
                regime=str(item["regime"]),
                trial_allocated_drums=int(item["trial_allocated_drums"]),
                shipped_drums=int(item["shipped_drums"]),
                retained_drums=int(item["retained_drums"]),
                reallocated_drums=int(item["reallocated_drums"]),
                source=str(item["source"]),
                available_before=int(item["available_before"]),
                available_after=int(item["available_after"]),
            )
            for item in lines_raw
        )
        return WriteOffOrder(
            writeoff_no=str(row["writeoff_no"]),
            request_id=str(row["request_id"]),
            plant_id=str(row["plant_id"]),
            status=str(row["status"]),
            rule_version=int(row["rule_version"]),
            config_hash=str(row["config_hash"]),
            target_drums=int(row["target_drums"]),
            total_shipped_drums=int(row["total_shipped_drums"]),
            retained_drums=int(row["retained_drums"]),
            reallocated_drums=int(row["reallocated_drums"]),
            shortfall_drums=int(row["shortfall_drums"]),
            lines=lines,
            quarantine_tickets=tuple(dict(item) for item in json.loads(row["quarantine_json"])),
            trial_snapshot=json.loads(row["trial_snapshot_json"]),
            idempotency_key=str(row["idempotency_key"]),
            created_at_utc=str(row["created_at_utc"]),
        )
