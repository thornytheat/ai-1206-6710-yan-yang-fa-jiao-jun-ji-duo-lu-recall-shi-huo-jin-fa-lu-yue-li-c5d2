"""Command-line interface and runtime pipeline orchestrator for biogas_strain_recall."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Sequence

from biogas_strain_recall.bio_rule_vault import BioRuleVaultService, RuleValidationError
from biogas_strain_recall.core import BioWalStore, BiogasStoreError
from biogas_strain_recall.culture_tri_hit import CultureTriHitService, StrainBatchRecord
from biogas_strain_recall.digester_req_in import DigesterParseError, DigesterRequestService
from biogas_strain_recall.drum_quota_alloc import DrumQuotaAllocService
from biogas_strain_recall.fulfillment_confirm import FulfillmentConfirmService
from biogas_strain_recall.strain_ips_rank import StrainIpsRankService
from biogas_strain_recall.strain_ship_log import StrainShipLogService
from biogas_strain_recall.thermal_kill_gate import ThermalKillGateService


def resolve_project_root() -> Path:
    """Locate repository root containing configs/ and sample_data/."""
    env_cfg = os.environ.get("BSR_CONFIG_DIR")
    if env_cfg and Path(env_cfg).is_dir():
        return Path(env_cfg).resolve().parent
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "configs").is_dir() and (parent / "sample_data").is_dir():
            return parent
    return Path.cwd()


class BiogasRecallPipeline:
    """End-to-end orchestrator wiring the seven independent domain subpackages."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        config_dir: Path | str | None = None,
        sample_dir: Path | str | None = None,
        export_dir: Path | str | None = None,
    ) -> None:
        root = resolve_project_root()
        self.config_dir = Path(config_dir or os.environ.get("BSR_CONFIG_DIR") or (root / "configs"))
        self.sample_dir = Path(sample_dir or os.environ.get("BSR_SAMPLE_DIR") or (root / "sample_data"))
        self.export_dir = Path(export_dir or os.environ.get("BSR_EXPORT_DIR") or (root / "data" / "exports"))
        resolved_db = Path(db_path or os.environ.get("BSR_DB_PATH") or (root / "data" / "biogas_strain_recall.sqlite3"))

        self.store = BioWalStore(db_path=resolved_db)
        self.req_service = DigesterRequestService()
        self.rule_vault = BioRuleVaultService(
            store=self.store,
            default_config_path=self.config_dir / "viability_policies.json",
        )
        self.tri_hit = CultureTriHitService(
            weights_config_path=self.config_dir / "strain_catalog_weights.json",
        )
        self.thermal_gate = ThermalKillGateService(store=self.store)
        self.ips_rank = StrainIpsRankService(
            store=self.store,
            weights_config_path=self.config_dir / "strain_catalog_weights.json",
        )
        self.drum_alloc = DrumQuotaAllocService()
        self.ship_log = StrainShipLogService(store=self.store)
        self.fulfillment = FulfillmentConfirmService(
            store=self.store,
            req_service=self.req_service,
            rule_vault=self.rule_vault,
            tri_hit=self.tri_hit,
            thermal_gate=self.thermal_gate,
            ips_rank=self.ips_rank,
            drum_alloc=self.drum_alloc,
        )

    def default_batches(self) -> tuple[StrainBatchRecord, ...]:
        inv_path = self.sample_dir / "culture_inventory_batches.json"
        return self.tri_hit.load_batches(inv_path)

    def _run_pipeline(
        self,
        request_payload: dict[str, Any],
        custom_batches: Sequence[dict[str, Any]] | None,
        top_k: int,
    ) -> dict[str, Any]:
        req = self.req_service.ingest_single(request_payload)
        policy = self.rule_vault.current_policy()
        batches = (
            tuple(StrainBatchRecord.from_dict(item) for item in custom_batches)
            if custom_batches is not None
            else self.default_batches()
        )
        recall_res = self.tri_hit.recall(
            request=req,
            batches=batches,
            top_k=top_k,
            rrf_k_override=policy.params.rrf_k,
        )
        gate_res = self.thermal_gate.evaluate(
            request=req,
            candidates=recall_res.candidates,
            policy=policy,
        )
        rank_res = self.ips_rank.rank_single(
            request_id=req.request_id,
            eligible_candidates=gate_res.eligible,
            policy=policy,
        )
        alloc_plan = self.drum_alloc.allocate_from_rank_result(
            rank_result=rank_res,
            target_drums=req.target_drums,
        )
        return {
            "req": req,
            "policy": policy,
            "batches": batches,
            "recall_res": recall_res,
            "gate_res": gate_res,
            "rank_res": rank_res,
            "alloc_plan": alloc_plan,
        }

    def execute_recall(
        self,
        request_payload: dict[str, Any],
        custom_batches: Sequence[dict[str, Any]] | None = None,
        top_k: int = 20,
        archive: bool = True,
    ) -> dict[str, Any]:
        staged = self._run_pipeline(request_payload, custom_batches, top_k)
        req = staged["req"]
        policy = staged["policy"]
        archived_dict: dict[str, Any] | None = None
        if archive:
            archived = self.ship_log.archive_fulfillment(
                request=req,
                policy=policy,
                gate_outcome=staged["gate_res"],
                alloc_plan=staged["alloc_plan"],
            )
            archived_dict = archived.to_dict()

        return {
            "request": req.to_dict(),
            "policy": {
                "rule_version": policy.rule_version,
                "config_hash": policy.config_hash,
            },
            "recall": staged["recall_res"].to_dict(),
            "thermal_gate": staged["gate_res"].to_dict(),
            "ips_ranking": staged["rank_res"].to_dict(),
            "drum_allocation": staged["alloc_plan"].to_dict(),
            "archive_record": archived_dict,
        }

    def execute_trial(
        self,
        request_payload: dict[str, Any],
        custom_batches: Sequence[dict[str, Any]] | None = None,
        top_k: int = 20,
    ) -> dict[str, Any]:
        """Run recall as a trial: compute the allocation plan and persist it without stock deduction."""
        staged = self._run_pipeline(request_payload, custom_batches, top_k)
        req = staged["req"]
        policy = staged["policy"]
        # Stock catalog is registered for reconciliation; trial itself never decrements drums.
        self.fulfillment.initialize_stock_from_catalog(staged["batches"])
        trial = self.fulfillment.persist_trial(
            request_payload=request_payload,
            custom_batches=list(custom_batches) if custom_batches is not None else None,
            alloc_plan=staged["alloc_plan"],
            gate_outcome=staged["gate_res"],
            policy=policy,
        )
        return {
            "request": req.to_dict(),
            "policy": {
                "rule_version": policy.rule_version,
                "config_hash": policy.config_hash,
            },
            "recall": staged["recall_res"].to_dict(),
            "thermal_gate": staged["gate_res"].to_dict(),
            "ips_ranking": staged["rank_res"].to_dict(),
            "drum_allocation": staged["alloc_plan"].to_dict(),
            "archive_record": None,
            "trial_plan": trial.to_dict(),
            "stock_after_trial": self.fulfillment.stock_summary().to_dict(),
        }

    def confirm_trial_shipment(
        self,
        request_id: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Confirm a persisted trial into a reconciled write-off order with atomic stock deduction."""
        order = self.fulfillment.confirm_shipment(
            request_id,
            default_batches_provider=self.default_batches,
            idempotency_key=idempotency_key,
        )
        return {
            "writeoff_order": order.to_dict(),
            "stock_after_confirm": self.fulfillment.stock_summary().to_dict(),
        }

    def run_nominal_demo(self) -> dict[str, Any]:
        req_path = self.sample_dir / "digester_requests_nominal.json"
        requests = json.loads(req_path.read_text(encoding="utf-8"))
        outcomes = [self.execute_recall(item) for item in requests]
        return {
            "mode": "nominal_demo",
            "processed_count": len(outcomes),
            "outcomes": outcomes,
            "shiplog_summary": self.ship_log.get_ledger_summary(
                active_policy=self.rule_vault.current_policy(),
                only_active_hash=True,
                limit=10,
            ).to_dict(),
        }

    def run_degraded_demo(self) -> dict[str, Any]:
        req_path = self.sample_dir / "digester_requests_degraded.json"
        raw_items = json.loads(req_path.read_text(encoding="utf-8"))
        validation = self.req_service.ingest_batch(raw_items)
        accepted_outcomes = [self.execute_recall(item.to_dict()) for item in validation.accepted]
        return {
            "mode": "degraded_demo",
            "total_received": validation.total_received,
            "accepted_count": len(validation.accepted),
            "rejected_count": len(validation.rejected),
            "rejected_requests": list(validation.rejected),
            "accepted_outcomes": accepted_outcomes,
        }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="biogas_strain_recall",
        description="Anaerobic fermentation biogas strain multi-path recall & thermal quarantine CLI",
    )
    parser.add_argument("--db-path", default=None, help="Override SQLite WAL database path")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run nominal digester recall and drum allocation demo")
    sub.add_parser("degraded", help="Run degraded/dirty boundary & zero-hit digester scenarios")

    p_recall = sub.add_parser("recall", help="Execute recall pipeline for a digester request JSON file")
    p_recall.add_argument("--request-file", required=True, help="Path to digester request JSON object")
    p_recall.add_argument("--top-k", type=int, default=20, help="Max RRF candidates")

    p_trial = sub.add_parser("trial", help="Persist a trial allocation plan without deducting warehouse stock")
    p_trial.add_argument("--request-file", required=True, help="Path to digester request JSON object")
    p_trial.add_argument("--top-k", type=int, default=20, help="Max RRF candidates")

    p_confirm = sub.add_parser("confirm", help="Confirm a trial into a reconciled write-off order (idempotent)")
    p_confirm.add_argument("--request-id", required=True, help="request_id of the persisted trial plan")
    p_confirm.add_argument("--idempotency-key", default=None, help="Optional idempotency key (defaults to request_id)")

    sub.add_parser("stock", help="Show warehouse drum balances and reconciliation totals")

    p_pub = sub.add_parser("publish", help="Publish a new viability/IPS policy version")
    p_pub.add_argument("--expected-version", type=int, required=True)
    p_pub.add_argument("--policy-file", required=True, help="JSON file with policy fields")
    p_pub.add_argument("--effective-from", required=True, help="ISO-8601 UTC start")
    p_pub.add_argument("--effective-until", required=True, help="ISO-8601 UTC end")
    p_pub.add_argument("--reason", default="cli_publish")

    p_rb = sub.add_parser("rollback", help="Rollback active policy to a prior rule version")
    p_rb.add_argument("--expected-version", type=int, required=True)
    p_rb.add_argument("--target-version", type=int, required=True)
    p_rb.add_argument("--reason", default="cli_rollback")

    p_log = sub.add_parser("shiplog", help="Query archived live pools & thermal quarantine ledger")
    p_log.add_argument("--request-id", default=None)
    p_log.add_argument("--active-hash-only", action="store_true")
    p_log.add_argument("--limit", type=int, default=25)
    p_log.add_argument("--export-path", default=None)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    pipeline = BiogasRecallPipeline(db_path=args.db_path)

    try:
        if args.command == "demo":
            result = pipeline.run_nominal_demo()
        elif args.command == "degraded":
            result = pipeline.run_degraded_demo()
        elif args.command == "recall":
            payload = json.loads(Path(args.request_file).read_text(encoding="utf-8"))
            result = pipeline.execute_recall(payload, top_k=args.top_k)
        elif args.command == "trial":
            payload = json.loads(Path(args.request_file).read_text(encoding="utf-8"))
            result = pipeline.execute_trial(payload, top_k=args.top_k)
        elif args.command == "confirm":
            result = pipeline.confirm_trial_shipment(
                request_id=args.request_id,
                idempotency_key=args.idempotency_key,
            )
        elif args.command == "stock":
            result = pipeline.fulfillment.stock_summary().to_dict()
        elif args.command == "publish":
            policy_dict = json.loads(Path(args.policy_file).read_text(encoding="utf-8"))
            receipt = pipeline.rule_vault.publish(
                expected_version=args.expected_version,
                policy_params=policy_dict,
                effective_from_utc=args.effective_from,
                effective_until_utc=args.effective_until,
                reason=args.reason,
            )
            result = receipt.to_dict()
        elif args.command == "rollback":
            receipt = pipeline.rule_vault.rollback(
                expected_version=args.expected_version,
                target_version=args.target_version,
                reason=args.reason,
            )
            result = receipt.to_dict()
        elif args.command == "shiplog":
            policy = pipeline.rule_vault.current_policy()
            if args.export_path:
                result = pipeline.ship_log.export_ledger(
                    active_policy=policy,
                    primary_path=args.export_path,
                    only_active_hash=args.active_hash_only,
                )
            else:
                result = pipeline.ship_log.get_ledger_summary(
                    active_policy=policy,
                    request_id=args.request_id,
                    only_active_hash=args.active_hash_only,
                    limit=args.limit,
                ).to_dict()
        else:
            parser.print_help()
            return 2
    except (BiogasStoreError, DigesterParseError, RuleValidationError, OSError, json.JSONDecodeError) as exc:
        err = exc.to_dict() if hasattr(exc, "to_dict") else {"error_code": "BSR_CLI_ERROR", "message": str(exc)}
        print(json.dumps(err, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
