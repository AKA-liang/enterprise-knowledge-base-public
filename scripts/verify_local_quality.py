"""Repeatable local quality and account-boundary acceptance on existing private files.

Reads only the fixed loopback Docker trial. --with-model creates bounded test chat
runs using the configured model; it never uploads, shares or replaces documents.
"""

import argparse
import hashlib
import json
import re
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_local_docker import PRIVATE, PUBLIC, ROOT, Trial, oidc_token

FACTS = (
    (
        "task_minutes",
        "docs/AGENT_INTEGRATION.md",
        "智能体任务最长保留多少分钟？",
        "30",
        True,
    ),
    (
        "link_minutes",
        "docs/AGENT_INTEGRATION.md",
        "智能体原件下载链接最长有效多少分钟？",
        "5",
        True,
    ),
    (
        "calls_per_minute",
        "docs/AGENT_INTEGRATION.md",
        "每个实际账号每分钟最多调用工具多少次？",
        "60",
        False,
    ),
    (
        "active_tasks",
        "docs/AGENT_INTEGRATION.md",
        "每个实际账号最多同时保留几个未结束任务？",
        "3",
        False,
    ),
    (
        "original_limit",
        "docs/AGENT_INTEGRATION.md",
        "智能体上传原件的大小上限是多少 MiB？",
        "64",
        False,
    ),
    (
        "backup_cipher",
        "docs/LOCAL_SECURITY_AND_RECOVERY.md",
        "新增备份使用哪种加密算法？",
        "AES-256-GCM",
        True,
    ),
)
GPU_NAMES = ("gpu-trial-8246.png", "gpu-trial-8246.pdf", "gpu-trial-8246.md")
FACT_CONTEXT = {
    "task_minutes": "创建后最长",
    "link_minutes": "链接最长",
    "calls_per_minute": "工具调用",
    "active_tasks": "未结束任务",
    "original_limit": "原件上限",
    "backup_cipher": "备份",
}


class VerificationFailure(ValueError):
    """A safe, stable diagnostic without response bodies or credentials."""


def require(condition, code):
    if not condition:
        raise VerificationFailure(code)


def contains_value(text, expected):
    if expected.isdigit():
        return re.search(r"(?<!\d)" + re.escape(expected) + r"(?!\d)", text) is not None
    return expected.casefold() in text.casefold()


def verify_anchor(source, item, original=None):
    """Verify the returned version and actual location, not merely nonempty citation IDs."""
    anchor = source.get("anchor") or {}
    require(
        source.get("document_id") == item["document_id"], "SOURCE_DOCUMENT_MISMATCH"
    )
    require(source.get("version_id") == item["version_id"], "SOURCE_VERSION_MISMATCH")
    require(
        anchor.get("document_id") == item["document_id"], "ANCHOR_DOCUMENT_MISMATCH"
    )
    require(anchor.get("version_id") == item["version_id"], "ANCHOR_VERSION_MISMATCH")
    kind = anchor.get("kind")
    if kind == "paragraph":
        start, end = anchor.get("line_start"), anchor.get("line_end")
        require(
            type(start) is int and type(end) is int and 1 <= start <= end,
            "SOURCE_LINES_MISSING",
        )
        require(original is not None, "SOURCE_ORIGINAL_MISSING")
        lines = original.decode("utf-8-sig").splitlines()
        require(end <= len(lines), "SOURCE_LINES_OUTSIDE_ORIGINAL")
        require(
            source.get("text") == "\n".join(lines[start - 1 : end]),
            "SOURCE_TEXT_DIFFERS",
        )
    elif kind in {"image_region", "pdf_page"}:
        bbox = anchor.get("bbox")
        require(
            isinstance(bbox, (tuple, list)) and len(bbox) == 4, "SOURCE_REGION_MISSING"
        )
        x1, y1, x2, y2 = bbox
        require(0 <= x1 < x2 and 0 <= y1 < y2, "SOURCE_REGION_INVALID")
        require(x2 <= anchor.get("image_width", 0), "SOURCE_REGION_OUTSIDE_IMAGE")
        require(y2 <= anchor.get("image_height", 0), "SOURCE_REGION_OUTSIDE_IMAGE")
        if kind == "pdf_page":
            require(
                type(anchor.get("page")) is int and anchor["page"] >= 1,
                "SOURCE_PAGE_MISSING",
            )
    else:
        raise VerificationFailure("UNEXPECTED_SOURCE_KIND")
    return {k: v for k, v in anchor.items() if v is not None}


