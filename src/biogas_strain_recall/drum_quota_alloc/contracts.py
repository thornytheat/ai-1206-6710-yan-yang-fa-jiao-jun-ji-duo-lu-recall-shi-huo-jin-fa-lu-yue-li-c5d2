"""Contracts for capacity-aware integer drum quota conservation."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any


@dataclass(frozen=True)
class DrumAllocationLine:
    """Integer drum allocation assigned to one eligible anaerobic culture batch."""

    batch_id: str
    consortium_name: str
    rank: int
    available_drums: int
    allocated_drums: int
    share_weight_decimal: Decimal
    exact_quota_decimal: Decimal
    remainder_decimal: Decimal
    capped_by_stock: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "consortium_name": self.consortium_name,
            "rank": self.rank,
            "available_drums": self.available_drums,
            "allocated_drums": self.allocated_drums,
            "share_weight_decimal": str(self.share_weight_decimal),
            "exact_quota_decimal": str(self.exact_quota_decimal),
            "remainder_decimal": str(self.remainder_decimal),
            "capped_by_stock": self.capped_by_stock,
        }


@dataclass(frozen=True)
class DrumAllocationPlan:
    """Complete integer drum allocation plan with exact conservation accounting."""

    request_id: str
    status: str
    target_drums: int
    total_available_drums: int
    total_allocated_drums: int
    shortfall_drums: int
    conservation_verified: bool
    lines: tuple[DrumAllocationLine, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "status": self.status,
            "target_drums": self.target_drums,
            "total_available_drums": self.total_available_drums,
            "total_allocated_drums": self.total_allocated_drums,
            "shortfall_drums": self.shortfall_drums,
            "conservation_verified": self.conservation_verified,
            "lines": [line.to_dict() for line in self.lines],
        }
