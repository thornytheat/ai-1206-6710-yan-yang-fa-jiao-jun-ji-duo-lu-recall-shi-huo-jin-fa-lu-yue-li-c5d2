"""Heterogeneous three-path recall algorithms (BM25, Cosine, Transit Proximity) and RRF fusion."""

from __future__ import annotations

import math
from typing import Sequence

from biogas_strain_recall.digester_req_in.contracts import NormalizedDigesterRequest
from .contracts import (
    CultureRecallCandidate,
    RecallEvaluationSummary,
    StrainBatchRecord,
    TriPathConfig,
    TriPathRecallResult,
)


def compute_substrate_bm25(
    req: NormalizedDigesterRequest,
    batch: StrainBatchRecord,
    cfg: TriPathConfig,
    scale_factor: float = 1.0,
) -> float:
    """Inverted substrate-affinity BM25 score across requested effluent tags."""
    if req.temperature_regime != batch.regime:
        return 0.0
    doc_len = max(1, len(batch.substrate_affinities))
    norm_len = doc_len / max(1.0, cfg.avg_substrate_terms)
    score = 0.0
    for tag in req.substrate_tags:
        tf = batch.substrate_affinities.get(tag, 0.0)
        if tf <= 0.0:
            continue
        idf = cfg.substrate_idf.get(tag, 1.8)
        denom = tf + cfg.bm25_k1 * (1.0 - cfg.bm25_b + cfg.bm25_b * norm_len)
        score += idf * ((tf * (cfg.bm25_k1 + 1.0)) / max(1e-9, denom))
    return score * max(1e-12, scale_factor)


def compute_methanogen_cosine(
    req: NormalizedDigesterRequest,
    batch: StrainBatchRecord,
    scale_factor: float = 1.0,
) -> float:
    """L2 cosine similarity between desired methanogen vector and batch consortium vector."""
    if req.temperature_regime != batch.regime:
        return -1.0
    vec_a = req.desired_methanogen_profile
    vec_b = batch.methanogen_vector
    if len(vec_a) != len(vec_b) or not vec_a:
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a <= 1e-12 or norm_b <= 1e-12:
        return 0.0
    cosine = max(-1.0, min(1.0, dot / (norm_a * norm_b)))
    return cosine * max(1e-12, scale_factor)


def compute_load_headroom(req: NormalizedDigesterRequest, batch: StrainBatchRecord) -> float:
    """Compute minimum fractional capacity headroom across COD, VFA, NH4, and pH."""
    if req.temperature_regime != batch.regime:
        return -1.0
    if req.ph_target < batch.ph_min or req.ph_target > batch.ph_max:
        return -1.0
    cod_margin = (batch.cod_ceiling_mg_l - req.cod_load_mg_l) / max(1.0, batch.cod_ceiling_mg_l)
    vfa_margin = (batch.vfa_ceiling_mg_l - req.vfa_tolerance_mg_l) / max(1.0, batch.vfa_ceiling_mg_l)
    nh4_margin = (batch.ammonia_ceiling_mg_l - req.ammonia_nh4_mg_l) / max(1.0, batch.ammonia_ceiling_mg_l)
    return min(cod_margin, vfa_margin, nh4_margin)


def compute_transit_proximity(
    req: NormalizedDigesterRequest,
    batch: StrainBatchRecord,
    scale_factor: float = 1.0,
) -> float:
    """Compute cold-chain transit proximity and effluent headroom score."""
    headroom = compute_load_headroom(req, batch)
    if headroom < 0.0:
        return 0.0
    total_hours = max(1.0, req.transit_eta_hours + batch.transit_hours_to_hub)
    proximity = (100.0 / (1.0 + 0.05 * total_hours)) * (0.5 + 0.5 * headroom)
    return proximity * max(1e-12, scale_factor)


