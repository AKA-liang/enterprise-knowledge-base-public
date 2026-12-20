from datetime import datetime, timedelta

import pytest
from domain_fixtures import seed_document, subject
from sqlalchemy import select
from test_document_permissions import company_admin
from test_domain_postgres import creator
from test_file_intake import activated

from app.restart import purge
from app.restart.audit import aware
from app.restart.backups import BackupStore, create_backup
from app.restart.file_store import FileStore, object_reference
from app.restart.models import (
    Document,
    DocumentVersion,
    FileObject,
    IsolationPlan,
    MaintenanceHandover,
    PersonalPurge,
    now,
)

pytestmark = pytest.mark.acceptance(
    "LIFE01",
    "LIFE02",
    "LIFE03",
    "P01",
    "P02",
    "P03",
    "B01",
    "B02",
    "L05",
    "OPS01",
    "INV03",
    "INV04",
    "INV10",
    "API02",
)


def status(r, account, action):
    current = r.request("GET", f"/api/v1/admin/accounts/{account['id']}").json()
    result = r.request(
        "POST",
        f"/api/v1/admin/accounts/{account['id']}/status-events",
        {"action": action},
        revision=current["revision"],
    )
    assert result.status_code == 200, result.text
    return result.json()


def request_purge(r, owner, doc_id, *, key=None):
    with r.factory() as db:
        revision = db.get(Document, doc_id).revision
    return r.request(
        "POST",
        f"/api/v1/documents/{doc_id}/private-purge",
        {"confirmed": True},
        revision=revision,
        key=key,
        subject=subject(r, owner),
    )


def test_stop_isolates_only_never_shared_and_queues_current_handover(runtime):
    r = runtime
    owner = creator(r)("owner")
    reviewer = company_admin(r, creator(r)("reviewer"))
    private = seed_document(r, owner["id"], title="PRIVATE TITLE")
    shared = seed_document(r, owner["id"], scopes=[("company", None)])
    status(r, owner, "disable")
    with r.factory() as db:
        assert db.get(Document, private["id"]).lifecycle == "private_isolated"
        assert db.get(Document, shared["id"]).lifecycle == "available"
        assert db.get(Document, shared["id"]).original_uploader_id == owner["id"]
        plan = db.scalar(select(IsolationPlan))
        assert aware(plan.due_at) - aware(plan.effective_at) == timedelta(days=90)
        assert db.scalar(select(MaintenanceHandover)).document_id == shared["id"]
    plans = r.request("GET", "/api/v1/admin/personal-isolation-plans")
    assert plans.status_code == 200 and "PRIVATE TITLE" not in plans.text
    assert r.request("GET", f"/api/v1/documents/{private['id']}").status_code == 404
    queue = r.request("GET", "/api/v1/maintenance-handovers", subject=subject(r, reviewer))
    assert queue.status_code == 200 and queue.json()["items"][0]["document_id"] == shared["id"]


def test_timely_enable_cancels_plan_and_later_stop_uses_new_event(runtime):
    r = runtime
    owner = creator(r)("owner")
    doc = seed_document(r, owner["id"])
    status(r, owner, "disable")
    status(r, owner, "enable")
    with r.factory() as db:
        first = db.scalar(select(IsolationPlan))
        assert first.state == "cancelled"
        assert db.get(Document, doc["id"]).lifecycle == "available"
    status(r, owner, "offboard")
    with r.factory() as db:
        rows = list(db.scalars(select(IsolationPlan)))
        assert len(rows) == 2 and sum(v.state == "isolated" for v in rows) == 1
    assert not purge.run_one(r.factory, r.settings)


def test_each_actual_inactive_status_transition_resets_interval(runtime):
    r = runtime
    owner = creator(r)("owner")
    seed_document(r, owner["id"])
    status(r, owner, "disable")
    with r.factory() as db:
        first = db.scalar(select(IsolationPlan))
        old_due, old_event = aware(first.due_at), first.status_event_id
    status(r, owner, "offboard")
    status(r, owner, "offboard")
    with r.factory() as db:
        rows = list(db.scalars(select(IsolationPlan)))
        assert len(rows) == 2
        current = next(v for v in rows if v.state == "isolated")
        assert current.status_event_id != old_event and aware(current.due_at) > old_due
        assert next(v for v in rows if v.status_event_id == old_event).state == "superseded"


