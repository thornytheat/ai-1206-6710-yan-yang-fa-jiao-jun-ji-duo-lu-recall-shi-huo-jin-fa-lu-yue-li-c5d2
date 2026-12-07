"""Public service facade for thermal-inactivation and viability gating with config_hash caching."""

from __future__ import annotations

from typing import Any, Sequence

from biogas_strain_recall.bio_rule_vault.contracts import ActivePolicySnapshot
from biogas_strain_recall.core import BioWalStore
from biogas_strain_recall.culture_tri_hit.contracts import CultureRecallCandidate
from biogas_strain_recall.digester_req_in.contracts import NormalizedDigesterRequest
from .contracts import ThermalGateOutcome
from .viability_gate import run_thermal_gate


class ThermalKillGateService:
    """Config-hash-aware viability and thermal-inactivation gate service."""

    MODULE_CACHE_NS = "thermal_kill_gate"

    def __init__(self, store: BioWalStore | None = None) -> None:
        self._store = store

    def evaluate(
        self,
        request: NormalizedDigesterRequest,
        candidates: Sequence[CultureRecallCandidate],
        policy: ActivePolicySnapshot,
        use_cache: bool = True,
    ) -> ThermalGateOutcome:
        cand_sig = ",".join(c.batch.batch_id for c in candidates)
        cache_key = f"{request.request_id}|{request.requested_at_iso}|{request.ambient_route_temp_c}|{cand_sig}|{policy.config_hash}"
        if use_cache and self._store is not None:
            cached = self._store.invalidation_hub.get_cached(
                self.MODULE_CACHE_NS, cache_key, policy.config_hash
            )
            if isinstance(cached, ThermalGateOutcome):
                return ThermalGateOutcome(
                    request_id=cached.request_id,
                    status=cached.status,
                    rule_version=cached.rule_version,
                    config_hash=cached.config_hash,
                    eligible=cached.eligible,
                    quarantined=cached.quarantined,
                    cache_hit=True,
                )

        outcome = run_thermal_gate(request=request, candidates=candidates, policy=policy)
        if use_cache and self._store is not None:
            self._store.invalidation_hub.put_cached(
                self.MODULE_CACHE_NS, cache_key, policy.config_hash, outcome
            )
        return outcome

    def summarize_quarantine_reasons(self, outcome: ThermalGateOutcome) -> dict[str, Any]:
        reason_counts: dict[str, int] = {}
        severity_counts: dict[str, int] = {}
        locked_drums = 0
        for ticket in outcome.quarantined:
            locked_drums += ticket.quarantined_drums
            severity_counts[ticket.severity] = severity_counts.get(ticket.severity, 0) + 1
            for code in ticket.reason_codes:
                reason_counts[code] = reason_counts.get(code, 0) + 1
        return {
            "request_id": outcome.request_id,
            "rule_version": outcome.rule_version,
            "config_hash": outcome.config_hash,
            "locked_drums": locked_drums,
            "reason_counts": reason_counts,
            "severity_counts": severity_counts,
        }