def verify_grounded_answer(
    answer, item, expected, resolve, original=None, *, context=""
):
    require(answer.get("status") == "completed", "ANSWER_NOT_COMPLETED")
    segments = answer.get("segments", [])
    require(bool(segments), "ANSWER_EMPTY")
    citations = {c["citation_id"]: c for c in answer.get("citations", [])}
    used = {ref for segment in segments for ref in segment.get("source_refs", [])}
    require(bool(used) and used <= citations.keys(), "ANSWER_USED_CITATIONS_MISSING")
    sources = {}
    for identity in used:
        citation = citations[identity]
        require(citation.get("visibility") == "visible", "ANSWER_CITATION_HIDDEN")
        require(citation.get("source_kind") == "document", "ANSWER_UNEXPECTED_SOURCE")
        source = resolve(identity)
        verify_anchor(source, item, original)
        require(
            citation.get("version_id") == source["version_id"],
            "CITATION_VERSION_MISMATCH",
        )
        sources[identity] = source
    # An unrelated citation elsewhere in the answer cannot support the expected fact.
    supported = any(
        contains_value(segment.get("text") or "", expected)
        and any(
            contains_value(sources[ref].get("text") or "", expected)
            and context in (sources[ref].get("text") or "")
            for ref in segment.get("source_refs", [])
            if ref in sources
        )
        for segment in segments
    )
    require(supported, "EXPECTED_FACT_NOT_SUPPORTED_BY_USED_SOURCE")
    return {"used_citations": len(used), "expected_fact_supported": True}


def verify_refusal(answer):
    require(answer.get("status") == "evidence_insufficient", "EXPECTED_REFUSAL_MISSING")
    require(not answer.get("segments"), "REFUSAL_HAS_ANSWER")


def source_digest():
    paths = sorted((ROOT / "backend/app").rglob("*.py"))
    paths += [Path(__file__), ROOT / "scripts/verify_local_docker.py"]
    digest = hashlib.sha256()
    for path in paths:
        digest.update(
            path.relative_to(ROOT).as_posix().encode() + b"\0" + path.read_bytes()
        )
    return digest.hexdigest()


def save(path, result):
    pending = path.with_suffix(".new")
    pending.write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    pending.replace(path)


def original_bytes(trial, item):
    grant = trial.request(
        "POST",
        "/api/v1/document-content-grants",
        expected=201,
        body={
            "document_id": item["document_id"],
            "version_id": item["version_id"],
            "purpose": "download",
        },
    ).json()
    response = trial.request("GET", grant["content_url"])
    require(
        hashlib.sha256(response.content).hexdigest() == item["sha256"],
        "ORIGINAL_DIGEST_MISMATCH",
    )
    part = trial.request(
        "GET", grant["content_url"], expected=206, headers={"Range": "bytes=0-15"}
    )
    require(part.content == response.content[:16], "ORIGINAL_RANGE_DIFFERS")
    return response.content, grant["content_url"]


def selection(item):
    return {"mode": "documents", "document_ids": [item["document_id"]]}


