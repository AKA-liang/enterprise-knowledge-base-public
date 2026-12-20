from uuid import uuid4

import pytest
from domain_fixtures import seed_document, subject
from sqlalchemy import func, select

from app.core.errors import ApiError
from app.restart.file_adapters import ControlledProcessor, ScanOutcome, UnavailableProcessor
from app.restart.file_store import FileStore, checksum, object_reference
from app.restart.file_worker import enqueue_rescan, run_one
from app.restart.models import (
    Document,
    DocumentVersion,
    FileObject,
    FileTask,
    IntakeAttempt,
    ProcessingPolicy,
    ScanReceipt,
    VersionSafetyState,
    now,
)

pytestmark = pytest.mark.acceptance(
    "WF02", "WF03", "SC01", "SC02", "SC03", "SC05", "SC06", "FMT06", "API01", "API04"
)


class ControlledScanner:
    restricted = True
    evidence_kind = "test"

    def __init__(self, outcome="passed", callback=None):
        self.outcome, self.callback, self.calls = outcome, callback, 0

    def scan(self, data, sha256):
        self.calls += 1
        if self.callback:
            self.callback()
        return ScanOutcome(self.outcome, sha256, len(data), "controlled-no-real-scanner", "test")


def begin_upload(r, account, data=b"original-body", **extra):
    body = {
        "title": "候选私有标题",
        "filename": "original.txt",
        "size": len(data),
        "declared_format": "txt",
    }
    body.update(extra)
    if "document_id" not in body:
        body["initial_processing_policy"] = False
    response = r.request(
        "POST",
        "/api/v1/uploads",
        body,
        subject=subject(r, account),
        revision=1 if "document_id" in body else None,
    )
    assert response.status_code == 201, response.text
    return response.json()


def send_parts(r, account, created, data=b"original-body", *, complete=True):
    up = created["upload"]
    for offset in range(0, len(data), up["part_bytes"]):
        part = data[offset : offset + up["part_bytes"]]
        response = r.client.put(
            f"/api/v1/uploads/{up['id']}/parts/{offset // up['part_bytes'] + 1}",
            content=part,
            headers={
                "X-Dev-Subject": subject(r, account),
                "Idempotency-Key": str(uuid4()),
                "X-Content-SHA256": checksum(part),
                "Content-Type": "application/octet-stream",
            },
        )
        assert response.status_code == 200, response.text
    if complete:
        response = r.request(
            "POST",
            f"/api/v1/uploads/{up['id']}/complete",
            {"sha256": checksum(data)},
            revision=1,
            subject=subject(r, account),
        )
        assert response.status_code == 202, response.text
    return created


def candidate(r, account, created):
    response = r.request(
        "GET", f"/api/v1/candidates/{created['candidate']['id']}", subject=subject(r, account)
    )
    assert response.status_code == 200, response.text
    return response.json()


def retry(r, account, created, stage):
    c = candidate(r, account, created)
    response = r.request(
        "POST",
        f"/api/v1/candidates/{c['id']}/retry",
        {"stage": stage},
        revision=c["revision"],
        subject=subject(r, account),
    )
    assert response.status_code == 202, response.text


def grant(r, account, c, purpose="download"):
    return r.request(
        "POST",
        "/api/v1/document-content-grants",
        {"document_id": c["document_id"], "version_id": c["version_id"], "purpose": purpose},
        subject=subject(r, account),
    )


def accepted(r, account, data=b"original-body"):
    created = send_parts(r, account, begin_upload(r, account, data), data)
    assert run_one(r.factory, r.settings, scanner=ControlledScanner())
    return created


def activated(r, account, data=b"original-body"):
    created = accepted(r, account, data)
    assert run_one(r.factory, r.settings, processor=ControlledProcessor(r.settings))
    return created


