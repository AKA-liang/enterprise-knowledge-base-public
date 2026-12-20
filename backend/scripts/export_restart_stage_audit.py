"""Source-bound B through F inventory; no external-service or production certification."""

import argparse
import ast
import hashlib
import inspect
import json
import re
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from app.restart.application import create_app
from app.restart.config import RestartSettings
from scripts.export_restart_case_runs import ROOT, source_manifest


def observed_error_codes(observations):
    codes = [item["safe_error"] for _, item in observations if item["safe_error"] is not None]
    if any(type(code) not in {str, int} for code in codes):
        raise ValueError("Observed errors must retain REST strings or JSON-RPC integers.")
    return sorted(set(codes), key=lambda code: (isinstance(code, str), code))


def check_report(report):
    source, checksum = source_manifest()
    if report.get("source_manifest_sha256") != checksum or report.get("source_files") != source:
        raise ValueError("Case report source manifest is stale or incomplete.")
    cases = report.get("cases", [])
    if not cases or any(c.get("conclusion") != "passed" for c in cases):
        raise ValueError("Stage delivery requires all collected cases to pass without skips.")
    if any(c.get("run_source_manifest_sha256") != checksum for c in cases):
        raise ValueError("Case execution is not bound to the current source manifest.")
    if len({c["subscenario_ref"] for c in cases}) != len(cases):
        raise ValueError("Duplicate case evidence must be resolved before delivery.")
    return cases


def flatten_routes(routes):
    for route in routes:
        # FastAPI may defer an included router rather than copy its routes.
        original = getattr(route, "original_router", None)
        if original is not None:
            yield from flatten_routes(original.routes)
        else:
            yield route


def type_refs(value):
    if isinstance(value, dict):
        return sorted(
            {
                *([value["$ref"].rsplit("/", 1)[-1]] if "$ref" in value else []),
                *(ref for part in value.values() for ref in type_refs(part)),
            }
        )
    if isinstance(value, list):
        return sorted({ref for part in value for ref in type_refs(part)})
    return []


