"""Contracts for trial allocation plans, warehouse stock, and shipment write-off orders."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class StockBatchBalance:
    """Mutable warehouse drum balance for one culture batch, persisted in strain_stock_ledger."""

    batch_id: str
    consortium_name: str
    regime: str
    initial_drums: int
    available_drums: int
    reserved_drums: int
    shipped_drums: int
    updated_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "consortium_name": self.consortium_name,
            "regime": self.regime,
            "initial_drums": self.initial_drums,
            "available_drums": self.available_drums,
            "reserved_drums": self.reserved_drums,
            "shipped_drums": self.shipped_drums,
            "updated_at_utc": self.updated_at_utc,
        }


@dataclass(frozen=True)
class TrialAllocationPlan:
    """Persisted trial allocation produced by recall; trial never decrements warehouse stock."""

    request_id: str
    plant_id: str
    status: str
    rule_version: int
    config_hash: str
    request_payload: dict[str, Any]
    custom_batches: list[dict[str, Any]] | None
    alloc_plan: dict[str, Any]
    gate_outcome: dict[str, Any]
    created_at_utc: str
    confirmed_at_utc: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "plant_id": self.plant_id,
            "status": self.status,
            "rule_version": self.rule_version,
            "config_hash": self.config_hash,
            "request": self.request_payload,
            "custom_batches": self.custom_batches,
            "drum_allocation": self.alloc_plan,
            "thermal_gate": self.gate_outcome,
            "created_at_utc": self.created_at_utc,
            "confirmed_at_utc": self.confirmed_at_utc,
        }


@dataclass(frozen=True)
class WriteOffLine:
    """One reconciled batch line on a write-off order, marking retained vs re-recalled drums."""

    batch_id: str
    consortium_name: str
    regime: str
    trial_allocated_drums: int
    shipped_drums: int
    retained_drums: int
    reallocated_drums: int
    source: str  # RETAINED | REALLOCATED | RETAINED_PARTIAL
    available_before: int
    available_after: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "consortium_name": self.consortium_name,
            "regime": self.regime,
            "trial_allocated_drums": self.trial_allocated_drums,
            "shipped_drums": self.shipped_drums,
            "retained_drums": self.retained_drums,
            "reallocated_drums": self.reallocated_drums,
            "source": self.source,
            "available_before": self.available_before,
            "available_after": self.available_after,
        }


@dataclass(frozen=True)
class WriteOffOrder:
    """Reconciliation voucher pairing actual shipped drums against the trial plan and stock ledger."""

    writeoff_no: str
    request_id: str
    plant_id: str
    status: str
    rule_version: int
    config_hash: str
    target_drums: int
    total_shipped_drums: int
    retained_drums: int
    reallocated_drums: int
    shortfall_drums: int
    lines: tuple[WriteOffLine, ...]
    quarantine_tickets: tuple[dict[str, Any], ...]
    trial_snapshot: dict[str, Any]
    idempotency_key: str
    created_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "writeoff_no": self.writeoff_no,
            "request_id": self.request_id,
            "plant_id": self.plant_id,
            "status": self.status,
            "rule_version": self.rule_version,
            "config_hash": self.config_hash,
            "target_drums": self.target_drums,
            "total_shipped_drums": self.total_shipped_drums,
            "retained_drums": self.retained_drums,
            "reallocated_drums": self.reallocated_drums,
            "shortfall_drums": self.shortfall_drums,
            "reconciliation": {
                "lines_total": sum(line.shipped_drums for line in self.lines),
                "matches_total_shipped": sum(line.shipped_drums for line in self.lines)
                == self.total_shipped_drums,
                "stock_conservation": self.total_shipped_drums
                == sum(line.available_before - line.available_after for line in self.lines),
            },
            "lines": [line.to_dict() for line in self.lines],
            "quarantine_tickets": [dict(ticket) for ticket in self.quarantine_tickets],
            "trial_snapshot": dict(self.trial_snapshot),
            "idempotency_key": self.idempotency_key,
            "created_at_utc": self.created_at_utc,
        }


@dataclass(frozen=True)
class StockReconciliationSummary:
    """Whole-warehouse stock view used by tests and operational diagnostics."""

    batches: tuple[StockBatchBalance, ...]
    total_initial_drums: int
    total_available_drums: int
    total_shipped_drums: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_initial_drums": self.total_initial_drums,
            "total_available_drums": self.total_available_drums,
            "total_shipped_drums": self.total_shipped_drums,
            "batches": [b.to_dict() for b in self.batches],
        }
