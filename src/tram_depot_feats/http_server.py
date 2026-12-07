"""Stdlib ThreadingHTTPServer JSON API for tram depot feature assembly and diagnostics."""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from typing import Any
from urllib.parse import parse_qs, urlparse

from tram_depot_feats.depot_stream_guard import TramIdentifierError
from tram_depot_feats.feature_hub import TramFeatureHub
from tram_depot_feats.tram_contract_vault import (
    ContractNotFoundError,
    CyclicContractDagError,
    StaleContractVersionError,
)
from tram_depot_feats.turnout_schema_bridge import (
    SchemaCacheMismatchError,
    UnsupportedSchemaVersionError,
)


def create_http_server(
    hub: TramFeatureHub,
    host: str = "0.0.0.0",
    port: int = 8000,
) -> ThreadingHTTPServer:
    """Create a configured ThreadingHTTPServer bound to a TramFeatureHub instance."""
    hub_lock = threading.Lock()

    class TramDepotRequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(int(status))
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict[str, Any]:
            length_hdr = self.headers.get("Content-Length")
            if not length_hdr:
                return {}
            length = int(length_hdr)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            parsed = json.loads(raw.decode("utf-8"))
            if not isinstance(parsed, dict):
                raise ValueError("JSON request body must be an object")
            return parsed

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            route = parsed.path
            query = parse_qs(parsed.query)
            try:
                with hub_lock:
                    if route == "/healthz":
                        active = hub.contract_vault.get_active_contract()
                        self._send_json(
                            HTTPStatus.OK,
                            {
                                "status": "ok",
                                "active_version": active.version,
                                "config_hash": active.config_hash,
                                "audit_entries": len(hub.audit_ledger.list_entries()),
                            },
                        )
                        return
                    if route == "/routes":
                        self._send_json(
                            HTTPStatus.OK,
                            {
                                "routes": [
                                    {"method": "GET", "path": "/healthz"},
                                    {"method": "GET", "path": "/routes"},
                                    {"method": "GET", "path": "/api/contract/active"},
                                    {"method": "GET", "path": "/api/audit/ledger"},
                                    {"method": "POST", "path": "/api/features/frame"},
                                    {"method": "POST", "path": "/api/features/batch"},
                                    {"method": "POST", "path": "/api/stats/welford/fit"},
                                    {"method": "POST", "path": "/api/contract/upgrade"},
                                    {"method": "POST", "path": "/api/contract/rollback"},
                                    {"method": "POST", "path": "/api/drift/evaluate"},
                                ]
                            },
                        )
                        return
                    if route == "/api/contract/active":
                        active = hub.contract_vault.get_active_contract()
                        self._send_json(
                            HTTPStatus.OK,
                            {
                                "active_contract": active.to_dict(),
                                "versions": [v.to_dict() for v in hub.contract_vault.list_versions()],
                            },
                        )
                        return
                    if route == "/api/audit/ledger":
                        limit_raw = query.get("limit", [None])[0]
                        limit = int(limit_raw) if limit_raw is not None else None
                        entries = hub.audit_ledger.list_entries(limit=limit)
                        verification = hub.audit_ledger.verify_hash_chain()
                        self._send_json(
                            HTTPStatus.OK,
                            {
                                "summary": hub.audit_ledger.get_summary(),
                                "verification": verification.to_dict(),
                                "entries": [e.to_dict() for e in entries],
                            },
                        )
                        return
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"unknown route: {route}"})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            route = parsed.path
            try:
                body = self._read_json_body()
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"invalid json: {exc}"})
                return

            try:
                with hub_lock:
                    if route == "/api/features/frame":
                        result = hub.assemble_frame(body)
                        self._send_json(HTTPStatus.OK, result)
                        return
                    if route == "/api/features/batch":
                        items = body.get("requests")
                        if not isinstance(items, list):
                            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "requests must be a list"})
                            return
                        result = hub.assemble_batch(items)
                        self._send_json(HTTPStatus.OK, result)
                        return
                    if route == "/api/stats/welford/fit":
                        records = body.get("records")
                        cutoff = body.get("fit_cutoff_ts")
                        if not isinstance(records, list) or not cutoff:
                            self._send_json(
                                HTTPStatus.BAD_REQUEST,
                                {"error": "records (list) and fit_cutoff_ts are required"},
                            )
                            return
                        model = hub.fit_welford_from_records(records, cutoff)
                        self._send_json(HTTPStatus.OK, model.to_dict())
                        return
                    if route == "/api/contract/upgrade":
                        if "expected_version" not in body:
                            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "expected_version required"})
                            return
                        res = hub.upgrade_contract(
                            expected_version=int(body["expected_version"]),
                            schema_family=str(body.get("schema_family", "v3")),
                            payload=body.get("payload") or {},
                            dag_edges=body.get("dag_edges") or {"depot_stream_guard": []},
                            actor=str(body.get("actor", "api")),
                            note=str(body.get("note", "api upgrade")),
                        )
                        self._send_json(HTTPStatus.OK, res)
                        return
                    if route == "/api/contract/rollback":
                        if "target_version" not in body or "expected_version" not in body:
                            self._send_json(
                                HTTPStatus.BAD_REQUEST,
                                {"error": "target_version and expected_version required"},
                            )
                            return
                        res = hub.rollback_contract(
                            target_version=int(body["target_version"]),
                            expected_version=int(body["expected_version"]),
                            actor=str(body.get("actor", "api")),
                            note=str(body.get("note", "api rollback")),
                        )
                        self._send_json(HTTPStatus.OK, res)
                        return
                    if route == "/api/drift/evaluate":
                        res = hub.evaluate_drift(
                            expected_frames=body.get("expected_frames") or [],
                            actual_frames=body.get("actual_frames") or [],
                            feature_names=tuple(body.get("feature_names") or ("headway_sec", "dwell_sec", "turnaround_sec")),
                            y_true=body.get("y_true") or (),
                            y_score=body.get("y_score") or (),
                        )
                        self._send_json(HTTPStatus.OK, res)
                        return
                    if route == "/api/audit/export":
                        out_path = str(body.get("output_path") or "/tmp/tram_depot_audit_snapshot.json")
                        res = hub.export_audit(out_path)
                        self._send_json(HTTPStatus.OK, res)
                        return
            except StaleContractVersionError as exc:
                self._send_json(HTTPStatus.CONFLICT, {"error": str(exc), "code": "STALE_VERSION"})
                return
            except (CyclicContractDagError, TramIdentifierError, UnsupportedSchemaVersionError, SchemaCacheMismatchError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return
            except ContractNotFoundError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": str(exc)})
                return
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"unknown route: {route}"})

    return ThreadingHTTPServer((host, int(port)), TramDepotRequestHandler)


def run_http_server(hub: TramFeatureHub, host: str = "0.0.0.0", port: int = 8000) -> None:
    """Start blocking ThreadingHTTPServer until KeyboardInterrupt."""
    server = create_http_server(hub=hub, host=host, port=port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
