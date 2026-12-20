from threading import Barrier
from uuid import uuid4

import pytest
from domain_fixtures import subject
from knowledge_fixtures import GroundedModel, ask, upload
from pydantic import SecretStr
from sqlalchemy import func, select
from test_domain_postgres import creator
from test_knowledge import read_run, search, share
from test_personal_lifecycle import request_purge
from test_personal_recovery import capture, target
from test_postgres import parallel

from app.core.errors import ApiError
from app.restart import chat_worker, knowledge_routes
from app.restart.control import FactStore, canonical, verify_current
from app.restart.file_store import FileStore
from app.restart.models import (
    AnswerSegment,
    ChatRun,
    Citation,
    Document,
    ParsedChunk,
    PersonalPurge,
)
from app.restart.native_profiles import NativeProfileStore
from app.restart.purge import verify_runtime
from app.restart.recovery import open_recovery, replay_current, restore_backup

pytestmark = pytest.mark.acceptance("QA03", "QA05", "P04", "R01", "R02", "INV03", "API01")


def test_real_backup_replay_removes_new_content_layers_before_open(runtime, tmp_path):
    r = runtime
    owner = creator(r)("owner")
    c = upload(r, owner)
    made = ask(r, owner, c["document_id"]).json()
    chat_worker.run_one(r.factory, r.settings, adapter=GroundedModel())
    with pytest.raises(ApiError, match="Native profiles need separate storage"):
        NativeProfileStore(
            r.settings.model_copy(update={"native_profile_root": r.settings.data_root})
        )
    profiles = NativeProfileStore(r.settings)
    marker = {"version_id": c["version_id"], "profile": "p-interrupted"}
    signed = canonical({**marker, "signature": FactStore(r.settings).sign(marker)})
    profiles.write("p-interrupted/owner.json", signed)
    profiles.write("p-interrupted/tmp/recovery.bin", b"private interrupted converter copy")
    legacy = f"processing/{c['version_id']}/interrupted.bin"
    FileStore(r.settings).write(legacy, b"private legacy processing copy")
    profiles.path("p-interrupted/owner.json").write_bytes(
        canonical({**marker, "version_id": str(uuid4()), "signature": "0" * 64})
    )
    with pytest.raises(ApiError, match="Native profile inventory is unverified"):
        profiles.inventory()
    profiles.path("p-interrupted/owner.json").write_bytes(signed)
    backup_id = capture(r)
    collision_db = tmp_path / "native-collision.db"
    collision = r.settings.model_copy(
        update={
            "database_url": SecretStr(f"sqlite+pysqlite:///{collision_db}"),
            "data_root": tmp_path / "collision-objects",
            "control_root": r.settings.facts_root.parent,
            "backup_root": r.settings.backups_root.parent,
            "native_profile_root": r.settings.native_root.parent,
        }
    )
    with pytest.raises(ApiError) as rejected:
        restore_backup(r.settings, collision, backup_id)
    assert rejected.value.code == "ISOLATED_RESTORE_TARGET_REQUIRED" and not collision_db.exists()
    receipt = request_purge(r, owner, c["document_id"])
    assert receipt.status_code == 202 and receipt.json()["purge"]["runtime_state"] == "complete"
    assert not profiles.inventory() and not FileStore(r.settings).path(legacy).exists()
    profiles.write("p-interrupted/owner.json", signed)
    profiles.write("p-interrupted/tmp/recovery.bin", b"late private converter copy")
    with r.factory() as db, pytest.raises(ApiError) as late:
        verify_runtime(db, r.settings, db.get(PersonalPurge, receipt.json()["purge"]["id"]))
    assert late.value.code == "PURGE_VERIFICATION_FAILED"
    profiles.clear([c["version_id"]])
    settings, engine, factory, run_id = target(r, tmp_path, backup_id)
    try:
        restored_profiles = NativeProfileStore(settings)
        assert restored_profiles.inventory() == {"p-interrupted": c["version_id"]}
        assert (
            restored_profiles.read("p-interrupted/tmp/recovery.bin")
            == b"private interrupted converter copy"
        )
        with factory() as db:
            assert db.scalar(select(func.count()).select_from(ParsedChunk)) > 0
            assert db.get(ChatRun, made["run_id"]).question
        replay_current(factory, settings, run_id)
        assert not restored_profiles.inventory()
        assert not FileStore(settings).path(legacy).exists()
        with factory() as db:
            assert db.scalar(select(func.count()).select_from(ParsedChunk)) == 0
            assert db.get(ChatRun, made["run_id"]).question is None
            assert not any(s.body for s in db.scalars(select(AnswerSegment)))
            assert all(c.cleared and c.chunk_id is None for c in db.scalars(select(Citation)))
        open_recovery(factory, settings, run_id, r.provider)
        with factory() as db:
            verify_current(db, settings)
    finally:
        engine.dispose()


def test_native_backup_replay_removes_converter_profiles_before_open(postgres_runtime, tmp_path):
    test_real_backup_replay_removes_new_content_layers_before_open(postgres_runtime, tmp_path)


