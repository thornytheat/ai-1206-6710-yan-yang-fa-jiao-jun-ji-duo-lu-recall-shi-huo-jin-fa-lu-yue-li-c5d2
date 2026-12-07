"""Public service facade for batch-invariant IPS-debiased strain ranking."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Sequence

from biogas_strain_recall.bio_rule_vault.contracts import ActivePolicySnapshot
from biogas_strain_recall.core import BioWalStore
from biogas_strain_recall.thermal_kill_gate.contracts import EligibleCultureCandidate
from .contracts import BatchRankInput, BatchRankOutput, StrainRankResult
from .ips_debiaser import (
    rank_eligible_strains,
    shifted_logsumexp_and_decimal_softmax,
)


class StrainIpsRankService:
    """Config-hash-bound IPS ranker guaranteeing single vs padded-batch invariance."""

    MODULE_CACHE_NS = "strain_ips_rank"

    def __init__(self, store: BioWalStore | None = None, weights_config_path: Path | str | None = None) -> None:
        self._store = store
        self._logit_weights = self._load_logit_weights(weights_config_path)

    def _load_logit_weights(self, path: Path | str | None) -> dict[str, float]:
        if path and Path(path).is_file():
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
            lw = raw.get("logit_weights") or {}
            if lw:
                return {str(k): float(v) for k, v in lw.items()}
        return {
            "rrf_fusion": 3.40,
            "ips_utility": 2.10,
            "viability_margin": 1.65,
            "load_headroom": 1.25,
        }

    def rank_single(
        self,
        request_id: str,
        eligible_candidates: Sequence[EligibleCultureCandidate],
        policy: ActivePolicySnapshot,
        use_cache: bool = True,
    ) -> StrainRankResult:
        sig = ",".join(c.recall_candidate.batch.batch_id for c in eligible_candidates)
        cache_key = f"{request_id}|{sig}|{policy.config_hash}"
        if use_cache and self._store is not None:
            cached = self._store.invalidation_hub.get_cached(
                self.MODULE_CACHE_NS, cache_key, policy.config_hash
            )
            if isinstance(cached, StrainRankResult):
                return StrainRankResult(
                    request_id=cached.request_id,
                    status=cached.status,
                    rule_version=cached.rule_version,
                    config_hash=cached.config_hash,
                    probability_sum_decimal=cached.probability_sum_decimal,
                    ranked_entries=cached.ranked_entries,
                    cache_hit=True,
                )

        result = rank_eligible_strains(
            request_id=request_id,
            candidates=eligible_candidates,
            policy=policy,
            mask=None,
            logit_weights=self._logit_weights,
        )
        if use_cache and self._store is not None:
            self._store.invalidation_hub.put_cached(
                self.MODULE_CACHE_NS, cache_key, policy.config_hash, result
            )
        return result

    def rank_padded_batch(
        self,
        batch_rows: Sequence[BatchRankInput],
        policy: ActivePolicySnapshot,
    ) -> BatchRankOutput:
        results = tuple(
            rank_eligible_strains(
                request_id=row.request_id,
                candidates=row.candidates,
                policy=policy,
                mask=row.mask,
                logit_weights=self._logit_weights,
            )
            for row in batch_rows
        )
        return BatchRankOutput(
            rule_version=policy.rule_version,
            config_hash=policy.config_hash,
            results=results,
        )

    def stable_softmax_decimal(
        self,
        logits: Sequence[float],
        mask: Sequence[bool] | None = None,
        temperature: float = 1.0,
    ) -> tuple[float, list[Decimal]]:
        return shifted_logsumexp_and_decimal_softmax(logits=logits, mask=mask, temperature=temperature)