def search_case(trial, item, query, expected, original, *, gpu=False, context=""):
    started = time.monotonic()
    response = trial.request(
        "POST",
        "/api/v1/knowledge/search",
        body={"query": query, "match_mode": "natural", "selection": selection(item)},
    ).json()
    elapsed = time.monotonic() - started
    require(response.get("retrieval_status") == "ready", "GPU_RETRIEVAL_NOT_READY")
    hits = response.get("items", [])
    require(bool(hits), "EXPECTED_SEARCH_HIT_MISSING")
    for hit in hits:
        require(
            hit.get("document_id") == item["document_id"], "SEARCH_SELECTION_ESCAPED"
        )
        require(hit.get("version_id") == item["version_id"], "SEARCH_VERSION_MISMATCH")
    index = next(
        (
            n
            for n, hit in enumerate(hits, 1)
            if contains_value(hit["text"], expected) and context in hit["text"]
        ),
        None,
    )
    require(index is not None, "EXPECTED_VALUE_NOT_RETRIEVED")
    hit = hits[index - 1]
    preview = trial.request("GET", f"/api/v1/knowledge/chunks/{hit['chunk_id']}").json()
    source = preview["source"]
    require(source["text"] == hit["text"], "SEARCH_PREVIEW_DIFFERS")
    anchor = verify_anchor(source, item, original)
    if gpu:
        require(bool(preview.get("image_url")), "SOURCE_IMAGE_MISSING")
        image = trial.request("GET", preview["image_url"])
        require(
            image.headers.get("content-type", "").startswith("image/"),
            "SOURCE_IMAGE_INVALID",
        )
    return {
        "status": response["retrieval_status"],
        "profile": response["retrieval_profile"],
        "seconds": round(elapsed, 4),
        "expected_rank": index,
        "anchor": anchor,
        "chunk_id": hit["chunk_id"],
        "original_sha256": item["sha256"],
    }


def ask_case(trial, item, question, record, persist):
    started = time.monotonic()
    created = trial.request(
        "POST",
        "/api/v1/knowledge/chat-runs",
        expected=202,
        body={"question": question, "scope": "documents", "selection": selection(item)},
    ).json()
    record.update(run_id=created["run_id"], status=created["status"])
    persist()  # Keep the accepted operation before polling; never silently submit it again.
    deadline = time.monotonic() + 240
    while True:
        answer = trial.request(
            "GET", f"/api/v1/knowledge/chat-runs/{created['run_id']}"
        ).json()
        record["status"] = answer["status"]
        if answer["status"] not in {"queued", "running", "pending"}:
            break
        require(time.monotonic() < deadline, "ANSWER_WAIT_EXPIRED")
        time.sleep(1)
    record["seconds"] = round(time.monotonic() - started, 4)
    persist()
    return answer


