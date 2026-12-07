"""Strict UTC half-open viability window and thermal-inactivation quarantine gate."""

from .contracts import (
    EligibleCultureCandidate,
    QuarantineTicket,
    ThermalGateOutcome,
)
from .service import ThermalKillGateService

__all__ = [
    "EligibleCultureCandidate",
    "QuarantineTicket",
    "ThermalGateOutcome",
    "ThermalKillGateService",
]
