import json
from uuid import uuid4

import pytest
from business_fixtures import (
    document_event,
    drain,
    event,
    fields,
    grants,
    ingest,
    object_view,
    provision,
    send,
)
from domain_fixtures import subject
from knowledge_fixtures import GroundedModel, ask
from sqlalchemy import inspect, select
from test_domain_postgres import creator
from test_knowledge import read_run

from app.restart import chat_worker
from app.restart.models import AuditEvent, Document, Installation, now
from app.restart.source_models import BusinessType, SourceSyncRun

pytestmark = pytest.mark.acceptance(
    "SRC01",
    "SRC02",
    "SRC03",
    "SRC04",
    "SRC06",
    "BIZ01",
    "BIZ02",
    "BIZ03",
    "BIZ04",
    "BIZ05",
    "BIZ06",
    "QA01",
    "QA02",
    "API01",
    "API03",
    "INV03",
)


@pytest.fixture(params=["runtime", "postgres_runtime"])
def kruntime(request):
    return request.getfixturevalue(request.param)


def query(r, user, **payload):
    return r.request("POST", "/api/v1/business/record-queries", payload, subject=subject(r, user))


def test_source_dedup_conflict_order_delete_restore_and_current_grants(kruntime):
    r = kruntime
    connection = provision(r)
    reader = creator(r)("reader")
    obj = ingest(r, connection)
    assert query(r, reader).json()["items"] == []
    assert query(r, reader, object_ids=[obj]).status_code == 404
    grants(r, obj, [{"kind": "company"}, {"kind": "employee", "id": reader["id"]}])
    record = query(r, reader).json()["items"][0]
    assert record["allowed_fields"]["progress"] == 42
    resolved = r.request(
        "POST",
        f"/api/v1/business/references/{record['record_ref']}/resolve",
        {},
        subject=subject(r, reader),
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json() == record
    original = send(r, event(connection))
    assert original.status_code == 202 and original.json()["state"] == "effective"
    conflict = send(r, event(connection, raw_fields={"owner": "覆盖者"}))
    assert (
        conflict.status_code == 409
        and conflict.json()["error"]["code"] == "SOURCE_VERSION_CONFLICT"
    )
    old = send(r, event(connection, version="old", sequence=0))
    unknown = send(r, event(connection, version="hash-only", ordering_evidence=None))
    drain(r)
    assert (
        r.request("GET", f"/api/v1/source-sync-runs/{old.json()['sync_run_id']}").json()["state"]
        == "superseded"
    )
    assert (
        r.request("GET", f"/api/v1/source-sync-runs/{unknown.json()['sync_run_id']}").json()[
            "state"
        ]
        == "ambiguous_order"
    )
    assert (
        send(
            r, event(connection, version="deleted", sequence=2, state="deleted", raw_fields=None)
        ).status_code
        == 202
    )
    drain(r)
    assert query(r, reader).json()["items"] == []
    assert (
        r.request(
            "POST",
            f"/api/v1/business/references/{record['record_ref']}/resolve",
            {},
            subject=subject(r, reader),
        ).status_code
        == 404
    )
    grants(r, obj, [{"kind": "employee", "id": reader["id"]}])
    send(r, event(connection, version="restored", sequence=3, raw_fields={"owner": "新负责人"}))
    drain(r)
    current = object_view(r, obj)
    assert current["query_state"] == "pending_restore"
    response = r.request(
        "POST",
        f"/api/v1/business/objects/{obj}/query-restorations",
        {},
        revision=current["revision"],
    )
    assert response.status_code == 200, response.text
    assert query(r, reader).json()["items"][0]["allowed_fields"] == {"owner": "新负责人"}
    assert len(r.request("GET", "/api/v1/source-connections").json()["items"]) == 1
    assert r.request("GET", "/api/v1/source-sync-runs").status_code == 200
    assert r.request("GET", "/api/v1/business/object-types").status_code == 200
    if r.engine.dialect.name == "postgresql":
        assert inspect(r.engine).get_table_names(schema=r.engine.restart_business_schema)
        assert "objects" not in inspect(r.engine).get_table_names()


def test_customer_projection_filter_sort_and_history_changes_fail_closed(kruntime):
    r = kruntime
    connection = provision(r)
    customer = creator(r)("customer", kind="customer")
    obj = ingest(r, connection)
    grants(r, obj, [{"kind": "customer_account", "id": customer["id"]}])
    denied = query(r, customer)
    assert (
        denied.status_code == 403
        and denied.json()["error"]["code"] == "CUSTOMER_FIELDS_UNAVAILABLE"
    )
    fields(r, ["name", "owner", "progress", "source_name"])
    result = query(r, customer)
    assert result.status_code == 200, result.text
    assert "INTERNAL" not in result.text and "P-001" not in result.text
    assert result.json()["items"][0]["allowed_provenance"] == {"source_name": "测试项目来源"}
    for bad in [
        {"filters": [{"field": "private_note", "op": "contains", "value": "INTERNAL"}]},
        {"sort": {"field": "private_note"}},
        {"sql": "select *"},
        {"aggregate": "count"},
    ]:
        assert query(r, customer, **bad).status_code == 400
    assert (
        query(r, customer, field_codes=["private_note"]).json()["items"][0]["allowed_fields"] == {}
    )
    created = ask(r, customer, scope="business", question="青松项目负责人是谁？").json()
    model = GroundedModel()
    chat_worker.run_one(r.factory, r.settings, adapter=model)
    answer = read_run(r, customer, created)
    assert answer["status"] == "completed" and answer["citations"][0]["source_kind"] == "business"
    assert "INTERNAL" not in json.dumps(model.evidence, ensure_ascii=False)
    fields(r, ["name"])
    answer = read_run(r, customer, created)
    assert answer["citations"][0]["visibility"] == "restricted"
    assert all(s["text"] is None for s in answer["segments"])


@pytest.mark.parametrize("barrier", ["before_send", "after_result"])
def test_business_model_rechecks_fields_grants_and_external_policy(kruntime, barrier):
    r = kruntime
    connection = provision(r)
    customer = creator(r)("customer", kind="customer")
    obj = ingest(r, connection)
    grants(r, obj, [{"kind": "customer_account", "id": customer["id"]}])
    fields(r, ["owner", "name"])
    created = ask(r, customer, scope="business", question="青松项目负责人是谁？").json()
    model = GroundedModel()
    chat_worker.run_one(
        r.factory, r.settings, adapter=model, **{barrier: lambda: fields(r, ["name"])}
    )
    result = read_run(r, customer, created)
    assert result["status"] == "context_changed" and not result["segments"]
    assert model.calls == (0 if barrier == "before_send" else 1)
    current = object_view(r, obj)
    changed = r.request(
        "PATCH",
        f"/api/v1/business/objects/{obj}/processing-policy",
        {"external_processing_forbidden": True},
        revision=current["revision"],
    )
    assert changed.status_code == 200, changed.text
    assert query(r, customer).status_code == 200
    forbidden = ask(r, customer, scope="business")
    assert (
        forbidden.status_code == 403
        and forbidden.json()["error"]["code"] == "EXTERNAL_PROCESSING_FORBIDDEN"
    )


def test_source_document_pipeline_and_failure_preserves_current_version(kruntime):
    r = kruntime
    connection = provision(r)
    first = send(r, document_event(connection))
    assert first.status_code == 202, first.text
    drain(r)
    row = r.request("GET", f"/api/v1/source-sync-runs/{first.json()['sync_run_id']}").json()
    assert row["state"] == "effective", row
    original_version = row["version_id"]
    newer = send(
        r,
        document_event(
            connection, version="v2", sequence=2, text="青松项目制度：项目例会每周二召开。"
        ),
    )
    drain(r)
    second = r.request("GET", f"/api/v1/source-sync-runs/{newer.json()['sync_run_id']}").json()
    assert second["state"] == "effective" and second["version_id"] != original_version
    broken = send(r, document_event(connection, version="v3", sequence=3, text="\x00\x00\x00"))
    drain(r)
    with r.factory() as db:
        assert db.get(Document, row["document_id"]).current_version_id == second["version_id"]
        failed = db.get(SourceSyncRun, broken.json()["sync_run_id"])
        assert failed.state == "retry_wait"
        revision = failed.revision
    retry = r.request(
        "POST",
        f"/api/v1/source-sync-runs/{broken.json()['sync_run_id']}/retry",
        {},
        revision=revision,
    )
    assert retry.status_code == 200, retry.text
    assert (
        send(r, document_event(connection, version="del", sequence=4, state="deleted")).status_code
        == 202
    )
    drain(r)
    with r.factory() as db:
        assert db.get(Document, row["document_id"]).lifecycle == "unlisted"


def test_only_bound_connector_can_submit_and_admin_does_not_gain_record_access(kruntime):
    r = kruntime
    connection = provision(r)
    assert send(r, event(connection), token="wrong").status_code == 403
    obj = ingest(r, connection)
    assert r.request("POST", "/api/v1/business/record-queries", {}).json()["items"] == []
    reader = creator(r)("reader")
    for path in [
        "/api/v1/business/objects",
        "/api/v1/business/object-types",
        "/api/v1/source-connections",
        "/api/v1/source-sync-runs",
    ]:
        assert r.request("GET", path, subject=subject(r, reader)).status_code == 403
    with r.factory() as db:
        typ = db.scalar(select(BusinessType))
        assert (
            r.request(
                "GET",
                f"/api/v1/business/object-types/{typ.id}/customer-fields",
                subject=subject(r, reader),
            ).status_code
            == 403
        )
    for path, body, method in [
        (f"/api/v1/business/objects/{obj}/grants", {"targets": []}, "PUT"),
        (
            f"/api/v1/business/objects/{obj}/processing-policy",
            {"external_processing_forbidden": True},
            "PATCH",
        ),
        (f"/api/v1/business/objects/{obj}/query-restorations", {}, "POST"),
    ]:
        assert (
            r.request(method, path, body, revision=1, subject=subject(r, reader)).status_code == 403
        )
    with r.factory() as db:
        audit = [a.safe_details for a in db.scalars(select(AuditEvent))]
        assert "INTERNAL-ONLY" not in json.dumps(
            audit
        ) and "synthetic-connector-only-token" not in json.dumps(audit)


def test_public_source_ready_candidates_and_partial_document_restoration(kruntime):
    from test_approvals import decide, submit

    r = kruntime
    connection = provision(r)
    admin = {"id": r.admin_id}
    first = send(r, document_event(connection)).json()
    drain(r)
    one = r.request("GET", f"/api/v1/source-sync-runs/{first['sync_run_id']}").json()
    req = submit(
        r,
        admin,
        {"id": one["document_id"], "version_id": one["version_id"]},
        [{"kind": "company"}, {"kind": "public"}],
    )
    assert decide(r, admin, req, checked=True).status_code == 200

    def activation(sync):
        doc = r.request("GET", f"/api/v1/documents/{sync['document_id']}").json()
        return r.request(
            "POST",
            f"/api/v1/documents/{sync['document_id']}/approval-requests",
            {
                "action": "activate_version",
                "version_id": sync["version_id"],
                "candidate_id": sync["candidate_id"],
            },
            revision=doc["revision"],
        )

    v2 = send(
        r, document_event(connection, version="v2", sequence=2, text="青松项目制度：每周二例会。")
    )
    drain(r)
    two = r.request("GET", f"/api/v1/source-sync-runs/{v2.json()['sync_run_id']}").json()
    assert two["state"] == "pending_review" and two["ready_at"] and not two["effective_at"]
    hit = r.request("POST", "/api/v1/knowledge/search", {"query": "青松项目"}).json()["items"][0]
    assert hit["version_id"] == one["version_id"]
    assert hit["source_sync"]["latest_ready_pending_review"]
    assert hit["source_sync"]["last_effective_at"] != hit["source_sync"]["last_success_at"]
    review2 = activation(two)
    assert review2.status_code == 201, review2.text
    # A failed later input must not invalidate the already ready public candidate.
    send(r, document_event(connection, version="v3", sequence=3, text="\x00\x00"))
    drain(r)
    assert decide(r, admin, review2.json()["resource"], checked=True).status_code == 200
    v4 = send(
        r, document_event(connection, version="v4", sequence=4, text="青松项目制度：每周四例会。")
    )
    drain(r)
    four = r.request("GET", f"/api/v1/source-sync-runs/{v4.json()['sync_run_id']}").json()
    review4 = activation(four)
    assert review4.status_code == 201, review4.text
    send(r, document_event(connection, version="v5", sequence=5, text="青松项目制度：每周五例会。"))
    drain(r)
    assert decide(r, admin, review4.json()["resource"], checked=True).status_code == 409
    send(r, document_event(connection, version="deleted", sequence=6, state="deleted"))
    drain(r)
    restored = send(
        r,
        document_event(
            connection, version="restored", sequence=7, text="青松项目制度：恢复后周六例会。"
        ),
    )
    drain(r)
    recovered = r.request(
        "GET", f"/api/v1/source-sync-runs/{restored.json()['sync_run_id']}"
    ).json()
    assert recovered["state"] == "pending_restore"
    doc = r.request("GET", f"/api/v1/documents/{one['document_id']}").json()
    restore = r.request(
        "POST",
        f"/api/v1/documents/{one['document_id']}/approval-requests",
        {
            "action": "restore",
            "version_id": recovered["version_id"],
            "targets": [{"kind": "company"}],
        },
        revision=doc["revision"],
    )
    assert restore.status_code == 201, restore.text
    approval = decide(r, admin, restore.json()["resource"])
    assert approval.status_code == 200, approval.text
    doc = r.request("GET", f"/api/v1/documents/{one['document_id']}").json()
    assert doc["current_version_id"] == recovered["version_id"]
    assert next(g for g in doc["scope_states"] if g["kind"] == "company")["state"] == "active"
    assert (
        next(g for g in doc["scope_states"] if g["kind"] == "public")["state"]
        == "suspended_unlisted"
    )


def test_object_union_direct_department_and_customer_unit_changes(kruntime):
    from domain_fixtures import join_unit, new_unit
    from test_approvals import department

    from app.restart.models import Membership

    r = kruntime
    connection = provision(r)
    create = creator(r)
    reader, customer = create("reader"), create("customer", kind="customer")
    obj = ingest(r, connection)
    dep = department(r, "直接部门")
    child = r.request(
        "POST", "/api/v1/admin/departments", {"name": "下级部门", "parent_id": dep["id"]}
    ).json()["resource"]
    with r.factory.begin() as db:
        db.add(Membership(user_id=reader["id"], department_id=child["id"]))
        db.get(Installation, 1).revision += 1
    grants(r, obj, [{"kind": "department", "id": dep["id"]}])
    assert query(r, reader).json()["items"] == []
    grants(
        r, obj, [{"kind": "department", "id": dep["id"]}, {"kind": "employee", "id": reader["id"]}]
    )
    assert query(r, reader).json()["items"]
    unit = new_unit(r)
    join_unit(r, customer, unit)
    fields(r, ["name", "owner"])
    grants(
        r,
        obj,
        [
            {"kind": "customer_unit", "id": unit["id"]},
            {"kind": "customer_account", "id": customer["id"]},
        ],
    )
    assert query(r, customer).json()["items"]
    grants(r, obj, [{"kind": "customer_account", "id": customer["id"]}])
    assert query(r, customer).json()["items"]
    grants(r, obj, [])
    assert query(r, customer).json()["items"] == []


def test_attachment_requires_both_field_and_current_document_permission(kruntime):
    from domain_fixtures import seed_document

    from app.restart.models import DocumentGrant, ScanReceipt, VersionSafetyState

    r = kruntime
    connection = provision(r)
    create = creator(r)
    customer = create("customer", kind="customer")
    doc = seed_document(r, r.admin_id, scopes=[("company", None)], title="内部附件标题")
    obj = ingest(r, connection, document_links={"attachments": [doc["id"]]})
    grants(r, obj, [{"kind": "customer_account", "id": customer["id"]}])
    fields(r, ["name", "attachments"])
    assert "内部附件标题" not in query(r, customer).text
    with r.factory.begin() as db:
        db.add(
            DocumentGrant(
                document_id=doc["id"],
                target_kind="customer_account",
                customer_user_id=customer["id"],
                state="active",
                activation_request_id=str(uuid4()),
            )
        )
        db.get(Installation, 1).revision += 1
    assert query(r, customer).json()["items"][0]["document_links"][0]["title"] == "内部附件标题"
    with r.factory.begin() as db:
        safety = db.get(VersionSafetyState, doc["version_id"])
        db.get(ScanReceipt, safety.effective_receipt_id).revoked_at = now()
        db.get(Installation, 1).revision += 1
    assert "内部附件标题" not in query(r, customer).text


def test_automatic_category_choice_and_selected_documents_never_expand(kruntime):
    from knowledge_fixtures import upload

    r = kruntime
    connection = provision(r)
    reader = creator(r)("reader")
    obj = ingest(r, connection)
    grants(r, obj, [{"kind": "employee", "id": reader["id"]}])
    doc = upload(r, reader, "青松项目制度：每周一开例会。".encode())

    class RoutingModel(GroundedModel):
        def select_sources(self, question):
            self.routing_calls = getattr(self, "routing_calls", 0) + 1
            return "both"

    model = RoutingModel()
    created = ask(
        r, reader, scope="auto", question="青松项目制度规定的例会和项目当前负责人是什么？"
    ).json()
    chat_worker.run_one(r.factory, r.settings, adapter=model)
    result = read_run(r, reader, created)
    assert model.routing_calls == 1 and {c["source_kind"] for c in result["citations"]} == {
        "document",
        "business",
    }
    selected = ask(r, reader, doc["document_id"], scope="auto").json()
    chat_worker.run_one(r.factory, r.settings, adapter=model)
    assert model.routing_calls == 1
    assert all(c["source_kind"] == "document" for c in read_run(r, reader, selected)["citations"])
    count = ask(r, reader, scope="business", question="统计青松项目总数").json()
    chat_worker.run_one(r.factory, r.settings, adapter=model)
    assert read_run(r, reader, count)["status"] == "unsupported_calculation"


def test_native_business_schema_constraints_migration_and_competing_events(postgres_runtime):
    from alembic import command
    from alembic.config import Config
    from sqlalchemy.exc import IntegrityError
    from test_postgres import parallel

    from app.restart.config import ROOT
    from app.restart.source_models import BusinessObject, RecordSnapshot

    r = postgres_runtime
    connection = provision(r)
    results = parallel(r, lambda _index: send(r, event(connection)))
    assert all(v.status_code == 202 for v in results)
    assert len({v.json()["sync_run_id"] for v in results}) == 1
    drain(r)
    with r.factory() as db:
        obj = db.scalar(select(BusinessObject))
        snapshot_id = obj.current_snapshot_id
    with pytest.raises(IntegrityError), r.factory.begin() as db:
        db.get(RecordSnapshot, snapshot_id).raw_fields = {"owner": "伪造"}
    other = ingest(r, connection, key="P-002")
    with pytest.raises(IntegrityError), r.factory.begin() as db:
        db.get(BusinessObject, other).current_snapshot_id = snapshot_id
    config = Config(str(ROOT / "alembic.restart.ini"))
    config.attributes["restart_settings"], config.attributes["restart_engine"] = (
        r.settings,
        r.engine,
    )
    command.check(config)


def test_backup_replays_current_business_grants_fields_and_missing_new_snapshot(kruntime, tmp_path):
    from test_personal_recovery import capture
    from test_stage_delivery import isolated_target

    from app.restart.recovery import replay_current
    from app.restart.source_models import BusinessGrant, BusinessObject, CustomerFieldPolicy

    r = kruntime
    connection = provision(r)
    customer = creator(r)("customer", kind="customer")
    obj = ingest(r, connection)
    grants(r, obj, [{"kind": "customer_account", "id": customer["id"]}])
    fields(r, ["owner", "name"])
    backup = capture(r)
    grants(r, obj, [])
    fields(r, ["name"])
    ingest(r, connection, version="v2", sequence=2, raw_fields={"owner": "新版负责人"})
    with isolated_target(r, tmp_path, backup) as (settings, engine, factory, recovery):
        replay_current(factory, settings, recovery)
        with factory() as db:
            assert db.get(BusinessObject, obj).query_state == "unavailable"
            assert db.get(BusinessObject, obj).current_snapshot_id is None
            assert not list(
                db.scalars(select(BusinessGrant).where(BusinessGrant.state == "active"))
            )
            assert db.scalar(select(CustomerFieldPolicy)).allowed_field_codes == ["name"]


def test_customer_query_return_barrier_and_old_cursor_recheck(kruntime, monkeypatch):
    from app.restart import business

    r = kruntime
    connection = provision(r)
    customer = creator(r)("customer", kind="customer")
    for key in ("P-001", "P-002"):
        obj = ingest(r, connection, key=key)
        grants(r, obj, [{"kind": "customer_account", "id": customer["id"]}])
    fields(r, ["name", "owner"])
    first = query(r, customer, limit=1).json()
    assert first["has_more"] and first["next_cursor"]
    fields(r, ["name"])
    assert query(r, customer, limit=1, cursor=first["next_cursor"]).status_code == 409
    fields(r, ["name", "owner"])
    original = business.query

    def changed_after_projection(db, settings, ctx, payload):
        result = original(db, settings, ctx, payload)
        fields(r, ["name"])
        return result

    monkeypatch.setattr(business, "query", changed_after_projection)
    blocked = query(r, customer)
    assert blocked.status_code == 409 and "林晓" not in blocked.text


def test_source_parent_operation_stays_received_while_file_child_is_processing(kruntime):
    from test_file_intake import ControlledScanner

    from app.restart.models import FileTask, Operation
    from app.restart.source_worker import run_one

    r = kruntime
    connection = provision(r)
    received = send(r, document_event(connection)).json()
    assert run_one(r.factory, r.settings, scanner=ControlledScanner())
    with r.factory() as db:
        row = db.get(SourceSyncRun, received["sync_run_id"])
        parent = db.get(Operation, received["operation_id"])
        task = db.scalar(select(FileTask).where(FileTask.candidate_id == row.candidate_id))
        child = db.get(Operation, task.operation_id)
        assert row.state == "processing" and parent.state == "pending"
        assert child.id != parent.id and child.target_id == row.candidate_id
    drain(r)


def test_unrelated_forbidden_record_is_not_sent_and_needed_mix_is_refused(kruntime):
    r = kruntime
    connection = provision(r)
    reader = creator(r)("reader")
    obj = ingest(r, connection)
    other = ingest(
        r, connection, key="P-002", raw_fields={"name": "白桦项目", "owner": "不外发负责人"}
    )
    for identity in (obj, other):
        grants(r, identity, [{"kind": "employee", "id": reader["id"]}])
    current = object_view(r, other)
    assert (
        r.request(
            "PATCH",
            f"/api/v1/business/objects/{other}/processing-policy",
            {"external_processing_forbidden": True},
            revision=current["revision"],
        ).status_code
        == 200
    )
    model = GroundedModel()
    selected = ask(r, reader, scope="business", question="青松项目负责人是谁？")
    assert selected.status_code == 202, selected.text
    chat_worker.run_one(r.factory, r.settings, adapter=model)
    assert read_run(r, reader, selected.json())["status"] == "completed"
    assert all("白桦" not in e["text"] for e in model.evidence)
    mixed = ask(r, reader, scope="business", question="青松项目和白桦项目的负责人分别是谁？")
    assert (
        mixed.status_code == 403
        and mixed.json()["error"]["code"] == "EXTERNAL_PROCESSING_FORBIDDEN"
    )


@pytest.mark.parametrize("original_scope", ["never", "inactive"])
def test_source_zero_scope_recovery_requires_current_company_review_without_new_grants(
    kruntime, original_scope
):
    from test_approvals import decide, department, submit
    from test_document_permissions import roles

    from app.restart.models import Department, DocumentGrant

    r = kruntime
    connection = provision(r)
    admin = r.request("GET", f"/api/v1/admin/accounts/{r.admin_id}").json()
    other = creator(r)("system-only")
    roles(r, other, [{"role": "system_admin", "scope_kind": "company"}])
    first = send(r, document_event(connection)).json()
    drain(r)
    first = r.request("GET", f"/api/v1/source-sync-runs/{first['sync_run_id']}").json()
    if original_scope == "inactive":
        dep = department(r, "原开放部门")
        roles(
            r,
            admin,
            [
                {"role": "system_admin", "scope_kind": "company"},
                {"role": "company_knowledge_admin", "scope_kind": "company"},
                {
                    "role": "department_knowledge_admin",
                    "scope_kind": "department",
                    "scope_id": dep["id"],
                },
            ],
        )
        request = submit(
            r,
            admin,
            {"id": first["document_id"], "version_id": first["version_id"]},
            [{"kind": "department", "id": dep["id"]}],
        )
        assert decide(r, admin, request).status_code == 200
        with r.factory.begin() as db:
            target = db.get(Department, dep["id"])
            target.status, target.revision = "inactive", target.revision + 1
            db.get(Installation, 1).revision += 1
    send(r, document_event(connection, version="deleted", sequence=2, state="deleted"))
    drain(r)
    send(r, document_event(connection, version="restored", sequence=3, text="恢复版原文"))
    drain(r)

    def submit_zero(actor=admin):
        doc = r.request("GET", f"/api/v1/documents/{first['document_id']}").json()
        assert doc["lifecycle"] == "unlisted" and doc["source_governance_restore"]
        return r.request(
            "POST",
            f"/api/v1/documents/{first['document_id']}/approval-requests",
            {
                "action": "restore",
                "version_id": doc["source_restoration_version_id"],
                "targets": [],
            },
            revision=doc["revision"],
            subject=subject(r, actor),
        )

    assert submit_zero(other).status_code in {403, 404}
    pending = submit_zero()
    assert pending.status_code == 201, pending.text
    approval = pending.json()["resource"]
    assert approval["targets"][0]["review_route"] == "company"
    denied = r.request(
        "POST",
        f"/api/v1/approval-requests/{approval['id']}/decisions",
        {
            "target_item_ids": [approval["targets"][0]["id"]],
            "decision": "approve",
        },
        revision=approval["revision"],
        subject=subject(r, other),
    )
    assert denied.status_code in {403, 404}
    # A newer ready source invalidates the exact recovery basis, even with no scopes.
    send(r, document_event(connection, version="newer", sequence=4, text="最新恢复原文"))
    drain(r)
    assert decide(r, admin, approval).status_code == 409
    latest = submit_zero()
    assert latest.status_code == 201, latest.text
    assert decide(r, admin, latest.json()["resource"]).status_code == 200
    doc = r.request("GET", f"/api/v1/documents/{first['document_id']}").json()
    assert doc["lifecycle"] == "available" and not doc["source_governance_restore"]
    reader = creator(r)("ordinary-reader")
    assert (
        r.request(
            "GET", f"/api/v1/documents/{first['document_id']}", subject=subject(r, reader)
        ).status_code
        == 404
    )
    with r.factory() as db:
        retained = list(
            db.scalars(
                select(DocumentGrant).where(DocumentGrant.document_id == first["document_id"])
            )
        )
        assert len(retained) == (1 if original_scope == "inactive" else 0)
        assert all(g.state == "suspended_unlisted" for g in retained)


def test_source_steward_loses_candidate_history_and_governance_access_with_role(kruntime):
    from test_approvals import decide, submit
    from test_document_permissions import roles

    r = kruntime
    connection = provision(r)
    admin = r.request("GET", f"/api/v1/admin/accounts/{r.admin_id}").json()
    first = send(r, document_event(connection)).json()
    drain(r)
    first = r.request("GET", f"/api/v1/source-sync-runs/{first['sync_run_id']}").json()
    request = submit(
        r,
        admin,
        {"id": first["document_id"], "version_id": first["version_id"]},
        [{"kind": "company"}, {"kind": "public"}],
    )
    assert decide(r, admin, request, checked=True).status_code == 200
    two = send(r, document_event(connection, version="v2", sequence=2, text="待审私密新版"))
    drain(r)
    two = r.request("GET", f"/api/v1/source-sync-runs/{two.json()['sync_run_id']}").json()
    doc_path = f"/api/v1/documents/{first['document_id']}"
    doc = r.request("GET", doc_path).json()
    pending = r.request(
        "POST",
        doc_path + "/approval-requests",
        {
            "action": "activate_version",
            "version_id": two["version_id"],
            "candidate_id": two["candidate_id"],
        },
        revision=doc["revision"],
    )
    assert pending.status_code == 201, pending.text
    roles(r, admin, [{"role": "system_admin", "scope_kind": "company"}])
    # Current company access survives as an ordinary grant, while former stewardship does not.
    ordinary = r.request("GET", doc_path)
    assert ordinary.status_code == 200
    assert set(ordinary.json()["allowed_actions"]) == {"view", "download"}
    assert two["version_id"] not in r.request("GET", doc_path + "/versions").text
    assert r.request("GET", doc_path + "/candidates").status_code in {403, 404}
    assert (
        r.request(
            "GET", f"/api/v1/approval-requests/{pending.json()['resource']['id']}"
        ).status_code
        == 404
    )
    assert first["document_id"] not in r.request("GET", "/api/v1/documents").text


def test_auto_business_choice_does_not_preflight_unrelated_forbidden_documents(kruntime):
    from knowledge_fixtures import upload

    from app.restart.models import ProcessingPolicy

    r = kruntime
    connection = provision(r)
    reader = creator(r)("reader")
    obj = ingest(r, connection)
    grants(r, obj, [{"kind": "employee", "id": reader["id"]}])
    doc = upload(r, reader, "青松项目制度与负责人原文".encode())
    with r.factory.begin() as db:
        policy = db.get(ProcessingPolicy, doc["document_id"])
        policy.external_processing_forbidden, policy.revision = True, policy.revision + 1
        db.get(Installation, 1).revision += 1

    class BusinessOnly(GroundedModel):
        def select_sources(self, question):
            return "business"

    model = BusinessOnly()
    created = ask(r, reader, scope="auto")
    assert created.status_code == 202, created.text
    chat_worker.run_one(r.factory, r.settings, adapter=model)
    assert read_run(r, reader, created.json())["status"] == "completed"
    assert all("record_snapshot_id" in e and "document_id" not in e for e in model.evidence)
    explicit = ask(r, reader, doc["document_id"], scope="auto")
    assert explicit.status_code == 403
