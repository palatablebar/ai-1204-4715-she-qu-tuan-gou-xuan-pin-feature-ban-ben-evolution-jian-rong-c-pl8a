"""Pure-stdlib ThreadingHTTPServer API for grocery_feat_mesh."""

from __future__ import annotations

import json
import os
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from grocery_feat_mesh.cli import DEFAULT_CONTRACT_ID, FeatureMeshRuntime
from grocery_feat_mesh.contract_catalog.contracts import (
    ContractUpgradeRequest,
    FeatureFieldSpec,
    OptimisticLockError,
    WindowOverlapError,
)
from grocery_feat_mesh.repurchase_rank.contracts import EvalQueryRecord
from grocery_feat_mesh.timeout_cushion.contracts import CushionConflictError

ROUTE_TABLE = [
    {"method": "GET", "path": "/healthz", "description": "Service and SQLite WAL liveness check"},
    {"method": "GET", "path": "/routes", "description": "List available JSON API endpoints"},
    {"method": "GET", "path": "/api/contracts", "description": "List registered feature contract versions"},
    {"method": "POST", "path": "/api/contracts/migrate", "description": "Upgrade contract version with CAS lock"},
    {"method": "POST", "path": "/api/recommend", "description": "Serve single captain SKU selection request"},
    {"method": "POST", "path": "/api/recommend/batch", "description": "Serve batch invariant captain requests"},
    {"method": "POST", "path": "/api/cushion", "description": "Update timeout cushion switch with CAS lock"},
    {"method": "GET", "path": "/api/vouchers", "description": "Fetch persisted lineage vouchers"},
    {"method": "GET", "path": "/api/audit", "description": "Run cross-module consistency reconciliation"},
    {"method": "POST", "path": "/api/eval", "description": "Evaluate offline ranking metrics safely"},
]


