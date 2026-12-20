from uuid import uuid4

import pytest
from domain_fixtures import seed_document, subject
from sqlalchemy import select
from test_approvals import department, scope, submit
from test_document_permissions import roles
from test_domain_postgres import creator
from test_file_intake import activated, candidate, grant
from test_lifecycle_reviews import action, shared, unlist

from app.restart.models import Document, DocumentGrant, now

pytestmark = pytest.mark.acceptance("AUTH04", "API04", "INV03", "INV10", "WF05", "RD03")


def qualification(r, account, department_id, *, company=True):
    return roles(
        r,
        account,
        [
            *(
                [{"role": "company_knowledge_admin", "scope_kind": "company", "scope_id": None}]
                if company
                else []
            ),
            {
                "role": "department_knowledge_admin",
                "scope_kind": "department",
                "scope_id": department_id,
            },
        ],
    )


def listing(r, account, query="", path="documents"):
    return r.request(
        "GET", f"/api/v1/{path}{'?' + query if query else ''}", subject=subject(r, account)
    )


def ids(response):
    assert response.status_code == 200, response.text
    return {item["id"] for item in response.json()["items"]}


def test_current_scope_options_keep_compatible_roles_without_a_directory(runtime):
    r = runtime
    create = creator(r)
    admin, customer = create("manager"), create("customer", "customer")
    a, b = department(r, "可管理部门"), department(r, "无管理资格部门")
    admin = qualification(r, admin, a["id"])
    me = r.request("GET", "/api/v1/me", subject=subject(r, admin)).json()
    assert {item["key"] for item in me["work_scopes"]} == {
        "all",
        "mine",
        "company",
        "department:" + a["id"],
    }
    assert b["id"] not in str(me["work_scopes"])
    assert r.request("GET", "/api/v1/me", subject=subject(r, customer)).json()["work_scopes"] == []
    r.request(
        "POST",
        f"/api/v1/admin/departments/{a['id']}/status-events",
        {"action": "deactivate"},
        revision=a["revision"],
    )
    current = r.request("GET", "/api/v1/me", subject=subject(r, admin)).json()
    assert {item["key"] for item in current["work_scopes"]} == {"all", "mine", "company"}


def test_document_scope_filters_preserve_union_and_exclude_other_private_rows(runtime):
    r = runtime
    create = creator(r)
    owner, manager = create("owner"), create("manager")
    a, b = department(r, "部门 A"), department(r, "部门 B")
    manager = qualification(r, manager, a["id"])
    own = seed_document(r, manager["id"])
    private = seed_document(r, owner["id"])
    company = seed_document(r, owner["id"], scopes=[("company", None)])
    dept = seed_document(r, owner["id"], scopes=[("department", a["id"])])
    cross = seed_document(r, owner["id"], scopes=[("department", a["id"]), ("department", b["id"])])
    foreign = seed_document(r, owner["id"], scopes=[("department", b["id"])])
    assert ids(listing(r, manager)) == {own["id"], company["id"], dept["id"], cross["id"]}
    assert ids(listing(r, manager, "work_scope=company")) == {company["id"], cross["id"]}
    assert ids(listing(r, manager, f"work_scope=department&department_id={a['id']}")) == {
        dept["id"],
        cross["id"],
    }
    assert ids(listing(r, manager, "work_scope=mine")) == {own["id"]}
    assert {private["id"], foreign["id"]}.isdisjoint(ids(listing(r, manager)))


def test_scope_authority_and_cursor_are_checked_before_pagination(runtime):
    r = runtime
    create = creator(r)
    owner, manager, ordinary = create("owner"), create("manager"), create("ordinary")
    a = department(r, "部门 A")
    manager = qualification(r, manager, a["id"])
    for _ in range(2):
        seed_document(r, owner["id"], scopes=[("company", None)])
    first = listing(r, manager, "work_scope=company&limit=1").json()
    assert first["has_more"] and first["next_cursor"]
    from urllib.parse import quote

    cursor = quote(first["next_cursor"], safe="")
    changed = listing(r, manager, "work_scope=mine&limit=1&cursor=" + cursor)
    assert changed.status_code == 409
    for query in ["work_scope=company", f"work_scope=department&department_id={a['id']}"]:
        assert listing(r, ordinary, query).status_code == 403
    assert listing(r, ordinary, "work_scope=department").status_code == 400
    assert listing(r, ordinary, f"work_scope=all&department_id={a['id']}").status_code == 400
    manager = qualification(r, manager, a["id"], company=False)
    assert listing(r, manager, "work_scope=company&limit=1&cursor=" + cursor).status_code == 403