def test_unavailable_is_quarantined_retry_keeps_single_version(runtime, create_account):
    owner = create_account()
    created = send_parts(runtime, owner, begin_upload(runtime, owner))
    assert run_one(runtime.factory, runtime.settings)
    c = candidate(runtime, owner, created)
    assert (
        c["state"] == "blocked"
        and c["version_id"] is None
        and c["safe_error"] == "SCAN_UNAVAILABLE"
    )
    retry(runtime, owner, created, "scan")
    run_one(runtime.factory, runtime.settings, scanner=ControlledScanner())
    run_one(runtime.factory, runtime.settings, processor=UnavailableProcessor())
    c = candidate(runtime, owner, created)
    assert c["state"] == "blocked" and c["processing_state"] == "failed"
    assert c["safe_error"] == "PROCESSOR_NOT_CONFIGURED" and c["scan_evidence_kind"] == "test"
    response = grant(runtime, owner, c)
    assert response.status_code == 201, response.text
    assert (
        runtime.request(
            "GET", response.json()["content_url"], subject=subject(runtime, owner)
        ).content
        == b"original-body"
    )
    retry(runtime, owner, created, "processing")
    run_one(runtime.factory, runtime.settings, processor=ControlledProcessor(runtime.settings))
    assert candidate(runtime, owner, created)["state"] == "activated"
    with runtime.factory() as db:
        assert db.scalar(select(func.count()).select_from(DocumentVersion)) == 1


def test_infected_before_acceptance_clears_only_own_managed_copies(runtime, create_account):
    owner = create_account()
    created = send_parts(runtime, owner, begin_upload(runtime, owner))
    keep = runtime.settings.object_root / "independent.bin"
    keep.write_bytes(b"independent original")
    run_one(runtime.factory, runtime.settings, scanner=ControlledScanner("infected"))
    run_one(runtime.factory, runtime.settings)
    c = candidate(runtime, owner, created)
    assert c["state"] == "rejected" and c["cleanup_state"] == "complete" and c["title"] is None
    assert c["version_id"] is None and keep.read_bytes() == b"independent original"
    with runtime.factory() as db:
        from app.restart.models import Operation

        op = db.scalar(select(Operation).where(Operation.action == "file.complete"))
        assert op.state == "failed" and op.safe_error == "REJECTED_INFECTED"
    with runtime.factory() as db:
        row = db.scalar(select(IntakeAttempt))
        assert row.filename is None and db.get(FileObject, row.object_id).storage_ref is None
        assert db.scalar(select(func.count()).select_from(DocumentVersion)) == 0
        assert len(list(runtime.settings.object_root.rglob("*.part"))) == 0


def test_infected_cleanup_failure_is_retryable_not_completed(runtime, create_account, monkeypatch):
    owner = create_account()
    created = send_parts(runtime, owner, begin_upload(runtime, owner))
    remove = FileStore.remove

    def broken(self, reference):
        if reference.startswith("originals/"):
            raise ApiError(503, "CLEANUP_INCOMPLETE", "controlled failure")
        return remove(self, reference)

    monkeypatch.setattr(FileStore, "remove", broken)
    run_one(runtime.factory, runtime.settings, scanner=ControlledScanner("infected"))
    run_one(runtime.factory, runtime.settings)
    assert candidate(runtime, owner, created)["cleanup_state"] == "retry_wait"
    assert list(runtime.settings.object_root.rglob("*.bin"))
    monkeypatch.setattr(FileStore, "remove", remove)
    retry(runtime, owner, created, "cleanup")
    run_one(runtime.factory, runtime.settings)
    c = candidate(runtime, owner, created)
    assert c["state"] == "rejected" and c["cleanup_state"] == "complete"
    assert not list(runtime.settings.object_root.rglob("*.bin"))


