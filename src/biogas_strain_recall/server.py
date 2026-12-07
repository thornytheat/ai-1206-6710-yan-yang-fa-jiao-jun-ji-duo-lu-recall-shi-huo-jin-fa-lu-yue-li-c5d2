"""Standard-library ThreadingHTTPServer API for biogas_strain_recall."""

from __future__ import annotations

import json
import os
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from biogas_strain_recall.bio_rule_vault import RuleValidationError
from biogas_strain_recall.cli import BiogasRecallPipeline
from biogas_strain_recall.core import BiogasStoreError
from biogas_strain_recall.digester_req_in import DigesterParseError

ROUTE_CATALOG: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "description": "Service health, WAL mode, and active config_hash"},
    {"method": "GET", "path": "/routes", "description": "HTTP API route and CLI subcommand manifest"},
    {"method": "POST", "path": "/api/strain/recall", "description": "Multi-path recall, thermal gate, IPS ranking, and drum allocation"},
    {"method": "POST", "path": "/api/strain/trial", "description": "Trial allocation: persist allocation plan without deducting warehouse stock"},
    {"method": "POST", "path": "/api/strain/confirm", "description": "Confirm a trial into an idempotent write-off order and deduct stock atomically"},
    {"method": "GET", "path": "/api/strain/writeoff", "description": "Fetch a confirmed write-off order by request_id"},
    {"method": "GET", "path": "/api/strain/stock", "description": "Warehouse drum balances and reconciliation totals"},
    {"method": "POST", "path": "/api/strain/rules/publish", "description": "Optimistic-locked viability/IPS rule publish"},
    {"method": "POST", "path": "/api/strain/rules/rollback", "description": "Optimistic-locked rule rollback to target version"},
    {"method": "GET", "path": "/api/strain/shiplog", "description": "Archived live-culture pools and thermal quarantine ledger"},
]


