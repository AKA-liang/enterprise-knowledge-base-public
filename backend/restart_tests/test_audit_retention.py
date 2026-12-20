import json
from datetime import timedelta
from uuid import uuid4

import pytest
from domain_fixtures import add_version, seed_document, subject
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from test_document_permissions import roles
from test_domain_postgres import creator

from app.restart import retention
from app.restart.models import (
    AuditEvent,
    Document,
    DocumentGrant,
    IndexGeneration,
    Installation,
    OutboxEvent,
    SecurityCleanup,
    SecurityEvent,
    SecurityLogViewGrant,
    SecurityRetentionPolicy,
    now,
)

pytestmark = pytest.mark.acceptance(
    "L01", "L02", "L03", "L04", "L06", "L07", "OPS02", "OPS03", "OPS04", "INV03", "INV10", "API02"
)
policy_path = "/api/v1/admin/retention-policies/visitor-security"


def get(r, path, actor=None):
    return r.request("GET", path, subject=subject(r, actor) if actor else "fixture-admin")


def system_admin(r, account):
    return roles(r, account, [{"role": "system_admin", "scope_kind": "company", "scope_id": None}])


def extra_grant(r, user_id=None, enabled=True, *, key=None, revision=None):
    user_id = user_id or r.admin_id
    path = f"/api/v1/admin/security-log-view-grants/{user_id}"
    if revision is None:
        revision = get(r, path).json()["revision"]
    return r.request("PUT", path, {"enabled": enabled}, revision=revision, key=key)


def security_row(r, *, age=0, ip="198.51.100.42", at=None):
    with r.factory.begin() as db:
        row = SecurityEvent(
            ip_address=ip,
            request_id=str(uuid4()),
            action="http.get",
            resource_ref="/api/v1/public/documents/{document_id}",
            result="success",
            http_status=200,
            created_at=at or now() - timedelta(days=age),
        )
        db.add(row)
        db.flush()
        return row.id


def business_row(r, doc, *, scopes=None, action="document.test", actor_id=None):
    with r.factory.begin() as db:
        row = AuditEvent(
            actor_kind="employee",
            actor_user_id=actor_id,
            action=action,
            resource_ref="/api/v1/documents/{document_id}",
            target_id=doc["id"],
            request_id=str(uuid4()),
            result="applied",
        )
        if scopes is not None:
            row.subjects = [
                {
                    "document_id": doc["id"],
                    "version_id": doc["version_id"],
                    "scopes": scopes,
                    "changes": {},
                }
            ]
            row.category = "document"
        db.add(row)
        db.flush()
        return row.id


def test_no_general_log_right_and_denial_is_one_body_free_event(runtime):
    r = runtime
    accounts = [creator(r)("ordinary"), creator(r)("customer", "customer")]
    for actor in accounts:
        for path in (
            "/api/v1/governance-events",
            "/api/v1/admin/operations-audit",
            "/api/v1/security-events",
        ):
            response = get(r, path + "?limit=1&actor_id=" + r.admin_id, actor)
            assert response.status_code == 403, response.text
            assert "total" not in response.json() and "items" not in response.json()
            with r.factory() as db:
                rows = list(
                    db.scalars(
                        select(AuditEvent).where(
                            AuditEvent.request_id == response.headers["X-Request-ID"]
                        )
                    )
                )
                assert len(rows) == 1 and rows[0].action == "audit.query_denied"
                assert rows[0].safe_details["returned_count"] == 0
                assert "actor_id" not in json.dumps(rows[0].safe_details)
    response = r.client.get("/api/v1/security-events?ip_address=198.51.100.42")
    assert response.status_code == 401
    assert "198.51.100.42" not in response.text


