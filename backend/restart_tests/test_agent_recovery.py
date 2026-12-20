import pytest
from domain_fixtures import subject
from fastapi.testclient import TestClient
from knowledge_fixtures import GroundedModel, ask, upload
from sqlalchemy import select
from test_agents import aruntime as aruntime
from test_agents import invoke, result, start
from test_domain_postgres import creator
from test_personal_lifecycle import request_purge
from test_personal_recovery import capture, target
from web_fixtures import configure_web, web_source

from app.core.errors import ApiError
from app.restart import chat_worker, purge
from app.restart.agent_cache import AgentFileStore
from app.restart.agent_cache_worker import run_one as sweep
from app.restart.agent_models import AgentCache, AgentTask
from app.restart.application import create_app
from app.restart.models import ChatRun, Citation, Document
from app.restart.recovery import open_recovery, replay_current
from app.restart.web_models import WebResult, WebSearch

pytestmark = pytest.mark.acceptance("P04", "R01", "R02", "EXT02", "EXT04", "API04")


def test_task_copies_are_excluded_and_closed_when_restoring_an_old_backup(aruntime, tmp_path):
    r = aruntime
    owner = creator(r)()
    doc = upload(r, owner)
    task = start(r, owner)
    grant = result(
        invoke(
            r,
            owner,
            "read_file",
            {
                "task_id": task["id"],
                "document_id": doc["document_id"],
                "version_id": doc["version_id"],
            },
        )
    )
    with r.factory() as db:
        reference = db.scalar(select(AgentCache)).storage_ref
    source_bytes = AgentFileStore(r.settings).read(reference)
    backup = capture(r)
    settings, engine, factory, identity = target(r, tmp_path, backup)
    try:
        assert settings.agent_files_root != r.settings.agent_files_root
        assert not AgentFileStore(settings).path(reference).exists()
        replay_current(factory, settings, identity)
        open_recovery(factory, settings, identity, r.provider)
        with factory() as db:
            assert db.get(AgentTask, task["id"]).state == "recovery_closed"
            assert db.scalar(select(AgentCache)).state == "cleaned"
            assert db.get(Document, doc["document_id"]).current_version_id == doc["version_id"]
        assert AgentFileStore(r.settings).read(reference) == source_bytes
        with TestClient(create_app(settings, engine=engine, provider=r.provider)) as client:
            assert (
                client.get(
                    grant["content_url"], headers={"X-Dev-Subject": subject(r, owner)}
                ).status_code
                == 409
            )
    finally:
        engine.dispose()


def test_personal_purge_removes_agent_bytes_and_all_associated_web_context(aruntime):
    r = aruntime
    owner = creator(r)()
    doc = upload(r, owner)
    with web_source() as source:
        configure_web(r, source)
        run = ask(
            r, owner, question="青松 PRIVATE-QUERY-017", scope="documents", web={"enabled": True}
        ).json()
        assert chat_worker.run_one(r.factory, r.settings, adapter=GroundedModel())
    task = start(r, owner)
    result(
        invoke(
            r,
            owner,
            "read_file",
            {
                "task_id": task["id"],
                "document_id": doc["document_id"],
                "version_id": doc["version_id"],
            },
        )
    )
    with r.factory() as db:
        reference = db.scalar(select(AgentCache)).storage_ref
    command = request_purge(r, owner, doc["document_id"])
    assert command.status_code == 202, command.text
    assert not AgentFileStore(r.settings).path(reference).exists()
    # The command may already complete synchronous cleanup when no backups exist.
    purge.run_one(r.factory, r.settings)
    with r.factory() as db:
        assert db.get(Document, doc["document_id"]).lifecycle == "purged"
        assert db.get(ChatRun, run["run_id"]).question is None
        assert db.get(ChatRun, run["run_id"]).web_choice == {"enabled": False}
        assert db.scalar(select(WebSearch)).query == ""
        assert not any(row.title or row.url or row.snippet for row in db.scalars(select(WebResult)))
        assert all(row.cleared for row in db.scalars(select(Citation)))
        assert db.scalar(select(AgentCache)).state == "cleaned"


def test_known_late_task_copy_is_cleaned_and_unknown_storage_fails_closed(aruntime):
    r = aruntime
    owner = creator(r)()
    doc = upload(r, owner)
    task = start(r, owner)
    result(
        invoke(
            r,
            owner,
            "read_file",
            {
                "task_id": task["id"],
                "document_id": doc["document_id"],
                "version_id": doc["version_id"],
            },
        )
    )
    with r.factory() as db:
        reference = db.scalar(select(AgentCache)).storage_ref
    result(invoke(r, owner, "finish_task", {"task_id": task["id"]}))
    AgentFileStore(r.settings).write(reference, b"synthetic late copy")
    sweep(r.factory, r.settings)
    assert not AgentFileStore(r.settings).path(reference).exists()
    AgentFileStore(r.settings).write("files/unregistered.bin", b"unknown synthetic layer")
    with pytest.raises(ApiError) as error:
        sweep(r.factory, r.settings)
    assert error.value.code == "AGENT_CACHE_INVENTORY_UNVERIFIED"