def _parse_json_body(body_bytes: bytes) -> dict[str, Any]:
    if not body_bytes:
        return {}
    data = json.loads(body_bytes.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("JSON request payload must be an object")
    return data


def dispatch_request(
    runtime: FeatureMeshRuntime,
    method: str,
    raw_path: str,
    body_bytes: bytes = b"",
) -> tuple[int, dict[str, Any]]:
    """Pure HTTP routing dispatcher usable both in ThreadingHTTPServer and direct unit tests."""
    parsed = urlparse(raw_path)
    path = parsed.path.rstrip("/") or "/"
    query = parse_qs(parsed.query)
    verb = method.upper()

    try:
        if verb == "GET" and path == "/healthz":
            region = query.get("region", [None])[0]
            cushion_state = (
                runtime.cushion.get_cushion_state(region=region)
                if region
                else runtime.cushion.get_cushion_state()
            )
            return HTTPStatus.OK, {
                "status": "ok",
                "service": "grocery_feat_mesh",
                "journal_mode": runtime.vault.journal_mode(),
                "cushion_mode": cushion_state.mode,
                "region": region or "global",
            }

        if verb == "GET" and path == "/routes":
            return HTTPStatus.OK, {"routes": ROUTE_TABLE}

        if verb == "GET" and path == "/api/contracts":
            cid = query.get("contract_id", [None])[0]
            contracts = runtime.catalog.list_contracts(cid)
            return HTTPStatus.OK, {
                "count": len(contracts),
                "contracts": [c.to_dict() for c in contracts],
            }

        if verb == "POST" and path == "/api/contracts/migrate":
            payload = _parse_json_body(body_bytes)
            if payload.get("use_sample_v2"):
                expected = payload.get("expected_lock_version")
                res = runtime.migrate_to_v2_sample(expected_lock_version=expected)
                return HTTPStatus.OK, res
            fields = tuple(FeatureFieldSpec.from_dict(f) for f in payload["fields"])
            req = ContractUpgradeRequest(
                contract_id=str(payload.get("contract_id", DEFAULT_CONTRACT_ID)),
                from_version=str(payload["from_version"]),
                target_version=str(payload["target_version"]),
                expected_lock_version=int(payload["expected_lock_version"]),
                effective_from=str(payload["effective_from"]),
                effective_to=str(payload["effective_to"]),
                fields=fields,
                description=str(payload.get("description", "")),
                retire_previous=bool(payload.get("retire_previous", True)),
            )
            upgrade = runtime.catalog.upgrade_contract(req)
            td = runtime.migrator.compute_config_digest(runtime.active_transform_config)
            invalidated = runtime.staleness.invalidate_stale_entries(upgrade.contract, td)
            return HTTPStatus.OK, {
                "upgrade": upgrade.to_dict(),
                "invalidated_cache_entries": invalidated,
            }

        if verb == "POST" and path == "/api/recommend":
            payload = _parse_json_body(body_bytes)
            result = runtime.recommend_captain(
                captain_id=str(payload.get("captain_id", "CAP-HZ-001")),
                as_of=payload.get("as_of"),
                contract_id=str(payload.get("contract_id", DEFAULT_CONTRACT_ID)),
                candidate_skus=payload.get("candidate_skus"),
                region=str(payload.get("region", "east_china")),
                tier=str(payload.get("tier", "gold")),
                fetch_latency_ms=float(payload.get("fetch_latency_ms", 40.0)),
                missing_feature_ratio_override=payload.get("missing_feature_ratio"),
                timed_out=bool(payload.get("timed_out", False)),
                top_k=int(payload.get("top_k", 4)),
            )
            return HTTPStatus.OK, result

        if verb == "POST" and path == "/api/recommend/batch":
            payload = _parse_json_body(body_bytes)
            requests_list = payload.get("requests")
            if not isinstance(requests_list, list):
                raise ValueError("'requests' must be a JSON array")
            results = [
                runtime.recommend_captain(
                    captain_id=str(item.get("captain_id", "CAP-HZ-001")),
                    as_of=item.get("as_of"),
                    contract_id=str(item.get("contract_id", DEFAULT_CONTRACT_ID)),
                    candidate_skus=item.get("candidate_skus"),
                    region=str(item.get("region", "east_china")),
                    tier=str(item.get("tier", "gold")),
                    fetch_latency_ms=float(item.get("fetch_latency_ms", 40.0)),
                    missing_feature_ratio_override=item.get("missing_feature_ratio"),
                    timed_out=bool(item.get("timed_out", False)),
                    top_k=int(item.get("top_k", 4)),
                )
                for item in requests_list
            ]
            return HTTPStatus.OK, {"count": len(results), "results": results}

        if verb == "POST" and path == "/api/cushion":
            payload = _parse_json_body(body_bytes)
            state = runtime.cushion.update_switch_state(
                expected_lock_version=int(payload["expected_lock_version"]),
                mode=str(payload["mode"]),
                reason=str(payload.get("reason", "api_update")),
                timeout_budget_ms=payload.get("timeout_budget_ms"),
                max_missing_ratio=payload.get("max_missing_ratio"),
                consecutive_failures=int(payload.get("consecutive_failures", 0)),
                region=payload.get("region"),
                opened_at_epoch=payload.get("opened_at_epoch"),
            )
            return HTTPStatus.OK, {"cushion_state": state.to_dict()}

        if verb == "GET" and path == "/api/vouchers":
            limit = int(query.get("limit", ["50"])[0])
            items = runtime.vouchers.list_vouchers(limit=limit)
            return HTTPStatus.OK, {
                "count": len(items),
                "vouchers": [item.to_dict() for item in items],
            }

        if verb == "GET" and path == "/api/audit":
            cid = query.get("contract_id", [DEFAULT_CONTRACT_ID])[0]
            as_of = query.get("as_of", [None])[0]
            return HTTPStatus.OK, runtime.run_audit(contract_id=cid, as_of=as_of)

        if verb == "POST" and path == "/api/eval":
            payload = _parse_json_body(body_bytes)
            k = int(payload.get("k", 3))
            queries = [
                EvalQueryRecord(
                    query_id=str(q["query_id"]),
                    ranked_skus=tuple(str(x) for x in q.get("ranked_skus", ())),
                    relevant_skus=tuple(str(x) for x in q.get("relevant_skus", ())),
                )
                for q in payload.get("queries", [])
            ]
            report = runtime.ranker.evaluate_rankings(queries, k=k)
            return HTTPStatus.OK, report.to_dict()

        return HTTPStatus.NOT_FOUND, {"error": "NotFound", "path": path, "method": verb}

    except (OptimisticLockError, CushionConflictError, WindowOverlapError) as exc:
        return HTTPStatus.CONFLICT, {"error": type(exc).__name__, "detail": str(exc)}
    except (KeyError, ValueError, json.JSONDecodeError) as exc:
        return HTTPStatus.BAD_REQUEST, {"error": type(exc).__name__, "detail": str(exc)}


def make_handler(runtime: FeatureMeshRuntime) -> type[BaseHTTPRequestHandler]:
    class MeshRequestHandler(BaseHTTPRequestHandler):
        def _handle(self, method: str) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = self.rfile.read(length) if length > 0 else b""
            status, payload = dispatch_request(runtime, method, self.path, body)
            encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(int(status))
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:
            self._handle("GET")

        def do_POST(self) -> None:
            self._handle("POST")

        def log_message(self, format: str, *args: Any) -> None:
            return

    return MeshRequestHandler


def run_server(
    host: str | None = None,
    port: int | None = None,
    db_path: str | None = None,
) -> None:
    bind_host = host or os.environ.get("MESH_HOST", "0.0.0.0")
    bind_port = int(port if port is not None else os.environ.get("MESH_PORT", "8000"))
    vault_path = db_path or os.environ.get("MESH_DB_PATH", "./data/mesh_vault.sqlite3")
    runtime = FeatureMeshRuntime(db_path=vault_path)
    runtime.bootstrap_baseline()
    server = ThreadingHTTPServer((bind_host, bind_port), make_handler(runtime))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        runtime.close()


if __name__ == "__main__":
    run_server()