def test_department_full_chain_foreign_summary_and_filter_before_count(runtime):
    r = runtime
    owner, admin = creator(r)("owner"), creator(r)("department-admin")
    a = r.request("POST", "/api/v1/admin/departments", {"name": "A"}).json()["resource"]
    b = r.request("POST", "/api/v1/admin/departments", {"name": "B"}).json()["resource"]
    admin = roles(
        r,
        admin,
        [{"role": "department_knowledge_admin", "scope_kind": "department", "scope_id": a["id"]}],
    )
    doc = seed_document(r, owner["id"], scopes=[("department", a["id"]), ("department", b["id"])])
    own = business_row(r, doc, scopes=[{"kind": "department", "id": a["id"]}], actor_id=owner["id"])
    foreign = business_row(
        r, doc, scopes=[{"kind": "department", "id": b["id"]}], actor_id=owner["id"]
    )
    result = get(r, f"/api/v1/documents/{doc['id']}/events", admin)
    assert result.status_code == 200, result.text
    by_id = {v["event_id"]: v for v in result.json()["items"]}
    assert by_id[own]["scopes"][0]["id"] == a["id"]
    summary = by_id[foreign]
    assert (
        summary["summary_only"] and summary["actor_id"] is None and summary["resource_id"] is None
    )
    assert not summary["scopes"] and not summary["details"]
    assert b["id"] not in json.dumps(summary)
    gov = get(r, "/api/v1/governance-events?limit=1", admin).json()
    assert gov["total"] == 1 and gov["items"][0]["event_id"] == own and not gov["has_more"]
    hidden = get(r, f"/api/v1/documents/{doc['id']}/events?department_id={b['id']}", admin).json()
    assert hidden["total"] == 0
    assert get(r, f"/api/v1/governance-events?department_id={b['id']}", admin).json()["total"] == 0


def test_current_maintenance_trace_does_not_grant_historical_original(runtime):
    r = runtime
    owner, maint = creator(r)("owner"), creator(r)("maintainer")
    doc = seed_document(r, owner["id"], scopes=[("company", None)], maintainer=maint["id"])
    business_row(r, doc)
    with r.factory.begin() as db:
        current = db.get(Document, doc["id"])
        old_id = current.current_version_id
        version = add_version(db, current, owner["id"], 2, "new")
        current.current_version_id = version.id
        current.current_generation_id = db.scalar(
            select(IndexGeneration.id).where(IndexGeneration.version_id == version.id)
        )
    assert get(r, f"/api/v1/documents/{doc['id']}/events", maint).json()["total"] == 1
    versions = get(r, f"/api/v1/documents/{doc['id']}/versions", maint).json()
    assert old_id not in json.dumps(versions)
    with r.factory.begin() as db:
        db.get(Document, doc["id"]).maintainer_id = owner["id"]
        db.get(Installation, 1).revision += 1
    assert get(r, f"/api/v1/documents/{doc['id']}/events", maint).status_code == 404
    assert get(r, f"/api/v1/documents/{doc['id']}/events", owner).status_code == 200


def test_combined_roles_union_and_current_revocation(runtime):
    r = runtime
    owner, reviewer = creator(r)("owner"), creator(r)("combined")
    dep = r.request("POST", "/api/v1/admin/departments", {"name": "A"}).json()["resource"]
    dept_role = {
        "role": "department_knowledge_admin",
        "scope_kind": "department",
        "scope_id": dep["id"],
    }
    reviewer = roles(
        r,
        reviewer,
        [dept_role, {"role": "company_knowledge_admin", "scope_kind": "company", "scope_id": None}],
    )
    private = seed_document(r, owner["id"])
    company = seed_document(r, owner["id"], scopes=[("company", None)])
    department = seed_document(r, owner["id"], scopes=[("department", dep["id"])])
    for doc in (private, company, department):
        business_row(r, doc)
    response = get(r, "/api/v1/governance-events?limit=1", reviewer).json()
    assert response["total"] == 2
    cursor = response["next_cursor"]
    reviewer = roles(r, reviewer, [dept_role])
    assert get(r, f"/api/v1/governance-events?limit=1&cursor={cursor}", reviewer).status_code == 409
    result = get(r, "/api/v1/governance-events", reviewer).json()
    assert result["total"] == 1 and result["items"][0]["document_id"] == department["id"]
    assert get(r, f"/api/v1/documents/{company['id']}/events", reviewer).status_code == 404
    with r.factory.begin() as db:
        db.get(Document, department["id"]).lifecycle = "unlisted"
        # A general unlisting retains paused department responsibility.
        for row in db.scalars(
            select(DocumentGrant).where(DocumentGrant.document_id == department["id"])
        ):
            row.state = "suspended_unlisted"
    assert get(r, f"/api/v1/documents/{department['id']}/events", reviewer).status_code == 200