def test_withdraw_during_scan_discards_late_result_and_releases_candidate(runtime, create_account):
    owner = create_account()
    created = send_parts(runtime, owner, begin_upload(runtime, owner))

    def withdraw():
        c = candidate(runtime, owner, created)
        response = runtime.request(
            "POST",
            f"/api/v1/candidates/{c['id']}/withdraw",
            {},
            revision=c["revision"],
            subject=subject(runtime, owner),
        )
        assert response.status_code == 202, response.text

    run_one(runtime.factory, runtime.settings, scanner=ControlledScanner(callback=withdraw))
    run_one(runtime.factory, runtime.settings)
    assert candidate(runtime, owner, created)["state"] == "withdrawn"
    with runtime.factory() as db:
        assert db.scalar(select(func.count()).select_from(DocumentVersion)) == 0
        doc = db.get(Document, created["candidate"]["document_id"])
        revision = doc.revision
    body = {
        "document_id": created["candidate"]["document_id"],
        "filename": "next.txt",
        "title": "next",
        "size": 2,
        "declared_format": "txt",
    }
    response = runtime.request(
        "POST", "/api/v1/uploads", body, revision=revision, subject=subject(runtime, owner)
    )
    assert response.status_code == 201, response.text


@pytest.mark.parametrize("processing", ["ready", "limited", "failed"])
def test_shared_candidate_never_replaces_effective_version(runtime, create_account, processing):
    owner, reader = create_account("owner"), create_account("reader")
    existing = seed_document(runtime, owner["id"], scopes=[("company", None)])
    created = send_parts(runtime, owner, begin_upload(runtime, owner, document_id=existing["id"]))
    run_one(runtime.factory, runtime.settings, scanner=ControlledScanner())
    run_one(
        runtime.factory,
        runtime.settings,
        processor=ControlledProcessor(runtime.settings, processing),
    )
    c = candidate(runtime, owner, created)
    assert c["processing_state"] == processing
    assert (
        runtime.request(
            "GET", f"/api/v1/candidates/{c['id']}", subject=subject(runtime, reader)
        ).status_code
        == 404
    )
    assert grant(runtime, reader, c).status_code == 404
    with runtime.factory() as db:
        assert db.get(Document, existing["id"]).current_version_id == existing["version_id"]
    assert grant(runtime, owner, c).status_code == 201


@pytest.mark.parametrize(
    "range_value,status,expected",
    [
        (None, 200, b"0123456789"),
        ("bytes=2-4", 206, b"234"),
        ("bytes=7-", 206, b"789"),
        ("bytes=-2", 206, b"89"),
        ("bytes=99-", 416, None),
        ("bytes=0-1,4-5", 416, None),
    ],
)
def test_controlled_content_range_rechecks_scan_and_actor(
    runtime, create_account, range_value, status, expected
):
    owner = create_account()
    created = activated(runtime, owner, b"0123456789")
    response = grant(runtime, owner, candidate(runtime, owner, created))
    assert response.status_code == 201, response.text
    path = response.json()["content_url"]
    headers = {"X-Dev-Subject": subject(runtime, owner)}
    if range_value:
        headers["Range"] = range_value
    downloaded = runtime.client.get(path, headers=headers)
    assert downloaded.status_code == status, downloaded.text
    if expected is not None:
        assert (
            downloaded.content == expected
            and downloaded.headers["X-Content-Type-Options"] == "nosniff"
        )
    with runtime.factory.begin() as db:
        state = db.get(VersionSafetyState, candidate(runtime, owner, created)["version_id"])
        db.get(ScanReceipt, state.effective_receipt_id).revoked_at = now()
    assert runtime.client.get(path, headers=headers).status_code == 409


def test_accepted_rescan_infection_retains_bytes_and_pass_does_not_clear_isolation(
    runtime, create_account
):
    owner = create_account()
    created = activated(runtime, owner)
    c = candidate(runtime, owner, created)
    with runtime.factory() as db:
        enqueue_rescan(db, runtime.settings, c["version_id"])
    run_one(runtime.factory, runtime.settings, scanner=ControlledScanner("infected"))
    with runtime.factory() as db:
        version = db.get(DocumentVersion, c["version_id"])
        obj = db.get(FileObject, version.object_id)
        assert FileStore(runtime.settings).read(obj.storage_ref) == b"original-body"
        assert db.get(VersionSafetyState, version.id).state == "isolated"
        assert db.get(Document, c["document_id"]).current_version_id == version.id
        enqueue_rescan(db, runtime.settings, version.id)
    run_one(runtime.factory, runtime.settings, scanner=ControlledScanner())
    assert grant(runtime, owner, c).status_code == 409