def source_inventory():
    allowed_shared = {"app.core.errors", "app.services.keycloak"}
    imports = set()
    trees = {}
    for path in sorted((ROOT / "backend/app/restart").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        trees[path.stem] = tree
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                imports.add(node.module)
            elif isinstance(node, ast.Import):
                imports.update(name.name for name in node.names)
    external = sorted(
        name for name in imports if name.startswith("app.") and not name.startswith("app.restart")
    )
    if set(external) != allowed_shared:
        raise ValueError(f"Review changed restart dependency boundary: {external}")
    workers = []
    for module, entry, interval, stages in [
        (
            "file_worker",
            ["claim", "prepare", "run_one", "enqueue_rescan"],
            1,
            ["scan", "processing", "cleanup", "rescan"],
        ),
        ("retention", ["run_one", "attempt_cleanup"], 30, ["visitor security expiry"]),
        ("agent_cache_worker", ["run_one"], 1, ["task expiry", "physical cleanup retry"]),
        (
            "source_worker",
            ["run_one"],
            1,
            ["ordered inbox", "original-file pipeline", "effective/review/recovery"],
        ),
        (
            "source_poller",
            ["poll_once"],
            30,
            ["trusted feed", "durable cursor", "last-success/error"],
        ),
        (
            "chat_worker",
            ["claim", "prepare", "run_one"],
            1,
            [
                "evidence plan",
                "outbound admission",
                "current-result commit",
                "unknown attempt fence",
            ],
        ),
        (
            "purge",
            ["run_one", "run_purge"],
            30,
            ["90 day isolation expiry", "runtime and backup verification"],
        ),
    ]:
        for name in entry:
            node = next(
                n for n in trees[module].body if isinstance(n, ast.FunctionDef) and n.name == name
            )
            calls = {
                n.func.id
                for n in ast.walk(node)
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
            }
            if not {"verify_current", "lock_installation"} <= calls:
                raise ValueError(f"Current-fact gate missing at {module}.{name}")
        workers.append(
            {
                "module": f"app.restart.{module}",
                "entry_functions": entry,
                "poll_seconds": interval,
                "stages": stages,
                "startup": "explicit CLI only",
                "current_fact_gate": "source checked",
            }
        )
    lifespan = next(
        n
        for n in ast.walk(trees["application"])
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "lifespan"
    )
    startup_calls = sorted(
        n.func.id
        for n in ast.walk(lifespan)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
    )
    if startup_calls != ["verify_database"]:
        raise ValueError("Review changed API startup before stage delivery.")
    return {
        "evidence_kind": "current source inventory plus separately linked runtime tests",
        "api_startup_calls": startup_calls,
        "automatic_workers": [],
        "automatic_legacy_schedules": [],
        "workers": workers,
        "request_thread": {
            "module": "app.restart.visitors",
            "purpose": "bounded request lease heartbeat",
            "startup": "during public_slot only; released on exit",
        },
        "manual_commands": {
            "app.restart.cli": ["init", "bootstrap", "reconcile", "manifest"],
            "app.restart.recovery": ["backup", "restore", "replay", "open", "reconcile", "status"],
        },
        "projection_consumer": (
            "documents.consume_review_notice; explicit callback, no startup runner"
        ),
        "shared_modules": external,
        "content_route": (
            "GET /api/v1/content/{grant_id}; current actor, scope, version, scan and bytes"
        ),
        "limits": (
            "Source inventory is not deployment/process inventory or real adapter acceptance."
        ),
    }


def build_audit(report):
    cases = check_report(report)
    settings = RestartSettings(
        _env_file=None,
        environment="test",
        database_url="sqlite+pysqlite:///:memory:",
        command_hmac_secret=hashlib.sha256(b"Stage schema only").hexdigest(),
    )
    app = create_app(settings)
    try:
        schema = app.openapi()
        all_routes = list(flatten_routes(app.routes))
        schema_paths = set(schema["paths"])
        documentation_paths = {"/api/openapi.json", "/api/docs", "/docs/oauth2-redirect", "/redoc"}
        hidden = [
            getattr(r, "path", type(r).__name__)
            for r in all_routes
            if getattr(r, "path", None) not in schema_paths | documentation_paths
        ]
        if hidden:
            raise ValueError(f"Unreviewed hidden runtime routes: {hidden}")
        routes = {
            (method.lower(), r.path): r
            for r in all_routes
            if getattr(r, "include_in_schema", False)
            for method in r.methods
        }
        expected = {
            (method, path) for path, methods in schema["paths"].items() for method in methods
        }
        if set(routes) != expected:
            raise ValueError("Actual route table and OpenAPI differ.")
        operations = []
        for method, path in sorted(expected):
            pattern = re.compile(
                "^"
                + "/".join("[^/]+" if p.startswith("{") else re.escape(p) for p in path.split("/"))
                + "$"
            )
            observations = [
                (case, http)
                for case in cases
                for http in case.get("http", [])
                if http["method"].lower() == method and pattern.fullmatch(http["path"])
            ]
            operation = schema["paths"][path][method]
            optional_listen = (
                method == "get"
                and path == "/api/v1/agent/mcp"
                and operation.get("x-mcp-optional-listen") is True
            )
            positive = [(case, h) for case, h in observations if h["http_status"] < 400]
            protocol_completion = [
                (case, h) for case, h in observations if optional_listen and h["http_status"] == 405
            ]
            negative = [(case, h) for case, h in observations if h["http_status"] >= 400]
            if (not positive and not protocol_completion) or (
                path.startswith("/api/v1/") and not negative
            ):
                raise ValueError(
                    f"Missing success/denial runtime evidence: {method.upper()} {path}"
                )
            if any(not h.get("response_schema_validated") for _, h in observations):
                raise ValueError(f"Unvalidated actual response: {method.upper()} {path}")
            operation = schema["paths"][path][method]
            if "422" in operation["responses"]:
                raise ValueError("Validation must describe the actual 400/ErrorEnvelope contract.")
            route = routes[method, path]
            if not route.endpoint.__module__.startswith("app.restart."):
                raise ValueError(f"Unexpected handler namespace: {route.endpoint.__module__}")
            ids = {h["request_id"] for _, h in observations}
            actions = {
                a["action"]
                for case, _ in observations
                for a in case.get("audit_order", [])
                if a["request_id"] in ids
            }
            source = Path(inspect.getsourcefile(route.endpoint)).relative_to(ROOT).as_posix()
            operations.append(
                {
                    "method": method.upper(),
                    "path": path,
                    "operation_id": operation["operationId"],
                    "handler": f"{route.endpoint.__module__}.{route.endpoint.__qualname__}",
                    "source": source,
                    "line": inspect.getsourcelines(route.endpoint)[1],
                    "request_types": type_refs(operation.get("requestBody", {})),
                    "request_media_types": sorted(
                        operation.get("requestBody", {}).get("content", {})
                    ),
                    "response_media_types": {
                        status: sorted(value.get("content", {}))
                        for status, value in operation["responses"].items()
                    },
                    "input_headers": sorted(
                        p["name"] for p in operation.get("parameters", []) if p["in"] == "header"
                    ),
                    "response_types": {
                        status: type_refs(value) for status, value in operation["responses"].items()
                    },
                    "observed_statuses": sorted({h["http_status"] for _, h in observations}),
                    "observed_errors": observed_error_codes(negative),
                    "observed_audit_actions": sorted(actions),
                    "etag_observed": any(h.get("etag") for _, h in positive),
                    "success_cases": sorted({c["subscenario_ref"] for c, _ in positive}),
                    "protocol_completion_cases": sorted(
                        {c["subscenario_ref"] for c, _ in protocol_completion}
                    ),
                    "denial_cases": sorted({c["subscenario_ref"] for c, _ in negative}),
                    "evidence_kinds": sorted({c["evidence_kind"] for c, _ in observations}),
                }
            )
        return {
            "generated_at": datetime.now(UTC).isoformat(),
            "source_manifest_sha256": report["source_manifest_sha256"],
            "summary": {
                "actual_operations": len(operations),
                "success_covered": sum(bool(o["success_cases"]) for o in operations),
                "optional_protocol_covered": sum(
                    bool(o["protocol_completion_cases"]) for o in operations
                ),
                "api_denial_covered": sum(p.startswith("/api/v1/") for _, p in expected),
                "case_outcomes": dict(Counter(c["conclusion"] for c in cases)),
            },
            "source_inventory": source_inventory(),
            "operations": operations,
            "closed_loops": [
                {
                    "case": c["subscenario_ref"],
                    "empty_start": c["empty_start"],
                    "steps": c["stage_steps"],
                }
                for c in cases
                if "stage_steps" in c
            ],
            "not_run": report["not_run"],
        }
    finally:
        app.state.sessions.kw["bind"].dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case_report", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    result = build_audit(json.loads(args.case_report.read_text(encoding="utf-8")))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result["summary"]))


if __name__ == "__main__":
    main()