def verify_roles(trial, item, chunk_id, content_url):
    owner = trial.request("GET", "/api/v1/me").json()
    require(owner["user_id"] == trial.admin["id"], "PERSONAL_OWNER_MISMATCH")
    document = trial.request("GET", "/api/v1/documents/" + item["document_id"]).json()
    require(
        document["original_uploader_id"] == trial.admin["id"], "DOCUMENT_OWNER_MISMATCH"
    )
    require(
        not document["scope_states"] and document["first_shared_at"] is None,
        "DOCUMENT_NOT_PRIVATE",
    )
    checks = [
        {
            "role": "owner_admin",
            "document_read": 200,
            "source_read": 200,
            "original_read": 200,
        }
    ]
    observed = set()
    for account in trial.credentials["accounts"]:
        if account["id"] == trial.admin["id"]:
            continue
        kind = account["kind"]
        require(
            kind in {"employee", "customer"} and kind not in observed,
            "UNEXPECTED_TEST_ACCOUNT",
        )
        observed.add(kind)
        headers = {"Authorization": "Bearer " + oidc_token(account)}
        for path in (
            "/api/v1/documents/" + item["document_id"],
            "/api/v1/knowledge/chunks/" + chunk_id,
            content_url,
        ):
            trial.request("GET", path, expected=404, headers=headers)
        trial.request(
            "POST",
            "/api/v1/knowledge/search",
            expected=404,
            headers=headers,
            body={"query": "智能体任务", "selection": selection(item)},
        )
        results = trial.request(
            "POST",
            "/api/v1/knowledge/search",
            headers=headers,
            body={
                "query": "智能体任务",
                "match_mode": "keyword",
                "selection": {"mode": "authorized"},
            },
        ).json()
        require(
            not any(
                hit["document_id"] == item["document_id"] for hit in results["items"]
            ),
            "PRIVATE_SEARCH_LEAK",
        )
        checks.append(
            {
                "role": kind,
                "private_document_source_original_selected_search": 404,
                "authorized_search_excludes_private": True,
            }
        )
    require(observed == {"employee", "customer"}, "MULTIROLE_ACCOUNT_MISSING")
    with httpx.Client(base_url=PUBLIC, timeout=30, trust_env=False) as visitor:
        require(
            visitor.post("/api/v1/public/sessions").status_code == 201,
            "VISITOR_SESSION_FAILED",
        )
        for path in (
            "/api/v1/public/documents/" + item["document_id"],
            "/api/v1/public/knowledge/chunks/" + chunk_id,
            "/api/v1/public/knowledge/chunks/" + chunk_id + "/original",
        ):
            require(
                visitor.get(path).status_code == 404,
                "VISITOR_PRIVATE_ACCESS_NOT_DENIED",
            )
        response = visitor.post(
            "/api/v1/public/knowledge/search",
            json={"query": "智能体任务", "selection": selection(item)},
        )
        require(response.status_code == 404, "VISITOR_SELECTED_SEARCH_NOT_DENIED")
        response = visitor.post(
            "/api/v1/public/knowledge/search",
            json={"query": "智能体任务", "match_mode": "keyword"},
        )
        require(response.status_code == 200, "VISITOR_SEARCH_FAILED")
        require(
            not any(
                hit["document_id"] == item["document_id"]
                for hit in response.json()["items"]
            ),
            "VISITOR_SEARCH_LEAK",
        )
        require(
            visitor.get(
                "/api/v1/me", headers={"X-Dev-Subject": "fixture-admin"}
            ).status_code
            == 401,
            "DEV_IDENTITY_ACCEPTED",
        )
    checks.append(
        {
            "role": "visitor",
            "private_document_source_original_selected_search": 404,
            "authorized_search_excludes_private": True,
            "dev_identity_rejected": True,
        }
    )
    return checks


