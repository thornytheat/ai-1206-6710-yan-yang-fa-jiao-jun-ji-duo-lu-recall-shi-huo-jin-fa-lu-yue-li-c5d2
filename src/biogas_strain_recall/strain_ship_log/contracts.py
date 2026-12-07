"""Contracts for shipment fulfillment archives and thermal quarantine ledger summaries."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ShipmentArchiveRecord:
    """Archived fulfillment outcome pairing live drum pool and isolation tickets."""

    ledger_id: int
    request_id: str
    plant_id: str
    rule_version: int
    config_hash: str
    outcome_status: str
    live_pool: list[dict[str, Any]]
    quarantine_tickets: list[dict[str, Any]]
    allocation_summary: dict[str, Any]
    created_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ledger_id": self.ledger_id,
            "request_id": self.request_id,
            "plant_id": self.plant_id,
            "rule_version": self.rule_version,
            "config_hash": self.config_hash,
            "outcome_status": self.outcome_status,
            "live_pool": list(self.live_pool),
            "quarantine_tickets": list(self.quarantine_tickets),
            "allocation_summary": dict(self.allocation_summary),
            "created_at_utc": self.created_at_utc,
        }


@dataclass(frozen=True)
class ShipmentLedgerSummary:
    """Config-hash-tagged summary of archived live pools and thermal-inactivation tickets."""

    active_rule_version: int
    active_config_hash: str
    total_records: int
    active_hash_records: int
    total_allocated_drums: int
    total_quarantined_drums: int
    quarantine_ticket_count: int
    records: tuple[ShipmentArchiveRecord, ...]
    cache_hit: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_rule_version": self.active_rule_version,
            "active_config_hash": self.active_config_hash,
            "cache_hit": self.cache_hit,
            "total_records": self.total_records,
            "active_hash_records": self.active_hash_records,
            "total_allocated_drums": self.total_allocated_drums,
            "total_quarantined_drums": self.total_quarantined_drums,
            "quarantine_ticket_count": self.quarantine_ticket_count,
            "records": [rec.to_dict() for rec in self.records],
        }