def test_owner_purge_removes_real_original_and_intake_metadata(runtime):
    r = runtime
    owner = creator(r)("owner")
    uploaded = activated(r, owner, b"PRIVATE ORIGINAL")
    doc_id = uploaded["candidate"]["document_id"]
    response = request_purge(r, owner, doc_id)
    assert response.status_code == 202, response.text
    result = response.json()["purge"]
    assert result["runtime_state"] == "complete" and result["complete"]
    assert not any(
        text in response.text
        for text in ("PRIVATE ORIGINAL", "original.txt", "候选私有标题", "originals/")
    )
    with r.factory() as db:
        doc = db.get(Document, doc_id)
        assert doc.lifecycle == "purged" and doc.title is None
        version = db.scalar(select(DocumentVersion).where(DocumentVersion.document_id == doc_id))
        assert version.object_id is None
        obj = db.scalar(select(FileObject).where(FileObject.purged_at.is_not(None)))
        assert (
            not FileStore(r.settings).path(object_reference(obj.id)).exists()
            and obj.storage_ref is None
        )
        assert version.display_title is None and version.original_filename is None
    own = r.request("GET", "/api/v1/my/purge-results", subject=subject(r, owner))
    assert own.status_code == 200 and own.json()["items"][0]["id"] == result["id"]
    assert (
        r.request("GET", f"/api/v1/documents/{doc_id}", subject=subject(r, owner)).status_code
        == 404
    )


def test_late_expiry_uses_original_due_time_and_late_enable_does_not_restore(runtime):
    r = runtime
    owner = creator(r)("owner")
    doc = seed_document(r, owner["id"])
    status(r, owner, "disable")
    due = now() - timedelta(days=40)
    with r.factory.begin() as db:
        plan = db.scalar(select(IsolationPlan))
        plan.effective_at, plan.due_at = due - timedelta(days=90), due
    status(r, owner, "enable")
    with r.factory() as db:
        assert db.get(Document, doc["id"]).lifecycle == "private_isolated"
    assert purge.run_one(r.factory, r.settings)
    with r.factory() as db:
        row = db.scalar(select(PersonalPurge))
        assert aware(row.effective_at) == due and aware(row.backup_deadline_at) == due + timedelta(
            days=30
        )


def test_managed_backup_stays_isolated_until_fixed_deadline_then_is_retired(runtime, monkeypatch):
    r = runtime
    owner = creator(r)("owner")
    uploaded = activated(r, owner)
    doc_id = uploaded["candidate"]["document_id"]
    later_doc_id = activated(r, owner, b"other-original")["candidate"]["document_id"]
    with r.factory.begin() as db:
        backup = create_backup(db, r.settings)
        backup_id = backup.id
    response = request_purge(r, owner, doc_id)
    assert response.status_code == 202, response.text
    row = response.json()["purge"]
    assert (
        row["runtime_state"] == "complete"
        and row["backup_state"] == "isolated_dirty"
        and not row["complete"]
    )
    assert BackupStore(r.settings).path(backup_id).exists()
    deadline = aware(datetime.fromisoformat(row["backup_deadline_at"]))
    monkeypatch.setattr("app.restart.backups.now", lambda: deadline + timedelta(seconds=1))
    monkeypatch.setattr("app.restart.purge.now", lambda: deadline + timedelta(seconds=1))
    # Processing a later purge must still retire the shared package at the
    # earliest already-committed deadline of any document inside it.
    later = request_purge(r, owner, later_doc_id)
    assert later.status_code == 202 and later.json()["purge"]["complete"]
    assert purge.run_one(r.factory, r.settings)
    assert not BackupStore(r.settings).path(backup_id).exists()
    with r.factory() as db:
        result = db.get(PersonalPurge, row["id"])
        assert result.backup_state == "complete" and aware(result.backup_deadline_at) == deadline


def test_stop_cancels_rescan_tokens_and_enable_does_not_revive_old_work(runtime):
    from test_file_intake import ControlledScanner

    from app.restart import file_worker
    from app.restart.models import FileTask

    r = runtime
    owner = creator(r)("owner")
    doc_id = activated(r, owner)["candidate"]["document_id"]
    with r.factory.begin() as db:
        file_worker.enqueue_rescan(db, r.settings, db.get(Document, doc_id).current_version_id)
    claimed = file_worker.claim(r.factory, r.settings)
    assert claimed
    status(r, owner, "disable")
    status(r, owner, "enable")
    with r.factory() as db:
        job = db.get(FileTask, claimed[0])
        assert job.state == "cancelled" and job.token is None
    assert not file_worker.run_one(r.factory, r.settings, scanner=ControlledScanner())


def test_shared_history_and_foreign_owner_cannot_be_special_purged(runtime):
    r = runtime
    owner = creator(r)("owner")
    stranger = creator(r)("stranger")
    shared = seed_document(r, owner["id"], scopes=[("company", None)])
    from app.restart.models import DocumentGrant

    with r.factory.begin() as db:
        db.scalar(
            select(DocumentGrant).where(DocumentGrant.document_id == shared["id"])
        ).state = "revoked"
    assert request_purge(r, owner, shared["id"]).status_code == 409
    private = seed_document(r, owner["id"])
    assert request_purge(r, stranger, private["id"]).status_code == 404
    for origin in ("oa", "project", "website"):
        copied = seed_document(r, owner["id"], origin=origin)
        assert request_purge(r, owner, copied["id"]).status_code == 404
    status(r, owner, "offboard")
    with r.factory() as db:
        assert db.get(Document, shared["id"]).lifecycle == "available"
        assert (
            db.scalar(select(IsolationPlan).where(IsolationPlan.document_id == shared["id"]))
            is None
        )