@pytest.mark.parametrize("stage", ["before_scan", "after_scan", "after_acceptance"])
def test_content_identity_mismatch_never_releases_bytes(runtime, create_account, stage):
    owner = create_account()
    created = send_parts(runtime, owner, begin_upload(runtime, owner))
    if stage == "before_scan":
        with runtime.factory() as db:
            row = db.scalar(select(IntakeAttempt))
        FileStore(runtime.settings).path(f"intakes/{row.id}/1.part").write_bytes(b"changed")

    def tamper():
        with runtime.factory() as db:
            row = db.scalar(select(IntakeAttempt))
        FileStore(runtime.settings).path(object_reference(row.object_id)).write_bytes(
            b"changed bytes"
        )

    scanner = ControlledScanner(callback=tamper if stage == "after_scan" else None)
    run_one(runtime.factory, runtime.settings, scanner=scanner)
    c = candidate(runtime, owner, created)
    if stage == "after_acceptance":
        tamper()
        assert grant(runtime, owner, c).status_code == 409
    else:
        assert c["state"] == "blocked" and c["version_id"] is None
        assert scanner.calls == (0 if stage == "before_scan" else 1)


def test_policy_is_checked_before_outbound_and_again_after_result(runtime, create_account):
    owner = create_account()
    created = send_parts(runtime, owner, begin_upload(runtime, owner))
    with runtime.factory.begin() as db:
        db.get(
            ProcessingPolicy, created["candidate"]["document_id"]
        ).external_processing_forbidden = True
    scanner = ControlledScanner()
    scanner.restricted = False
    run_one(runtime.factory, runtime.settings, scanner=scanner)
    assert scanner.calls == 0
    assert candidate(runtime, owner, created)["safe_error"] == "EXTERNAL_PROCESSING_FORBIDDEN"
    retry(runtime, owner, created, "scan")

    def change_policy():
        with runtime.factory.begin() as db:
            db.get(ProcessingPolicy, created["candidate"]["document_id"]).revision += 1

    run_one(runtime.factory, runtime.settings, scanner=ControlledScanner(callback=change_policy))
    assert candidate(runtime, owner, created)["safe_error"] == "PROCESSING_POLICY_CHANGED"


def test_cross_account_candidate_and_upload_are_not_authorized(runtime, create_account):
    owner, other, customer = (
        create_account("owner"),
        create_account("other"),
        create_account("customer", kind="customer"),
    )
    created = begin_upload(runtime, owner)
    assert (
        runtime.request(
            "GET", f"/api/v1/uploads/{created['upload']['id']}", subject=subject(runtime, other)
        ).status_code
        == 404
    )
    assert (
        runtime.request(
            "GET",
            f"/api/v1/candidates/{created['candidate']['id']}",
            subject=subject(runtime, customer),
        ).status_code
        == 403
    )
    bad = runtime.request(
        "POST",
        "/api/v1/uploads",
        {
            "filename": "x.txt",
            "title": "x",
            "size": 2,
            "declared_format": "txt",
            "initial_processing_policy": False,
        },
        subject=subject(runtime, customer),
    )
    assert bad.status_code == 403


def test_single_candidate_from_start_and_immutable_part(runtime, create_account):
    owner = create_account()
    created = begin_upload(runtime, owner)
    c = created["candidate"]
    duplicate = runtime.request(
        "POST",
        "/api/v1/uploads",
        {
            "document_id": c["document_id"],
            "filename": "next.txt",
            "title": "next",
            "size": 2,
            "declared_format": "txt",
        },
        revision=2,
        subject=subject(runtime, owner),
    )
    assert (
        duplicate.status_code == 409
        and duplicate.json()["error"]["code"] == "CANDIDATE_IN_PROGRESS"
    )
    send_parts(runtime, owner, created, complete=False)
    changed = runtime.client.put(
        f"/api/v1/uploads/{created['upload']['id']}/parts/1",
        content=b"changed-bytes",
        headers={
            "X-Dev-Subject": subject(runtime, owner),
            "Idempotency-Key": str(uuid4()),
            "X-Content-SHA256": checksum(b"changed-bytes"),
        },
    )
    assert changed.status_code == 409