def test_system_ops_no_private_titles_content_paths_or_document_history(runtime):
    r = runtime
    owner = creator(r)("owner", email="private@example.com")
    doc = seed_document(r, owner["id"], title="PRIVATE TITLE")
    business_row(r, doc)
    response = get(r, "/api/v1/admin/operations-audit")
    assert response.status_code == 200, response.text
    assert all(v["document_id"] is None for v in response.json()["items"])
    assert not any(
        value in response.text
        for value in ("PRIVATE TITLE", "private@example.com", doc["id"], "fixture/")
    )
    assert get(r, f"/api/v1/documents/{doc['id']}/events").status_code == 404


def test_self_grant_is_explicit_idempotent_and_revocable(runtime):
    r = runtime
    assert get(r, "/api/v1/security-events").status_code == 403
    key = str(uuid4())
    first = extra_grant(r, key=key, revision=0)
    assert first.status_code == 200, first.text
    assert first.json()["result_ref"] == {"kind": "security_log_view_grant", "id": r.admin_id}
    assert first.json()["grant"]["effective"]
    replay = extra_grant(r, key=key, revision=0)
    assert replay.json()["operation_id"] == first.json()["operation_id"]
    assert get(r, "/api/v1/me").json()["capabilities"].count("security.events.read") == 1
    assert extra_grant(r, enabled=False, revision=0).status_code == 409
    assert extra_grant(r, enabled=False).status_code == 200
    assert get(r, "/api/v1/security-events").status_code == 403
    with r.factory() as db:
        rows = list(
            db.scalars(
                select(AuditEvent).where(AuditEvent.operation_id == first.json()["operation_id"])
            )
        )
        assert len(rows) == 1 and rows[0].safe_details == {"enabled": True}
        assert db.get(SecurityLogViewGrant, r.admin_id).granted_by == r.admin_id


def test_view_requires_current_system_role_and_retention_is_independent(runtime):
    r = runtime
    admin = system_admin(r, creator(r)("other-admin"))
    assert extra_grant(r, admin["id"]).status_code == 200
    security_row(r)
    assert get(r, "/api/v1/security-events", admin).status_code == 200
    admin = roles(r, admin, [])
    assert get(r, "/api/v1/security-events", admin).status_code == 403
    assert extra_grant(r, admin["id"]).status_code == 409
    assert extra_grant(r, admin["id"], enabled=False).status_code == 200
    result = r.request("PUT", policy_path, {"days": 14}, revision=1)
    assert result.status_code == 200, result.text
    assert result.json()["policy"]["days"] == 14
    assert "198.51.100.42" not in result.text
    assert get(r, "/api/v1/security-events").status_code == 403


def test_security_peer_ip_minimal_metadata_and_one_access_event(runtime):
    r = runtime
    with TestClient(r.app, raise_server_exceptions=False, client=("2001:db8::42", 32100)) as client:
        response = client.post(
            "/api/v1/public/sessions?question=SECRET_QUESTION",
            headers={"X-Forwarded-For": "192.0.2.99", "User-Agent": "SECRET_DEVICE"},
        )
        assert response.status_code == 201, response.text
        session_id = response.json()["session_id"]
        assert (
            client.get(f"/api/v1/public/documents/{uuid4()}?question=SECRET_BODY").status_code
            == 404
        )
    assert extra_grant(r).status_code == 200
    response = get(r, "/api/v1/security-events?ip_address=2001:db8::42&limit=1")
    assert response.status_code == 200, response.text
    assert response.json()["total"] == 2 and response.json()["has_more"]
    assert response.json()["items"][0]["ip_address"] == "2001:db8::42"
    assert response.json()["items"][0]["visitor_session_id"] == session_id
    with r.factory() as db:
        events = list(db.scalars(select(AuditEvent)))
        same = [e for e in events if e.request_id == response.headers["X-Request-ID"]]
        assert len(same) == 1 and same[0].safe_details["returned_count"] == 1
        serialized = json.dumps(
            [
                {
                    "action": e.action,
                    "details": e.safe_details,
                    "subjects": e.subjects,
                    "resource": e.resource_ref,
                }
                for e in events
            ]
        )
        outbox = json.dumps([e.payload for e in db.scalars(select(OutboxEvent))])
        assert not any(
            text in serialized + outbox
            for text in (
                "2001:db8",
                "192.0.2.99",
                "SECRET_QUESTION",
                "SECRET_BODY",
                "SECRET_DEVICE",
            )
        )
    cursor = response.json()["next_cursor"]
    next_page = get(r, f"/api/v1/security-events?ip_address=2001:db8::42&limit=1&cursor={cursor}")
    assert next_page.status_code == 200 and next_page.json()["total"] == 2
    assert get(r, f"/api/v1/security-events?limit=1&cursor={cursor}").status_code == 409


