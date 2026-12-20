"""Exposed B operations must share current identity rejection and concrete response schemas."""

import re
from uuid import uuid4

import pytest
from domain_fixtures import join_unit, new_unit, subject
from sqlalchemy import func, select
from test_domain_postgres import creator
from test_file_intake import ControlledScanner, activated, begin_upload, candidate, send_parts
from test_personal_lifecycle import status

from app.restart.file_adapters import ControlledProcessor, UnavailableProcessor
from app.restart.file_store import checksum
from app.restart.file_worker import run_one
from app.restart.models import Installation, Operation, OutboxEvent

pytestmark = pytest.mark.acceptance("API01", "API04", "AUTH01", "AUTH03", "BOOT01", "SC06")


def inactive_route_matrix(r):
    account = creator(r)("inactive-route-probe")
    actor = subject(r, account)
    status(r, account, "disable")
    with r.factory() as db:
        before = [
            db.scalar(select(func.count()).select_from(model)) for model in (Operation, OutboxEvent)
        ]
        sequence = db.get(Installation, 1).control_sequence
    seen = set()
    for path, methods in r.app.openapi()["paths"].items():
        if not path.startswith("/api/v1/"):
            continue
        concrete = re.sub(r"\{[^}]+\}", lambda m: "1" if m[0] == "{number}" else str(uuid4()), path)
        for method in methods:
            response = r.request(
                method.upper(),
                concrete,
                {} if method in {"post", "put", "patch"} else None,
                subject=actor,
                revision=1,
            )
            assert response.status_code == 401, (method, path, response.text)
            assert response.json()["error"]["code"] == "AUTHENTICATION_REQUIRED"
            assert response.headers["Cache-Control"] == "no-store"
            seen.add((method, path))
    expected = {
        (method, path)
        for path, methods in r.app.openapi()["paths"].items()
        if path.startswith("/api/v1/")
        for method in methods
    }
    assert seen == expected
    with r.factory() as db:
        after = [
            db.scalar(select(func.count()).select_from(model)) for model in (Operation, OutboxEvent)
        ]
        assert before == after and db.get(Installation, 1).control_sequence == sequence


def test_current_disabled_identity_rejected_across_all_routes(runtime):
    inactive_route_matrix(runtime)


def test_native_current_disabled_identity_rejected_across_all_routes(postgres_runtime):
    inactive_route_matrix(postgres_runtime)


def test_directory_retention_and_receipt_reads_have_success_contracts(runtime):
    r = runtime
    account = creator(r)("customer-directory-probe", "customer")
    unit = new_unit(r)
    join_unit(r, account, unit)
    for path in (
        "/api/v1/admin/customer-units",
        f"/api/v1/admin/customer-units/{unit['id']}",
        "/api/v1/admin/customer-membership-requests",
        "/api/v1/admin/retention-policies/visitor-security",
        "/api/v1/admin/managed-backups",
        "/api/v1/admin/recovery-runs",
    ):
        response = r.request("GET", path)
        assert response.status_code == 200, response.text
    response = r.request("POST", "/api/v1/admin/retention-policies/visitor-security/cleanup", {})
    assert response.status_code == 200, response.text
    identity = response.json()["cleanup"]["id"]
    assert r.request("GET", f"/api/v1/admin/security-cleanups/{identity}").status_code == 200


def test_upload_size_limits_are_documented_errors(runtime):
    r = runtime
    owner = creator(r)()
    r.settings.upload_max_bytes = 2
    response = r.request(
        "POST",
        "/api/v1/uploads",
        {
            "title": "size-limit",
            "filename": "size.txt",
            "size": 3,
            "declared_format": "txt",
            "initial_processing_policy": False,
        },
        subject=subject(r, owner),
    )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "UPLOAD_SIZE_LIMIT"
    r.settings.upload_max_bytes = 10
    r.settings.upload_part_bytes = 2
    created = begin_upload(r, owner, b"abc")
    response = r.client.put(
        f"/api/v1/uploads/{created['upload']['id']}/parts/1",
        content=b"abc",
        headers={
            "X-Dev-Subject": subject(r, owner),
            "Idempotency-Key": str(uuid4()),
            "X-Content-SHA256": checksum(b"abc"),
            "Content-Type": "application/octet-stream",
        },
    )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "UPLOAD_PART_LIMIT"