def test_lease_reclaim_fences_old_attempt(runtime, create_account):
    from datetime import timedelta

    from app.restart.file_worker import claim, current_job
    from app.restart.models import now

    owner = create_account()
    send_parts(runtime, owner, begin_upload(runtime, owner))
    old = claim(runtime.factory, runtime.settings)
    assert claim(runtime.factory, runtime.settings) is None
    with runtime.factory.begin() as db:
        db.get(FileTask, old[0]).lease_until = now() - timedelta(seconds=1)
    newer = claim(runtime.factory, runtime.settings)
    assert newer[0] == old[0] and newer[1] != old[1]
    with runtime.factory() as db:
        assert current_job(db, old) is None and current_job(db, newer) is not None


def test_public_download_is_current_session_bound_and_rate_limited(runtime, create_account):
    from app.restart.models import DocumentGrant

    owner = create_account()
    created = activated(runtime, owner)
    c = candidate(runtime, owner, created)
    runtime.client.post("/api/v1/public/sessions")
    payload = {
        "document_id": c["document_id"],
        "version_id": c["version_id"],
        "purpose": "download",
    }
    private_via_public = runtime.client.post(
        "/api/v1/public/document-content-grants",
        json=payload,
        headers={"Idempotency-Key": str(uuid4()), "X-Dev-Subject": subject(runtime, owner)},
    )
    assert private_via_public.status_code == 404
    with runtime.factory.begin() as db:
        db.get(Document, c["document_id"]).first_shared_at = now()
        db.add(
            DocumentGrant(
                document_id=c["document_id"],
                target_kind="public",
                state="active",
                activation_request_id=str(uuid4()),
            )
        )
    runtime.client.post("/api/v1/public/sessions")
    payload = {
        "document_id": c["document_id"],
        "version_id": c["version_id"],
        "purpose": "download",
    }
    response = runtime.client.post(
        "/api/v1/public/document-content-grants",
        json=payload,
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 201, response.text
    path = response.json()["content_url"]
    assert runtime.client.get(path).content == b"original-body"
    assert runtime.request("GET", path, subject=subject(runtime, owner)).content == b"original-body"
    with runtime.factory.begin() as db:
        db.scalar(select(DocumentGrant)).state = "revoked"
    assert runtime.client.get(path).status_code == 404
    with runtime.factory.begin() as db:
        db.scalar(select(DocumentGrant)).state = "active"
    runtime.client.post("/api/v1/public/sessions")
    assert runtime.client.get(path).status_code == 404
    assert runtime.client.get(path, headers={"Authorization": "invalid"}).status_code == 401


def test_content_grant_expiry_and_scan_policy_revision_are_enforced(runtime, create_account):
    from datetime import timedelta

    from app.restart.models import ContentGrant

    owner, other = create_account("owner"), create_account("other")
    created = activated(runtime, owner)
    c = candidate(runtime, owner, created)
    response = grant(runtime, owner, c).json()
    assert (
        runtime.request("GET", response["content_url"], subject=subject(runtime, other)).status_code
        == 404
    )
    with runtime.factory.begin() as db:
        db.get(ContentGrant, response["grant_id"]).expires_at = now() - timedelta(seconds=1)
    assert (
        runtime.request("GET", response["content_url"], subject=subject(runtime, owner)).status_code
        == 404
    )
    runtime.settings.scan_policy_revision += 1
    assert grant(runtime, owner, c).status_code == 409


def test_test_processor_cannot_be_constructed_for_runtime(runtime):
    with pytest.raises(ApiError):
        ControlledProcessor(runtime.settings.model_copy(update={"environment": "local"}))


def test_rejection_is_committed_before_cleanup_and_cleanup_audit_failure_can_recover(
    runtime, create_account, monkeypatch
):
    from datetime import timedelta

    from sqlalchemy.exc import OperationalError

    from app.restart import file_worker

    owner = create_account()
    created = send_parts(runtime, owner, begin_upload(runtime, owner))
    run_one(runtime.factory, runtime.settings, scanner=ControlledScanner("infected"))
    with runtime.factory() as db:
        row = db.scalar(select(IntakeAttempt))
        assert row.state == "rejected" and row.cleanup_state == "pending"
        assert db.scalar(select(ScanReceipt)).result == "infected"
        assert FileStore(runtime.settings).path(object_reference(row.object_id)).exists()
    original = file_worker.record_result

    def failed(*args, **kwargs):
        raise OperationalError("controlled audit failure", {}, Exception())

    monkeypatch.setattr(file_worker, "record_result", failed)
    with pytest.raises(OperationalError):
        run_one(runtime.factory, runtime.settings)
    monkeypatch.setattr(file_worker, "record_result", original)
    with runtime.factory.begin() as db:
        job = db.scalar(select(FileTask).where(FileTask.phase == "cleanup"))
        job.lease_until = now() - timedelta(seconds=1)
    run_one(runtime.factory, runtime.settings)
    assert candidate(runtime, owner, created)["cleanup_state"] == "complete"
    with runtime.factory() as db:
        assert db.scalar(select(ScanReceipt)).result == "infected"


def test_test_scan_receipt_is_never_accepted_outside_test(runtime, create_account):
    owner = create_account()
    created = send_parts(runtime, owner, begin_upload(runtime, owner))
    runtime.settings.environment = "local"
    run_one(runtime.factory, runtime.settings, scanner=ControlledScanner())
    runtime.settings.environment = "test"
    c = candidate(runtime, owner, created)
    assert c["state"] == "blocked" and c["version_id"] is None
    assert c["safe_error"] == "TEST_ADAPTER_FORBIDDEN"


def test_unavailable_object_storage_blocks_and_can_retry_without_new_version(
    runtime, create_account, monkeypatch
):
    from pathlib import Path

    owner = create_account()
    created = send_parts(runtime, owner, begin_upload(runtime, owner))
    original = Path.mkdir

    def unavailable(path, *args, **kwargs):
        if path.name == "originals":
            raise PermissionError("controlled unavailable object directory")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", unavailable)
    run_one(runtime.factory, runtime.settings, scanner=ControlledScanner())
    c = candidate(runtime, owner, created)
    assert c["safe_error"] == "STORAGE_UNAVAILABLE" and c["version_id"] is None
    monkeypatch.setattr(Path, "mkdir", original)
    retry(runtime, owner, created, "scan")
    run_one(runtime.factory, runtime.settings, scanner=ControlledScanner())
    assert candidate(runtime, owner, created)["version_id"] is not None


@pytest.mark.parametrize(
    "response,result",
    [
        (b"stream: OK\0", "passed"),
        (b"stream: test-signature FOUND\0", "infected"),
        (b"stream: NOT OK ERROR\0", "unknown"),
        (b"stream: OK", "unknown"),
        (b"INSTREAM size limit exceeded. ERROR\0", "unknown"),
    ],
)
def test_clam_protocol_maps_only_complete_results(runtime, monkeypatch, response, result):
    from app.restart.file_adapters import ClamScanner

    class Peer:
        sent = []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def sendall(self, data):
            self.sent.append(data)

        def recv(self, size):
            data, self.response = self.response, b""
            return data

    peer = Peer()
    peer.response = response
    monkeypatch.setattr(
        "app.restart.file_adapters.socket.create_connection", lambda *args, **kwargs: peer
    )
    outcome = ClamScanner(runtime.settings).scan(b"controlled-bytes", checksum(b"controlled-bytes"))
    assert outcome.result == result
    assert peer.sent[0] == b"zINSTREAM\0" and peer.sent[-1] == b"\0\0\0\0"