def test_retention_uses_original_time_and_does_not_resurrect_or_delete_business(runtime):
    r = runtime
    old = security_row(r, age=20)
    recent = security_row(r, age=2)
    with r.factory() as db:
        permanent_ids = set(db.scalars(select(AuditEvent.id)))
    first = r.request("PUT", policy_path, {"days": 7}, revision=1)
    assert first.status_code == 200, first.text
    assert first.json()["result_ref"] == {
        "kind": "security_cleanup",
        "id": first.json()["cleanup"]["id"],
    }
    assert (
        first.json()["cleanup"]["state"] == "complete"
        and first.json()["cleanup"]["deleted_count"] == 1
    )
    assert r.request("PUT", policy_path, {"days": 90}, revision=2).status_code == 200
    with r.factory() as db:
        assert db.get(SecurityEvent, old) is None and db.get(SecurityEvent, recent)
        assert permanent_ids <= set(db.scalars(select(AuditEvent.id)))
    for days in (0, -1, True, "7", 1.1, 2147483648):
        assert r.request("PUT", policy_path, {"days": days}, revision=3).status_code == 400
    huge = r.request("PUT", policy_path, {"days": 2147483647}, revision=3)
    assert huge.status_code == 200, huge.text


def test_cleanup_failure_receipt_retry_rechecks_extended_policy(runtime):
    r = runtime
    old = security_row(r, age=20)
    fail = [True]

    def injected(_conn, _cursor, statement, *_):
        if fail[0] and statement.startswith("DELETE FROM visitor_security_events"):
            fail[0] = False
            raise SQLAlchemyError("SECRET_FAILURE_IP_198.51.100.42")

    event.listen(r.engine, "before_cursor_execute", injected)
    try:
        result = r.request("PUT", policy_path, {"days": 7}, revision=1)
    finally:
        event.remove(r.engine, "before_cursor_execute", injected)
    assert result.status_code == 200, result.text
    job = result.json()["cleanup"]
    assert job["state"] == "retry" and job["safe_error"] == "SECURITY_CLEANUP_FAILED"
    assert "SECRET_FAILURE" not in result.text
    assert extra_grant(r).status_code == 200
    assert get(r, "/api/v1/security-events").json()["total"] == 0
    assert r.request("PUT", policy_path, {"days": 90}, revision=2).status_code == 200
    retried = r.request("POST", f"/api/v1/admin/security-cleanups/{job['id']}/retry", {})
    assert retried.status_code == 200, retried.text
    assert retried.json()["cleanup"]["deleted_count"] == 0
    assert retried.json()["cleanup"]["policy_revision"] == 3
    with r.factory() as db:
        assert db.get(SecurityEvent, old) is not None


def test_cleanup_delete_and_receipt_roll_back_together(runtime):
    r = runtime
    old = security_row(r, age=40)
    fail = [True]

    def injected(db, *_):
        if fail[0] and any(
            isinstance(v, AuditEvent) and v.action == "security_cleanup.complete" for v in db.new
        ):
            fail[0] = False
            raise SQLAlchemyError("receipt down")

    event.listen(Session, "before_flush", injected)
    try:
        response = r.request("POST", policy_path + "/cleanup", {})
    finally:
        event.remove(Session, "before_flush", injected)
    assert response.status_code == 200, response.text
    cleanup = response.json()["cleanup"]
    assert cleanup["state"] == "retry" and cleanup["deleted_count"] == 0
    with r.factory() as db:
        assert db.get(SecurityEvent, old)
    assert retention.run_one(r.factory)
    with r.factory() as db:
        assert db.get(SecurityEvent, old) is None
        assert db.get(SecurityCleanup, cleanup["id"]).attempt == 2


def test_expiry_worker_default_boundary_and_cleanup_authorization(runtime):
    r = runtime
    at = now()
    cutoff = retention.cutoff_for(30, at)
    expired = security_row(r, at=cutoff)
    recent = security_row(r, age=1)
    ordinary = creator(r)("ordinary")
    assert (
        r.request("POST", policy_path + "/cleanup", {}, subject=subject(r, ordinary)).status_code
        == 403
    )
    with r.factory() as db:
        assert db.get(SecurityEvent, expired)
    assert retention.run_one(r.factory)
    with r.factory() as db:
        assert db.get(SecurityEvent, expired) is None and db.get(SecurityEvent, recent)
        assert db.scalar(select(func.count()).select_from(SecurityRetentionPolicy)) == 1
    assert not retention.run_one(r.factory)