def test_legacy_direct_content_and_single_scope_governance_routes_are_absent(runtime):
    r = runtime
    owner = creator(r)()
    original = candidate(r, owner, activated(r, owner))
    doc_id = original["document_id"]
    for method, path in (
        ("GET", f"/documents/{doc_id}/preview"),
        ("GET", f"/documents/{doc_id}/preview/content?grant=old-grant"),
        ("PATCH", f"/documents/{doc_id}"),
        ("DELETE", f"/documents/{doc_id}"),
        ("POST", f"/documents/{doc_id}/restore"),
        ("GET", "/publication-requests"),
        ("GET", "/offboarding-cases"),
    ):
        response = r.request(method, "/api/v1" + path, {} if method != "GET" else None)
        assert response.status_code in {404, 405}, response.text
        assert b"original-body" not in response.content


def test_validation_contract_matches_the_actual_400_error(runtime):
    schema = runtime.app.openapi()
    assert all(
        "422" not in operation["responses"]
        for methods in schema["paths"].values()
        for operation in methods.values()
    )
    response = runtime.request("POST", "/api/v1/admin/accounts", {})
    assert response.status_code == 400 and response.json()["error"]["code"] == "VALIDATION_ERROR"
    assert runtime.provider.create_count == 0


def async_file_replays(r):
    owner = creator(r)()
    actor = subject(r, owner)
    data = b"original-body"
    made = send_parts(r, owner, begin_upload(r, owner, data), data, complete=False)
    complete_key = str(uuid4())
    complete_path = f"/api/v1/uploads/{made['upload']['id']}/complete"
    body = {"sha256": checksum(data)}
    first = r.request("POST", complete_path, body, revision=1, key=complete_key, subject=actor)
    assert first.status_code == 202, first.text
    assert run_one(r.factory, r.settings)  # Unconfigured scanner fails closed.
    replay = r.request("POST", complete_path, body, revision=1, key=complete_key, subject=actor)
    assert (
        replay.status_code == 200 and replay.json()["operation_id"] == first.json()["operation_id"]
    )
    for stage in ("scan", "processing"):
        c = candidate(r, owner, made)
        path = f"/api/v1/candidates/{c['id']}/retry"
        key = str(uuid4())
        first = r.request(
            "POST", path, {"stage": stage}, revision=c["revision"], key=key, subject=actor
        )
        assert first.status_code == 202, first.text
        if stage == "scan":
            assert run_one(r.factory, r.settings, scanner=ControlledScanner())
            assert run_one(r.factory, r.settings, processor=UnavailableProcessor())
            assert candidate(r, owner, made)["safe_error"] == "PROCESSOR_NOT_CONFIGURED"
        else:
            assert run_one(r.factory, r.settings, processor=ControlledProcessor(r.settings))
        replay = r.request(
            "POST", path, {"stage": stage}, revision=c["revision"], key=key, subject=actor
        )
        assert replay.status_code == 200, replay.text
        assert replay.json()["operation_id"] == first.json()["operation_id"]
    later = send_parts(r, owner, begin_upload(r, owner), complete=False)
    c = candidate(r, owner, later)
    key = str(uuid4())
    path = f"/api/v1/candidates/{c['id']}/withdraw"
    first = r.request("POST", path, {}, revision=c["revision"], key=key, subject=actor)
    assert first.status_code == 202, first.text
    assert run_one(r.factory, r.settings)
    replay = r.request("POST", path, {}, revision=c["revision"], key=key, subject=actor)
    assert replay.status_code == 200, replay.text
    assert replay.json()["operation_id"] == first.json()["operation_id"]


def test_async_file_commands_replay_the_final_200_receipt(runtime):
    async_file_replays(runtime)


def test_native_async_file_commands_replay_the_final_200_receipt(postgres_runtime):
    async_file_replays(postgres_runtime)
