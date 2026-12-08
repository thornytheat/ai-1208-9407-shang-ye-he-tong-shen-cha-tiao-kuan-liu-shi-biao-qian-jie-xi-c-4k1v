from __future__ import annotations

import base64
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from typing import Any
from urllib.parse import urlparse

from .clause_intake.contracts import BufferOverflowError, SessionClosedError
from .docket_store.contracts import (
    DocketNotFoundError,
    IdempotencyConflictError,
    RevisionConflictError,
    RulebookNotFoundError,
    RulebookPolicy,
)
from .runtime import ContractReviewPipeline

ROUTE_DIRECTORY = [
    {"method": "GET", "path": "/healthz", "description": "Service liveness and storage status"},
    {"method": "GET", "path": "/routes", "description": "Registered HTTP API routes"},
    {"method": "POST", "path": "/api/v1/dockets", "description": "Create contract review docket"},
    {
        "method": "POST",
        "path": "/api/v1/dockets/<id>/feed",
        "description": "Feed incremental UTF-8 or base64 contract stream chunk (optional idempotency_key for shard retries)",
    },
    {
        "method": "GET",
        "path": "/api/v1/dockets/<id>/clauses",
        "description": "List clean clauses and isolated quarantine spans",
    },
    {
        "method": "POST",
        "path": "/api/v1/dockets/<id>/recall",
        "description": "Recall contract docket and isolate active clauses",
    },
    {
        "method": "POST",
        "path": "/api/v1/rulebooks",
        "description": "Register and activate legal review rulebook version",
    },
]


class ContractReviewHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        pipeline: ContractReviewPipeline,
        *,
        max_request_bytes: int = 1048576,
    ) -> None:
        self.pipeline = pipeline
        self.max_request_bytes = max_request_bytes
        super().__init__(server_address, ContractReviewRequestHandler)


class ContractReviewRequestHandler(BaseHTTPRequestHandler):
    server: ContractReviewHTTPServer

    def log_message(self, format: str, *args: object) -> None:
        # Suppress noisy default stderr logging during automated execution.
        return

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        if path == "/healthz":
            self._send_json(HTTPStatus.OK, self.server.pipeline.health())
            return

        if path == "/routes":
            self._send_json(HTTPStatus.OK, {"routes": ROUTE_DIRECTORY})
            return

        parts = [seg for seg in path.split("/") if seg]
        if len(parts) == 5 and parts[:3] == ["api", "v1", "dockets"] and parts[4] == "clauses":
            docket_id = parts[3]
            try:
                payload = self.server.pipeline.get_docket_clauses(docket_id)
                self._send_json(HTTPStatus.OK, payload)
            except DocketNotFoundError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"unknown route: {path}"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        parts = [seg for seg in path.split("/") if seg]

        try:
            body = self._read_json_body()
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        if path == "/api/v1/dockets":
            self._handle_create_docket(body)
            return

        if path == "/api/v1/rulebooks":
            self._handle_register_rulebook(body)
            return

        if len(parts) == 5 and parts[:3] == ["api", "v1", "dockets"] and parts[4] == "feed":
            self._handle_feed_chunk(parts[3], body)
            return

        if len(parts) == 5 and parts[:3] == ["api", "v1", "dockets"] and parts[4] == "recall":
            self._handle_recall_docket(parts[3], body)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"unknown route: {path}"})

    def _handle_create_docket(self, body: dict[str, Any]) -> None:
        docket_id = str(body.get("docket_id", "")).strip()
        title = str(body.get("contract_title", "")).strip()
        counterparty = str(body.get("counterparty", "")).strip()
        rulebook_version = body.get("rulebook_version")
        if not docket_id or not title or not counterparty:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "docket_id, contract_title, and counterparty are required"},
            )
            return
        try:
            header = self.server.pipeline.create_docket(
                docket_id=docket_id,
                contract_title=title,
                counterparty=counterparty,
                rulebook_version=str(rulebook_version) if rulebook_version else None,
            )
            self._send_json(HTTPStatus.CREATED, {"docket": header.to_dict()})
        except RulebookNotFoundError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})

    def _handle_feed_chunk(self, docket_id: str, body: dict[str, Any]) -> None:
        eof = bool(body.get("eof", False))
        if "chunk_b64" in body:
            try:
                raw = base64.b64decode(str(body["chunk_b64"]), validate=True)
            except Exception:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid base64 in chunk_b64"})
                return
        elif "chunk" in body:
            raw = str(body["chunk"]).encode("utf-8")
        else:
            raw = b""

        try:
            result = self.server.pipeline.feed_chunk(
                docket_id,
                raw,
                eof=eof,
                idempotency_key=(
                    str(body["idempotency_key"]).strip()
                    if body.get("idempotency_key")
                    else None
                ),
            )
            self._send_json(HTTPStatus.OK, result)
        except DocketNotFoundError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
        except BufferOverflowError as exc:
            self._send_json(HTTPStatus.TOO_MANY_REQUESTS, {"error": str(exc)})
        except (RevisionConflictError, IdempotencyConflictError, SessionClosedError, RuntimeError) as exc:
            self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})

    def _handle_register_rulebook(self, body: dict[str, Any]) -> None:
        version = str(body.get("rulebook_version", "")).strip()
        if not version:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "rulebook_version is required"})
            return
        try:
            policy = RulebookPolicy(
                rulebook_version=version,
                max_liability_cap_ratio=float(body.get("max_liability_cap_ratio", 1.0)),
                cap_conflict_tolerance=float(body.get("cap_conflict_tolerance", 0.05)),
                allow_uncapped_indemnity=bool(body.get("allow_uncapped_indemnity", False)),
                allow_consequential_waiver_clash=bool(
                    body.get("allow_consequential_waiver_clash", False)
                ),
                max_nesting_depth=int(body.get("max_nesting_depth", 4)),
                early_emit_types=tuple(
                    body.get(
                        "early_emit_types",
                        ["definition", "notice", "governing_law", "recital", "schedule"],
                    )
                ),
                active=bool(body.get("activate", True)),
            )
            result = self.server.pipeline.register_rulebook(
                policy,
                activate=bool(body.get("activate", True)),
                isolate_stale=bool(body.get("isolate_stale", True)),
            )
            self._send_json(HTTPStatus.CREATED, result)
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

    def _handle_recall_docket(self, docket_id: str, body: dict[str, Any]) -> None:
        reason = str(body.get("reason", "contract_recalled"))
        try:
            result = self.server.pipeline.recall_docket(docket_id, reason=reason)
            self._send_json(HTTPStatus.OK, result)
        except DocketNotFoundError as exc:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})

    def _read_json_body(self) -> dict[str, Any]:
        length_header = self.headers.get("Content-Length", "0")
        try:
            length = int(length_header)
        except ValueError as exc:
            raise ValueError("invalid Content-Length header") from exc
        if length < 0 or length > self.server.max_request_bytes:
            raise ValueError("request payload exceeds maximum allowed size")
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise ValueError("request body must be valid UTF-8 JSON") from exc
        if not isinstance(parsed, dict):
            raise ValueError("JSON body must be an object")
        return parsed

    def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


def create_server(
    pipeline: ContractReviewPipeline,
    *,
    host: str = "0.0.0.0",
    port: int = 8000,
    max_request_bytes: int = 1048576,
) -> ContractReviewHTTPServer:
    return ContractReviewHTTPServer(
        (host, port),
        pipeline,
        max_request_bytes=max_request_bytes,
    )