def test_concurrent_original_chat_command_and_workers_never_duplicate_model_use(
    postgres_runtime, monkeypatch
):
    r = postgres_runtime
    owner = creator(r)("owner")
    c = upload(r, owner)
    key = str(uuid4())
    # Both requests must have read the same access context before either takes the lock.
    ready = Barrier(2)
    begin = knowledge_routes.begin_command

    def concurrent_begin(*args, **kwargs):
        ready.wait(timeout=10)
        return begin(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(knowledge_routes, "begin_command", concurrent_begin)
        responses = parallel(r, lambda _: ask(r, owner, c["document_id"], key=key))
    assert [v.status_code for v in responses] == [202, 202]
    ids = {v.json()["run_id"] for v in responses}
    assert len(ids) == 1
    conflict = ask(r, owner, c["document_id"], question="青松项目编号是什么？", key=key)
    assert (
        conflict.status_code == 409 and conflict.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    )
    model = GroundedModel()
    parallel(r, lambda _: chat_worker.run_one(r.factory, r.settings, adapter=model))
    assert model.calls == 1
    assert read_run(r, owner, responses[0].json())["status"] == "completed"


def test_historical_citation_keeps_original_version_but_no_new_search_uses_it(runtime):
    r = runtime
    create = creator(r)
    owner, reader = create("owner"), create("reader")
    old = upload(r, owner)
    share(r, old["document_id"])
    made = ask(r, reader, old["document_id"]).json()
    chat_worker.run_one(r.factory, r.settings, adapter=GroundedModel())
    with r.factory() as db:
        revision = db.get(Document, old["document_id"]).revision
    from test_file_intake import ControlledScanner, send_parts

    from app.restart.file_worker import run_one

    response = r.request(
        "POST",
        "/api/v1/uploads",
        {
            "document_id": old["document_id"],
            "title": "new",
            "filename": "new.txt",
            "size": len(b"new qingsong content"),
            "declared_format": "txt",
        },
        revision=revision,
        subject=subject(r, owner),
    )
    assert response.status_code == 201
    send_parts(r, owner, response.json(), b"new qingsong content")
    run_one(r.factory, r.settings, scanner=ControlledScanner())
    run_one(r.factory, r.settings)
    # Controlled activation of the already tested governance gate; only the
    # knowledge/history effect is under test here.
    from app.restart.models import Installation, VersionCandidate

    with r.factory.begin() as db:
        candidate = db.get(VersionCandidate, response.json()["candidate"]["id"])
        doc = db.get(Document, old["document_id"])
        doc.current_version_id, doc.current_generation_id = (
            candidate.version_id,
            candidate.generation_id,
        )
        candidate.state = "activated"
        doc.revision += 1
        db.get(Installation, 1).revision += 1
    assert search(r, reader, "青松", match_mode="keyword").json()["items"] == []
    result = read_run(r, reader, made)
    cite = result["citations"][0]
    assert cite["version_id"] == old["version_id"] and cite["newer_version_available"]
    original = r.request(
        "GET",
        f"/api/v1/knowledge/citations/{cite['citation_id']}/original",
        subject=subject(r, reader),
    )
    assert original.status_code == 200 and "林晓" in original.content.decode()
    from app.restart.models import DocumentGrant

    with r.factory.begin() as db:
        db.scalar(select(DocumentGrant)).state = "revoked"
        db.get(Installation, 1).revision += 1
    assert (
        r.request(
            "GET",
            f"/api/v1/knowledge/citations/{cite['citation_id']}/original",
            subject=subject(r, reader),
        ).status_code
        == 404
    )


def test_mixed_personal_answer_segments_clear_without_removing_shared_only_segments(runtime):
    r = runtime
    owner = creator(r)("owner")
    private = upload(r, owner)
    shared = upload(r, owner, "青松共享资料允许按流程联系项目组。".encode())
    share(r, shared["document_id"])
    made = ask(
        r,
        owner,
        selection={
            "mode": "documents",
            "document_ids": [private["document_id"], shared["document_id"]],
        },
    ).json()

    class MixedModel(GroundedModel):
        def answer(self, question, evidence):
            from app.restart.chat_model import ModelAnswer

            p = next(e for e in evidence if e["document_id"] == private["document_id"])
            d = next(e for e in evidence if e["document_id"] == shared["document_id"])
            return ModelAnswer.model_validate(
                {
                    "outcome": "completed",
                    "segments": [
                        {
                            "kind": "summary",
                            "text": "两份资料共同给出联系安排。",
                            "source_refs": [p["ref"], d["ref"]],
                        },
                        {
                            "kind": "summary",
                            "text": "可以采用材料给出的联系办法。",
                            "source_refs": [d["ref"]],
                        },
                    ],
                }
            )

    chat_worker.run_one(r.factory, r.settings, adapter=MixedModel())
    assert request_purge(r, owner, private["document_id"]).status_code == 202
    result = read_run(r, owner, made)
    assert result["segments"][0]["visibility"] == "cleared"
    assert result["segments"][1]["text"] == "可以采用材料给出的联系办法。"
    assert search(r, owner).json()["items"]


def test_conflicting_persisted_citation_binding_never_returns_a_different_source(runtime):
    r = runtime
    owner = creator(r)("owner")
    a, b = upload(r, owner), upload(r, owner, "青松另一来源由李明负责。".encode())
    made = ask(r, owner, a["document_id"]).json()
    chat_worker.run_one(r.factory, r.settings, adapter=GroundedModel())
    with r.factory.begin() as db:
        citation = db.scalar(select(Citation))
        citation.version_id = b["version_id"]
    response = r.request(
        "GET", f"/api/v1/knowledge/chat-runs/{made['run_id']}", subject=subject(r, owner)
    )
    assert (
        response.status_code == 409
        and response.json()["error"]["code"] == "INDEX_CONTENT_UNVERIFIED"
    )
    assert "林晓" not in response.text and "李明" not in response.text
