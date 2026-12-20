"""A durable intent followed by DB rollback must stop in-flight reads and CLI writes."""

from uuid import uuid4

import pytest
from domain_fixtures import subject
from test_domain_postgres import creator
from test_file_intake import activated, candidate, grant

from app.core.errors import ApiError
from app.restart import content, file_worker, purge
from app.restart.commands import begin_command, consume_projection_event
from app.restart.models import Document
from app.restart.purge_schemas import PrivatePurgeCreate
from app.restart.recovery import reconcile_current

pytestmark = pytest.mark.acceptance("R01", "R02", "INV03", "INV10", "API01", "P04")


def durable_intent_after_db_rollback(r, owner, document_id):
    with r.factory() as db:
        op, _ = begin_command(
            db,
            r.settings,
            actor_id=owner["id"],
            method="POST",
            resource=f"/api/v1/documents/{document_id}/private-purge",
            key=str(uuid4()),
            payload=PrivatePurgeCreate(confirmed=True),
            action="personal_purge.request",
            request_id=str(uuid4()),
            authorize=lambda: None,
        )
        purge.commit_intent(db, r.settings, db.get(Document, document_id), op)
        db.rollback()


def inflight_download(r, monkeypatch):
    owner = creator(r)()
    c = candidate(r, owner, activated(r, owner))
    link = grant(r, owner, c).json()["content_url"]
    original = content.read_verified

    def late_fact(db, settings, version):
        data = original(db, settings, version)
        durable_intent_after_db_rollback(r, owner, c["document_id"])
        return data

    monkeypatch.setattr(content, "read_verified", late_fact)
    response = r.request("GET", link, subject=subject(r, owner))
    assert response.status_code == 503, (
        "No original bytes may leave after an independent purge intent."
    )
    assert response.json()["error"]["code"] == "CONTROL_REPLAY_REQUIRED"
    assert b"original-body" not in response.content
    reconcile_current(r.factory, r.settings)


def test_inflight_original_blocks_new_unreplayed_fact(runtime, monkeypatch):
    inflight_download(runtime, monkeypatch)


def test_native_inflight_original_blocks_new_unreplayed_fact(postgres_runtime, monkeypatch):
    inflight_download(postgres_runtime, monkeypatch)


def command_and_rescan_fences(r):
    owner = creator(r)()
    c = candidate(r, owner, activated(r, owner))
    durable_intent_after_db_rollback(r, owner, c["document_id"])
    with r.factory() as db, pytest.raises(ApiError) as error:
        begin_command(
            db,
            r.settings,
            actor_id=r.admin_id,
            method="POST",
            resource="probe",
            key=str(uuid4()),
            payload=PrivatePurgeCreate(confirmed=True),
            action="probe",
            request_id=str(uuid4()),
        )
    assert error.value.code == "CONTROL_REPLAY_REQUIRED"
    with r.factory() as db, pytest.raises(ApiError) as error:
        file_worker.enqueue_rescan(db, r.settings, c["version_id"])
    assert error.value.code == "CONTROL_REPLAY_REQUIRED"
    with r.factory() as db, pytest.raises(ApiError) as error:
        consume_projection_event(db, str(uuid4()), "late-consumer", lambda *_: None)
    assert error.value.code == "CONTROL_REPLAY_REQUIRED"
    reconcile_current(r.factory, r.settings)


def test_local_command_and_rescan_stop_at_unreplayed_fact(runtime):
    command_and_rescan_fences(runtime)


def test_native_local_command_and_rescan_stop_at_unreplayed_fact(postgres_runtime):
    command_and_rescan_fences(postgres_runtime)