def test_review_scopes_filter_current_target_responsibility_and_submitted_requests(runtime):
    r = runtime
    create = creator(r)
    owner, manager = create("owner"), create("manager")
    a = department(r, "部门 A")
    manager = qualification(r, manager, a["id"])
    to_company = seed_document(r, owner["id"], scopes=[("department", a["id"])])
    to_dept = seed_document(r, owner["id"], scopes=[("company", None)])
    first = submit(r, owner, to_company, [scope("company")])
    second = submit(r, owner, to_dept, [scope("department", a["id"])])

    def queue(who, query):
        return listing(r, who, query, "approval-requests")

    assert ids(queue(manager, "work_scope=all")) == {first["id"], second["id"]}
    assert ids(queue(manager, "work_scope=company")) == {first["id"]}
    assert ids(queue(manager, f"work_scope=department&department_id={a['id']}")) == {second["id"]}
    assert ids(queue(owner, "work_scope=mine&mode=submitted")) == {first["id"], second["id"]}
    manager = qualification(r, manager, a["id"], company=False)
    assert queue(manager, "work_scope=company").status_code == 403
    assert ids(queue(manager, "work_scope=all")) == {second["id"]}


def test_restore_queue_scope_uses_unlisting_responsibility(runtime):
    r = runtime
    create = creator(r)
    owner, manager = create("owner"), create("manager")
    a = department(r, "部门 A")
    manager = qualification(r, manager, a["id"])
    doc, _ = shared(r, owner, manager, a)
    unlist(r, owner, manager, doc)
    req = action(r, owner, doc, "restore", [scope("department", a["id"])])
    assert ids(
        listing(r, manager, f"work_scope=department&department_id={a['id']}", "approval-requests")
    ) == {req["id"]}
    assert not ids(listing(r, manager, "work_scope=company", "approval-requests"))


def test_public_customer_and_employee_content_recheck_after_unlisting(runtime):
    r = runtime
    create = creator(r)
    owner, customer, reader = create("owner"), create("customer", "customer"), create("reader")
    c = candidate(r, owner, activated(r, owner))
    doc_id = c["document_id"]
    with r.factory.begin() as db:
        doc = db.get(Document, doc_id)
        doc.first_shared_at = now()
        for kind in ("public", "company"):
            db.add(
                DocumentGrant(
                    document_id=doc_id,
                    target_kind=kind,
                    state="active",
                    activation_request_id=str(uuid4()),
                )
            )
    r.client.post("/api/v1/public/sessions")
    public = r.client.get(f"/api/v1/public/documents/{doc_id}")
    assert public.status_code == 200
    assert set(public.json()) == {"id", "title", "current_version_id", "media_type"}
    for account in (customer, reader):
        view = listing(r, account, path=f"documents/{doc_id}").json()
        assert view["allowed_actions"] == ["view", "download"]
        assert view["maintainer_id"] is None and view["scope_states"] == []
    grants = [grant(r, account, c) for account in (customer, reader)]
    public_access = r.client.post(
        "/api/v1/public/document-content-grants",
        json={"document_id": doc_id, "version_id": c["version_id"], "purpose": "download"},
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert public_access.status_code == 201, public_access.text
    for response in grants:
        assert response.status_code == 201, response.text
    with r.factory.begin() as db:
        doc = db.get(Document, doc_id)
        doc.lifecycle, doc.revision, doc.authorization_revision = (
            "unlisted",
            doc.revision + 1,
            doc.authorization_revision + 1,
        )
        for authorization in db.scalars(
            select(DocumentGrant).where(DocumentGrant.document_id == doc_id)
        ):
            authorization.state = "suspended_unlisted"
    assert r.client.get(public_access.json()["content_url"]).status_code == 404
    for account, response in zip((customer, reader), grants, strict=True):
        assert (
            r.request(
                "GET", response.json()["content_url"], subject=subject(r, account)
            ).status_code
            == 404
        )
        assert listing(r, account, path=f"documents/{doc_id}").status_code == 404
    assert r.client.get(f"/api/v1/public/documents/{doc_id}").status_code == 404


def test_generated_contract_reports_only_implemented_entry_points(runtime):
    r = runtime
    capabilities = r.request("GET", "/api/v1/capabilities").json()
    assert capabilities["implemented_stage"] == "B-00-E"
    schema = r.app.openapi()
    for path in ("/api/v1/documents", "/api/v1/approval-requests"):
        parameters = {p["name"] for p in schema["paths"][path]["get"]["parameters"]}
        assert {"work_scope", "department_id", "cursor", "limit"} <= parameters
    for suffix in ("versions", "review-notices", "maintenance-candidates"):
        path = "/api/v1/documents/{document_id}/" + suffix
        parameters = {p["name"] for p in schema["paths"][path]["get"]["parameters"]}
        assert "work_scope" not in parameters and "department_id" not in parameters
    assert {
        "/api/v1/knowledge/search",
        "/api/v1/knowledge/chat-runs",
        "/api/v1/public/knowledge/search",
        "/api/v1/public/knowledge/chat-runs",
    } <= schema["paths"].keys()
    assert not any("/agents" in path for path in schema["paths"])