def test_all_versions_and_web_saved_source_identifier_are_scrubbed(runtime):
    r = runtime
    owner = creator(r)("owner")
    from domain_fixtures import add_version

    with r.factory.begin() as db:
        doc = Document(
            origin_kind="web_saved",
            personal_owner_id=owner["id"],
            original_uploader_id=owner["id"],
            maintainer_id=owner["id"],
        )
        db.add(doc)
        db.flush()
        # Set the immutable source identifier as part of the initial INSERT.
        obj = FileObject(sha256="a" * 64, size=3)
        db.add(obj)
        db.flush()
        version = DocumentVersion(
            document_id=doc.id,
            version_number=1,
            object_id=obj.id,
            display_title="private web page",
            original_filename="private.html",
            media_type="text/html",
            source_version_key="https://private.invalid/secret",
            created_by=owner["id"],
        )
        db.add(version)
        db.flush()
        add_version(db, doc, owner["id"], 2, "private newer version")
        document_id = doc.id
    response = request_purge(r, owner, document_id)
    assert response.status_code == 202, response.text
    assert response.json()["purge"]["runtime_state"] == "complete"
    with r.factory() as db:
        versions = list(
            db.scalars(select(DocumentVersion).where(DocumentVersion.document_id == document_id))
        )
        assert len(versions) == 2 and all(
            v.object_id is v.display_title is v.original_filename is v.source_version_key is None
            for v in versions
        )


def test_unregistered_index_layer_blocks_runtime_completion(runtime):
    from app.restart.models import IndexGeneration

    r = runtime
    owner = creator(r)("owner")
    document_id = activated(r, owner)["candidate"]["document_id"]
    with r.factory.begin() as db:
        db.get(
            IndexGeneration, db.get(Document, document_id).current_generation_id
        ).manifest_ref = "unregistered-test-layer"
    response = request_purge(r, owner, document_id)
    assert response.status_code == 202, response.text
    row = response.json()["purge"]
    assert not row["complete"] and row["runtime_state"] == "intervention_required"
    assert row["safe_error"] == "PURGE_LAYER_UNAVAILABLE"
    with r.factory() as db:
        assert db.get(Document, document_id).lifecycle == "purging"


def test_repeated_original_command_is_idempotent_and_results_are_body_free(runtime):
    from uuid import uuid4

    r = runtime
    owner = creator(r)("owner")
    doc = seed_document(r, owner["id"], title="PRIVATE SECRET NAME")
    key = str(uuid4())
    first = request_purge(r, owner, doc["id"], key=key)
    replay = request_purge(r, owner, doc["id"], key=key)
    assert first.status_code == replay.status_code == 202
    assert first.json()["purge"]["id"] == replay.json()["purge"]["id"]
    for path, actor in (
        ("/api/v1/my/purge-results", subject(r, owner)),
        ("/api/v1/admin/purge-operations", "fixture-admin"),
    ):
        response = r.request("GET", path, subject=actor)
        assert response.status_code == 200 and "PRIVATE SECRET NAME" not in response.text
    with r.factory() as db:
        assert len(list(db.scalars(select(PersonalPurge)))) == 1


def test_purge_preserves_independent_redacted_document_and_emits_one_notice(runtime):
    from app.restart.documents import consume_review_notice
    from app.restart.models import OutboxEvent, ReviewNotice

    r = runtime
    owner = creator(r)("owner")
    source = seed_document(r, owner["id"])
    redacted = seed_document(r, owner["id"])
    linked = r.request(
        "POST",
        f"/api/v1/documents/{source['id']}/redacted-links",
        {"redacted_document_id": redacted["id"], "basis_version_id": source["version_id"]},
        revision=source["revision"],
        subject=subject(r, owner),
    )
    assert linked.status_code == 200
    assert request_purge(r, owner, source["id"]).status_code == 202
    with r.factory.begin() as db:
        event = db.scalar(
            select(OutboxEvent).where(
                OutboxEvent.aggregate_id == source["id"],
                OutboxEvent.event_type == "document.purged.applied",
            )
        )
        assert event
        consume_review_notice(db, event.id)
        consume_review_notice(db, event.id)
        assert db.get(Document, redacted["id"]).lifecycle == "available"
        assert db.get(DocumentVersion, redacted["version_id"]).display_title
    with r.factory() as db:
        assert len(list(db.scalars(select(ReviewNotice)))) == 1