def test_cursor_bound_to_actor_filters_and_policy(runtime):
    r = runtime
    security_row(r)
    security_row(r, ip="192.0.2.1")
    assert extra_grant(r).status_code == 200
    first = get(r, "/api/v1/security-events?limit=1").json()
    cursor = first["next_cursor"]
    assert cursor
    other = system_admin(r, creator(r)("other"))
    assert extra_grant(r, other["id"]).status_code == 200
    assert get(r, f"/api/v1/security-events?limit=1&cursor={cursor}", other).status_code == 409
    assert get(r, "/api/v1/security-events?cursor=invalid").status_code == 400
    fresh = get(r, "/api/v1/security-events?limit=1").json()["next_cursor"]
    assert r.request("PUT", policy_path, {"days": 29}, revision=1).status_code == 200
    assert get(r, f"/api/v1/security-events?limit=1&cursor={fresh}").status_code == 409


def test_event_scope_facts_remain_historical_after_live_grant_changes(runtime):
    r = runtime
    owner = creator(r)("owner")
    doc = seed_document(r, owner["id"], scopes=[("company", None)])
    identity = business_row(r, doc)
    with r.factory.begin() as db:
        for g in db.scalars(select(DocumentGrant).where(DocumentGrant.document_id == doc["id"])):
            g.state = "revoked"
        db.add(
            DocumentGrant(
                document_id=doc["id"],
                target_kind="public",
                state="active",
                activation_request_id=str(uuid4()),
            )
        )
    response = get(r, f"/api/v1/documents/{doc['id']}/events", owner)
    assert response.status_code == 200, response.text
    row = next(v for v in response.json()["items"] if v["event_id"] == identity)
    assert row["scopes"] == [{"kind": "company", "id": None}]


def test_intake_review_and_unlisting_events_join_the_same_chain(runtime):
    from test_lifecycle_reviews import cross_scope, unlist

    r = runtime
    owner, da, _, company, a, b, doc, _ = cross_scope(r)
    unlist(r, owner, company, doc)
    result = get(r, f"/api/v1/documents/{doc['id']}/events", owner)
    assert result.status_code == 200, result.text
    actions = {row["action"] for row in result.json()["items"]}
    assert {
        "file.upload",
        "file.complete",
        "approval.submit",
        "approval.decide",
        "document.unlisted.applied",
    } <= actions
    department = get(r, f"/api/v1/documents/{doc['id']}/events", da)
    assert department.status_code == 200, department.text
    assert b["id"] not in department.text
    assert any(row["summary_only"] for row in department.json()["items"])
    assert any(s["id"] == a["id"] for row in department.json()["items"] for s in row["scopes"])


def test_department_disable_and_personal_purge_category_never_expand_queries(runtime):
    from app.restart.models import Department

    r = runtime
    owner, reviewer = creator(r)("owner"), creator(r)("reviewer")
    dep = r.request("POST", "/api/v1/admin/departments", {"name": "A"}).json()["resource"]
    reviewer = roles(
        r,
        reviewer,
        [{"role": "department_knowledge_admin", "scope_kind": "department", "scope_id": dep["id"]}],
    )
    doc = seed_document(r, owner["id"], scopes=[("department", dep["id"])])
    business_row(r, doc)
    with r.factory.begin() as db:
        db.add(
            AuditEvent(
                actor_kind="system",
                action="personal_purge.test",
                resource_ref="purge",
                target_id=doc["id"],
                request_id=str(uuid4()),
                result="complete",
                category="personal_purge",
                subjects=[{"document_id": doc["id"], "scopes": [], "version_id": None}],
            )
        )
    assert get(r, f"/api/v1/documents/{doc['id']}/events", owner).json()["total"] == 1
    assert "personal_purge" not in get(r, "/api/v1/admin/operations-audit").text
    with r.factory.begin() as db:
        db.get(Department, dep["id"]).status = "inactive"
        db.get(Installation, 1).revision += 1
    assert get(r, "/api/v1/governance-events", reviewer).status_code == 403
    assert get(r, f"/api/v1/documents/{doc['id']}/events", reviewer).status_code == 404