def run(with_model=False):
    from app.restart.private_files import no_links, verify_private

    verify_private(no_links(PRIVATE))
    folder = no_links(PRIVATE / "quality-runs")
    folder.mkdir(exist_ok=True)
    verify_private(folder)
    run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:8]
    path = folder / (run_id + ".json")
    config_digest = hashlib.sha256((ROOT / ".env.restart").read_bytes()).hexdigest()
    result = {
        "run_id": run_id,
        "started_at": datetime.now(UTC).isoformat(),
        "passed": False,
        "scope": "local_api_existing_personal_documents",
        "browser_acceptance": "not_run",
        "with_model": with_model,
        "source_sha256": source_digest(),
        "repository_head": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip(),
        "model_configuration_unchanged": None,
        "checks": [],
    }
    persist = lambda: save(path, result)
    persist()
    trial = None
    try:
        trial = Trial()
        corpus = json.loads(
            (
                ROOT / "data/restart-personal/local/project-documents-current.json"
            ).read_bytes()
        )
        items = {item["path"]: item for item in corpus["items"]}
        original_cache, grants = {}, {}
        for _, relative, _, _, _ in FACTS:
            require(relative in items, "FIXED_CORPUS_DOCUMENT_MISSING")
            if relative not in original_cache:
                original_cache[relative], grants[relative] = original_bytes(
                    trial, items[relative]
                )
        for label, relative, question, expected, model in FACTS:
            record = {"case": label, "kind": "project_fact", "passed": False}
            result["checks"].append(record)
            persist()
            item = items[relative]
            record["search"] = search_case(
                trial,
                item,
                question,
                expected,
                original_cache[relative],
                context=FACT_CONTEXT[label],
            )
            if with_model and model:
                record["answer"] = {}
                answer = ask_case(trial, item, question, record["answer"], persist)
                record["answer"].update(
                    verify_grounded_answer(
                        answer,
                        item,
                        expected,
                        lambda identity: trial.request(
                            "GET", f"/api/v1/knowledge/citations/{identity}/source"
                        ).json()["source"],
                        original_cache[relative],
                        context=FACT_CONTEXT[label],
                    )
                )
            record["passed"] = True
            persist()
            print(f"Quality case passed: {label}", flush=True)
        gpu = json.loads((PRIVATE / "gpu-integration.json").read_bytes()).get(
            "uploads", {}
        )
        for name in GPU_NAMES:
            require(name in gpu, "EXISTING_GPU_SAMPLE_MISSING")
            item = gpu[name]
            original, _ = original_bytes(trial, item)
            record = {"case": name, "kind": "existing_gpu_sample", "passed": False}
            result["checks"].append(record)
            persist()
            record["search"] = search_case(
                trial,
                item,
                "苍鹭项目由谁负责？",
                "陈澄",
                original,
                gpu=not name.endswith(".md"),
            )
            if with_model and name.endswith(".md"):
                record["answer"] = {}
                answer = ask_case(
                    trial, item, "苍鹭项目由谁负责？", record["answer"], persist
                )
                record["answer"].update(
                    verify_grounded_answer(
                        answer,
                        item,
                        "陈澄",
                        lambda identity: trial.request(
                            "GET", f"/api/v1/knowledge/citations/{identity}/source"
                        ).json()["source"],
                        original,
                    )
                )
            record["passed"] = True
            persist()
            print(f"Quality case passed: {name}", flush=True)
        relative = FACTS[0][1]
        # A download grant is short-lived; obtain a fresh one immediately before cross-account checks.
        _, fresh_grant = original_bytes(trial, items[relative])
        result["roles"] = verify_roles(
            trial,
            items[relative],
            result["checks"][0]["search"]["chunk_id"],
            fresh_grant,
        )
        persist()
        if with_model:
            record = {
                "case": "unsupported_project_budget",
                "kind": "refusal",
                "passed": False,
                "answer": {},
            }
            result["checks"].append(record)
            persist()
            answer = ask_case(
                trial,
                gpu["gpu-trial-8246.md"],
                "苍鹭项目的采购预算具体是多少元？",
                record["answer"],
                persist,
            )
            verify_refusal(answer)
            record["passed"] = True
        require(
            config_digest
            == hashlib.sha256((ROOT / ".env.restart").read_bytes()).hexdigest(),
            "MODEL_CONFIGURATION_CHANGED",
        )
        result["model_configuration_unchanged"] = True
        result["passed"] = True
    except Exception as exc:
        result["failure"] = {
            "type": type(exc).__name__,
            "code": str(exc)
            if isinstance(exc, VerificationFailure)
            else "CHECK_FAILED",
        }
        raise
    finally:
        result["completed_at"] = datetime.now(UTC).isoformat()
        persist()
        if trial is not None:
            trial.http.close()
        print(f"Quality evidence: {path}", flush=True)
    print(
        f"Quality passed: {len(result['checks'])} cases; 4 account roles; model={with_model}",
        flush=True,
    )
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--with-model",
        action="store_true",
        help="Create five bounded chat tests using the unchanged model.",
    )
    args = parser.parse_args()
    try:
        run(with_model=args.with_model)
    except Exception as exc:  # noqa: BLE001 - do not print private HTTP exception payloads.
        code = str(exc) if isinstance(exc, VerificationFailure) else type(exc).__name__
        print(f"Local quality acceptance failed: {code}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
