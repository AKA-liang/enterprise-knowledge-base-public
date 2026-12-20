"""Turn restart JUnit evidence into a body-free, source-bound local case report."""

import argparse
import hashlib
import json
import subprocess
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def source_manifest():
    patterns = [
        "backend/app/restart/*.py",
        "backend/app/restart_main.py",
        "backend/app/main.py",
        "backend/app/core/errors.py",
        "backend/app/services/keycloak.py",
        "backend/pyproject.toml",
        "backend/README.md",
        "backend/Dockerfile",
        "backend/.dockerignore",
        "backend/entrypoint.sh",
        "backend/alembic.restart.ini",
        "backend/restart_migrations/**/*.py",
        "backend/restart_tests/*.py",
        "backend/scripts/export_restart_*.py",
        "backend/scripts/verify_restart_*.py",
        "scripts/*-restart-demo.ps1",
        "scripts/*-personal-library.ps1",
        "scripts/start-api.ps1",
        "frontend/src/restart/*",
        "frontend/src/api/auth*.ts",
        "frontend/src/api/oidcCryptoFallback*.ts",
        "frontend/src/main.tsx",
        "frontend/src/test/*.ts",
        "frontend/src/vite-env.d.ts",
        "frontend/src/*callback.ts",
        "frontend/src/silent-renew.ts",
        "frontend/*.html",
        "frontend/Dockerfile",
        "frontend/nginx.conf",
        "frontend/scripts/*.mjs",
        "frontend/vite.config.ts",
        "frontend/eslint.config.js",
        "frontend/tsconfig*.json",
        "frontend/package.json",
        "package.json",
        "pnpm-workspace.yaml",
        "pnpm-lock.yaml",
        ".env.restart.example",
        ".env.restart.runtime.example",
        "compose.yaml",
        ".dockerignore",
        "docs/api/restart-openapi.yaml",
    ]
    paths = sorted({p for pattern in patterns for p in ROOT.glob(pattern) if p.is_file()})
    source = [
        {
            "path": p.relative_to(ROOT).as_posix(),
            "sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
        }
        for p in paths
    ]
    return source, hashlib.sha256(json.dumps(source, sort_keys=True).encode()).hexdigest()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("junit", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    cases = []
    for node in ET.parse(args.junit).getroot().iter("testcase"):
        record = next(
            (
                p.get("value")
                for p in node.iter("property")
                if p.get("name") == "restart_case_evidence"
            ),
            None,
        )
        if record is None:
            raise SystemExit("Missing restart subscenario evidence in JUnit.")
        record = json.loads(record)
        outcome = (
            "failed"
            if node.find("failure") is not None or node.find("error") is not None
            else "skipped"
            if node.find("skipped") is not None
            else "passed"
        )
        record["conclusion"] = outcome
        cases.append(record)
    source, source_hash = source_manifest()
    if any(case.get("run_source_manifest_sha256") != source_hash for case in cases):
        raise SystemExit("JUnit evidence was collected against different or unbound source files.")
    report = {
        "generated_at": datetime.now(UTC).isoformat(),
        "git_head": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip(),
        "source_manifest_sha256": source_hash,
        "source_files": source,
        "scope": "B-00 through F implemented local subscenarios; not full primary-case acceptance",
        "summary": dict(Counter(case["conclusion"] for case in cases)),
        "evidence_kinds": dict(Counter(case["evidence_kind"] for case in cases)),
        "not_run": [
            "real IdP/browser login",
            "real antivirus engine and malicious-format sample acceptance",
            *(
                []
                if any(
                    c.get("component_evidence", {}).get("loop_count", 0) > 0
                    and c["conclusion"] == "passed"
                    for c in cases
                )
                else ["explicit real OCR/Office/model/search/QA component acceptance"]
            ),
            "actual OA/source and formal business corpus acceptance",
            "fixed Windows browser workflow and frozen quality/capacity/cost/recovery targets",
            "production storage/backup integration and deployment",
            "production web retrieval/retention adapter and actual own-agent product integration",
        ],
        "cases": cases,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        json.dumps(
            {
                "summary": report["summary"],
                "evidence_kinds": report["evidence_kinds"],
                "source_manifest_sha256": report["source_manifest_sha256"],
            }
        )
    )


if __name__ == "__main__":
    main()
