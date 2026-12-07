"""Public service facade for three-path anaerobic strain recall."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Sequence

from biogas_strain_recall.digester_req_in.contracts import NormalizedDigesterRequest
from .contracts import (
    RecallEvaluationSummary,
    StrainBatchRecord,
    TriPathConfig,
    TriPathRecallResult,
)
from .tri_path_recall import (
    evaluate_recall_against_ground_truth,
    fuse_three_paths_rrf,
)


class CultureTriHitService:
    """Service coordinating heterogeneous three-path strain recall and RRF fusion."""

    def __init__(self, weights_config_path: Path | str | None = None) -> None:
        self.config = self._load_config(weights_config_path)

    def _load_config(self, path: Path | str | None) -> TriPathConfig:
        if path and Path(path).is_file():
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
            pw = raw.get("path_weights") or {}
            bm = raw.get("bm25_params") or {}
            return TriPathConfig(
                weight_substrate=float(pw.get("substrate_bm25", 0.40)),
                weight_methanogen=float(pw.get("methanogen_cosine", 0.35)),
                weight_transit=float(pw.get("transit_viability", 0.25)),
                bm25_k1=float(bm.get("k1", 1.5)),
                bm25_b=float(bm.get("b", 0.75)),
                avg_substrate_terms=float(bm.get("avg_substrate_terms", 4.0)),
                rrf_k=int(raw.get("rrf_k", 60)),
                substrate_idf={str(k): float(v) for k, v in (raw.get("substrate_idf") or {}).items()},
            )
        return TriPathConfig()

    def load_batches(self, inventory_path: Path | str) -> tuple[StrainBatchRecord, ...]:
        raw_items = json.loads(Path(inventory_path).read_text(encoding="utf-8"))
        return tuple(StrainBatchRecord.from_dict(item) for item in raw_items)

    def recall(
        self,
        request: NormalizedDigesterRequest,
        batches: Sequence[StrainBatchRecord],
        top_k: int = 20,
        rrf_k_override: int | None = None,
        path_scale_factors: dict[str, float] | None = None,
    ) -> TriPathRecallResult:
        cfg = self.config
        if rrf_k_override is not None and rrf_k_override > 0:
            cfg = TriPathConfig(
                weight_substrate=cfg.weight_substrate,
                weight_methanogen=cfg.weight_methanogen,
                weight_transit=cfg.weight_transit,
                bm25_k1=cfg.bm25_k1,
                bm25_b=cfg.bm25_b,
                avg_substrate_terms=cfg.avg_substrate_terms,
                rrf_k=int(rrf_k_override),
                substrate_idf=cfg.substrate_idf,
            )
        return fuse_three_paths_rrf(
            req=request,
            batches=batches,
            cfg=cfg,
            top_k=top_k,
            path_scale_factors=path_scale_factors,
        )

    def evaluate_offline(
        self,
        predictions_by_query: dict[str, list[str]],
        positives_by_query: dict[str, set[str]],
        k: int = 5,
    ) -> RecallEvaluationSummary:
        return evaluate_recall_against_ground_truth(
            predictions_by_query=predictions_by_query,
            positives_by_query=positives_by_query,
            k=k,
        )