def _json_bytes(payload: Any) -> bytes:
    return (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


class BiogasHttpServer(ThreadingHTTPServer):
    """ThreadingHTTPServer holding a shared BiogasRecallPipeline instance."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], pipeline: BiogasRecallPipeline) -> None:
        self.pipeline = pipeline
        super().__init__(server_address, BiogasRequestHandler)


class BiogasRequestHandler(BaseHTTPRequestHandler):
    """JSON HTTP handler exposing health, routes, recall, rule vault, and shiplog."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, status: int, payload: Any) -> None:
        body = _json_bytes(payload)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise DigesterParseError("BSR_INVALID_CONTENT_LENGTH", "Invalid Content-Length header") from exc
        if length <= 0:
            raise DigesterParseError("BSR_EMPTY_BODY", "Request body must be a non-empty JSON object")
        if length > 2_097_152:
            raise DigesterParseError("BSR_PAYLOAD_TOO_LARGE", "Payload exceeds 2 MiB limit")
        raw_bytes = self.rfile.read(length)
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise DigesterParseError("BSR_MALFORMED_JSON", f"Malformed JSON payload: {exc}") from exc
        if not isinstance(parsed, dict):
            raise DigesterParseError("BSR_INVALID_PAYLOAD", "Top-level JSON value must be an object")
        return parsed

    def _handle_domain_error(self, exc: Exception) -> None:
        if isinstance(exc, (BiogasStoreError, DigesterParseError, RuleValidationError)):
            self._send_json(getattr(exc, "http_status", HTTPStatus.BAD_REQUEST), exc.to_dict())
            return
        if isinstance(exc, (KeyError, TypeError, ValueError)):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error_code": "BSR_BAD_REQUEST", "message": str(exc)},
            )
            return
        self._send_json(
            HTTPStatus.INTERNAL_SERVER_ERROR,
            {"error_code": "BSR_INTERNAL_ERROR", "message": str(exc)},
        )

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        pipeline: BiogasRecallPipeline = self.server.pipeline  # type: ignore[attr-defined]
        try:
            if parsed.path == "/healthz":
                policy = pipeline.rule_vault.current_policy()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "status": "ok",
                        "service": "biogas-strain-recall",
                        "rule_version": policy.rule_version,
                        "config_hash": policy.config_hash,
                        "wal_mode": pipeline.store.journal_mode(),
                        "invalidation": pipeline.rule_vault.invalidation_status(),
                    },
                )
                return

            if parsed.path == "/routes":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "service": "biogas-strain-recall",
                        "routes": ROUTE_CATALOG,
                        "cli_subcommands": ["demo", "degraded", "recall", "trial", "confirm", "stock", "publish", "rollback", "shiplog"],
                    },
                )
                return

            if parsed.path == "/api/strain/shiplog":
                qs = parse_qs(parsed.query)
                req_id = qs.get("request_id", [None])[0]
                only_active = qs.get("only_active_hash", ["false"])[0].lower() in {"1", "true", "yes"}
                limit_raw = qs.get("limit", ["50"])[0]
                limit = int(limit_raw)
                policy = pipeline.rule_vault.current_policy()
                summary = pipeline.ship_log.get_ledger_summary(
                    active_policy=policy,
                    request_id=req_id,
                    only_active_hash=only_active,
                    limit=limit,
                )
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ledger": summary.to_dict(),
                        "revisions": pipeline.rule_vault.list_revisions(),
                        "invalidation": pipeline.rule_vault.invalidation_status(),
                    },
                )
                return

            if parsed.path == "/api/strain/stock":
                self._send_json(
                    HTTPStatus.OK,
                    {"stock": pipeline.fulfillment.stock_summary().to_dict()},
                )
                return

            if parsed.path == "/api/strain/writeoff":
                qs = parse_qs(parsed.query)
                req_id = qs.get("request_id", [None])[0]
                if not req_id:
                    raise DigesterParseError(
                        "BSR_BAD_REQUEST", "Query parameter 'request_id' is required"
                    )
                order = pipeline.fulfillment.get_writeoff(req_id)
                if order is None:
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {
                            "error_code": "BSR_WRITEOFF_NOT_FOUND",
                            "message": f"No write-off order for request '{req_id}'",
                            "detail": {"request_id": req_id},
                        },
                    )
                    return
                self._send_json(HTTPStatus.OK, {"writeoff_order": order.to_dict()})
                return

            self._send_json(
                HTTPStatus.NOT_FOUND,
                {"error_code": "BSR_NOT_FOUND", "message": f"Unknown route '{parsed.path}'"},
            )
        except Exception as exc:  # noqa: BLE001
            self._handle_domain_error(exc)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        pipeline: BiogasRecallPipeline = self.server.pipeline  # type: ignore[attr-defined]
        try:
            body = self._read_json_body()
            if parsed.path == "/api/strain/recall":
                req_payload = body.get("request", body)
                custom_batches = body.get("batches")
                top_k = int(body.get("top_k", 20))
                archive = bool(body.get("archive", True))
                result = pipeline.execute_recall(
                    request_payload=req_payload,
                    custom_batches=custom_batches,
                    top_k=top_k,
                    archive=archive,
                )
                self._send_json(HTTPStatus.OK, result)
                return

            if parsed.path == "/api/strain/trial":
                req_payload = body.get("request", body)
                custom_batches = body.get("batches")
                top_k = int(body.get("top_k", 20))
                result = pipeline.execute_trial(
                    request_payload=req_payload,
                    custom_batches=custom_batches,
                    top_k=top_k,
                )
                self._send_json(HTTPStatus.OK, result)
                return

            if parsed.path == "/api/strain/confirm":
                request_id = str(body["request_id"])
                idempotency_key = body.get("idempotency_key")
                result = pipeline.confirm_trial_shipment(
                    request_id=request_id,
                    idempotency_key=str(idempotency_key) if idempotency_key is not None else None,
                )
                self._send_json(HTTPStatus.OK, result)
                return

            if parsed.path == "/api/strain/rules/publish":
                expected_ver = int(body["expected_version"])
                policy_params = body["policy_params"]
                eff_from = str(body["effective_from_utc"])
                eff_until = str(body["effective_until_utc"])
                reason = str(body.get("reason", "api_publish"))
                supersede = bool(body.get("supersede_active", True))
                allow_overlap = bool(body.get("allow_overlap_audit", False))
                dag = body.get("rule_dependency_dag")
                receipt = pipeline.rule_vault.publish(
                    expected_version=expected_ver,
                    policy_params=policy_params,
                    effective_from_utc=eff_from,
                    effective_until_utc=eff_until,
                    reason=reason,
                    supersede_active=supersede,
                    allow_overlap_audit=allow_overlap,
                    rule_dependency_dag=dag,
                )
                self._send_json(HTTPStatus.OK, receipt.to_dict())
                return

            if parsed.path == "/api/strain/rules/rollback":
                expected_ver = int(body["expected_version"])
                target_ver = int(body["target_version"])
                reason = str(body.get("reason", "api_rollback"))
                receipt = pipeline.rule_vault.rollback(
                    expected_version=expected_ver,
                    target_version=target_ver,
                    reason=reason,
                )
                self._send_json(HTTPStatus.OK, receipt.to_dict())
                return

            self._send_json(
                HTTPStatus.NOT_FOUND,
                {"error_code": "BSR_NOT_FOUND", "message": f"Unknown route '{parsed.path}'"},
            )
        except Exception as exc:  # noqa: BLE001
            self._handle_domain_error(exc)


def create_server(
    host: str | None = None,
    port: int | None = None,
    db_path: str | None = None,
) -> BiogasHttpServer:
    bind_host = host if host is not None else os.environ.get("BSR_HOST", "0.0.0.0")
    bind_port = port if port is not None else int(os.environ.get("BSR_PORT", "8000"))
    pipeline = BiogasRecallPipeline(db_path=db_path)
    return BiogasHttpServer((bind_host, bind_port), pipeline=pipeline)


def main() -> int:
    server = create_server()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