def fuse_three_paths_rrf(
    req: NormalizedDigesterRequest,
    batches: Sequence[StrainBatchRecord],
    cfg: TriPathConfig,
    top_k: int = 20,
    path_scale_factors: dict[str, float] | None = None,
) -> TriPathRecallResult:
    """Execute three heterogeneous recall paths and combine solely via Reciprocal Rank Fusion."""
    if not batches:
        return TriPathRecallResult(
            request_id=req.request_id,
            status="EMPTY_RECALL_POOL",
            candidates=(),
            path_hit_counts={"substrate_bm25": 0, "methanogen_cosine": 0, "transit_viability": 0},
            empty_reason="Inventory batch pool is empty",
        )
    scales = path_scale_factors or {}
    s_scale = float(scales.get("substrate_bm25", 1.0))
    m_scale = float(scales.get("methanogen_cosine", 1.0))
    t_scale = float(scales.get("transit_viability", 1.0))

    raw_scores: dict[str, tuple[StrainBatchRecord, float, float, float, float]] = {}
    substrate_hits: list[tuple[str, float]] = []
    methanogen_hits: list[tuple[str, float]] = []
    transit_hits: list[tuple[str, float]] = []

    for batch in batches:
        headroom = compute_load_headroom(req, batch)
        bm25 = compute_substrate_bm25(req, batch, cfg, scale_factor=s_scale)
        cosine = compute_methanogen_cosine(req, batch, scale_factor=m_scale)
        transit = compute_transit_proximity(req, batch, scale_factor=t_scale)
        raw_scores[batch.batch_id] = (batch, bm25, cosine, transit, headroom)

        if headroom >= 0.0 and bm25 > 0.0:
            substrate_hits.append((batch.batch_id, bm25))
        if headroom >= 0.0 and cosine > 0.25 * m_scale:
            methanogen_hits.append((batch.batch_id, cosine))
        if headroom >= 0.0 and transit > 0.0:
            transit_hits.append((batch.batch_id, transit))

    substrate_hits.sort(key=lambda item: (-item[1], item[0]))
    methanogen_hits.sort(key=lambda item: (-item[1], item[0]))
    transit_hits.sort(key=lambda item: (-item[1], item[0]))

    rank_maps: dict[str, dict[str, int]] = {
        "substrate_bm25": {bid: idx + 1 for idx, (bid, _) in enumerate(substrate_hits)},
        "methanogen_cosine": {bid: idx + 1 for idx, (bid, _) in enumerate(methanogen_hits)},
        "transit_viability": {bid: idx + 1 for idx, (bid, _) in enumerate(transit_hits)},
    }

    hit_ids = set(rank_maps["substrate_bm25"]) | set(rank_maps["methanogen_cosine"]) | set(rank_maps["transit_viability"])
    if not hit_ids:
        return TriPathRecallResult(
            request_id=req.request_id,
            status="EMPTY_RECALL_POOL",
            candidates=(),
            path_hit_counts={
                "substrate_bm25": len(substrate_hits),
                "methanogen_cosine": len(methanogen_hits),
                "transit_viability": len(transit_hits),
            },
            empty_reason="No anaerobic batch satisfies regime, substrate, and effluent load headroom",
        )

    k_rrf = max(1, int(cfg.rrf_k))
    weights = {
        "substrate_bm25": cfg.weight_substrate,
        "methanogen_cosine": cfg.weight_methanogen,
        "transit_viability": cfg.weight_transit,
    }

    fused: list[CultureRecallCandidate] = []
    for bid in sorted(hit_ids):
        batch, bm25, cosine, transit, headroom = raw_scores[bid]
        ranks_for_batch: dict[str, int] = {}
        rrf_total = 0.0
        for pname, rmap in rank_maps.items():
            if bid in rmap:
                rk = rmap[bid]
                ranks_for_batch[pname] = rk
                rrf_total += weights[pname] / float(k_rrf + rk)
        fused.append(
            CultureRecallCandidate(
                batch=batch,
                substrate_bm25_raw=bm25,
                methanogen_cosine_raw=cosine,
                transit_proximity_raw=transit,
                path_ranks=ranks_for_batch,
                rrf_score=rrf_total,
                load_headroom_ratio=headroom,
            )
        )

    fused.sort(key=lambda c: (-round(c.rrf_score, 12), c.batch.batch_id))
    limited = tuple(fused[: max(1, top_k)])
    return TriPathRecallResult(
        request_id=req.request_id,
        status="RECALL_HIT",
        candidates=limited,
        path_hit_counts={
            "substrate_bm25": len(substrate_hits),
            "methanogen_cosine": len(methanogen_hits),
            "transit_viability": len(transit_hits),
        },
        empty_reason="",
    )


def evaluate_recall_against_ground_truth(
    predictions_by_query: dict[str, list[str]],
    positives_by_query: dict[str, set[str]],
    k: int = 5,
) -> RecallEvaluationSummary:
    """Evaluate NDCG@K, Recall@K, and MRR with safe handling for empty positive sets."""
    if not predictions_by_query:
        return RecallEvaluationSummary(
            status="EMPTY_QUERY_SET",
            evaluated_queries=0,
            empty_ground_truth_queries=0,
            mean_ndcg_at_k=0.0,
            mean_recall_at_k=0.0,
            mean_mrr=0.0,
        )
    ndcg_vals: list[float] = []
    recall_vals: list[float] = []
    mrr_vals: list[float] = []
    empty_gt = 0

    for qid, ranked in sorted(predictions_by_query.items()):
        positives = positives_by_query.get(qid, set())
        if not positives:
            empty_gt += 1
            continue
        top_preds = ranked[: max(1, k)]
        hits = [1.0 if bid in positives else 0.0 for bid in top_preds]
        dcg = sum(rel / math.log2(idx + 2.0) for idx, rel in enumerate(hits))
        ideal_count = min(len(positives), max(1, k))
        idcg = sum(1.0 / math.log2(idx + 2.0) for idx in range(ideal_count))
        ndcg_vals.append(dcg / idcg if idcg > 0.0 else 0.0)
        recall_vals.append(sum(hits) / float(len(positives)))
        rr = 0.0
        for idx, rel in enumerate(hits):
            if rel > 0.0:
                rr = 1.0 / float(idx + 1)
                break
        mrr_vals.append(rr)

    valid_n = len(ndcg_vals)
    if valid_n == 0:
        return RecallEvaluationSummary(
            status="NO_POSITIVE_GROUND_TRUTH",
            evaluated_queries=0,
            empty_ground_truth_queries=empty_gt,
            mean_ndcg_at_k=0.0,
            mean_recall_at_k=0.0,
            mean_mrr=0.0,
        )
    return RecallEvaluationSummary(
        status="OK",
        evaluated_queries=valid_n,
        empty_ground_truth_queries=empty_gt,
        mean_ndcg_at_k=sum(ndcg_vals) / valid_n,
        mean_recall_at_k=sum(recall_vals) / valid_n,
        mean_mrr=sum(mrr_vals) / valid_n,
    )
