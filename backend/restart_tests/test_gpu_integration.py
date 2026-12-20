"""GPU protocol boundaries and authority invariants; no live network in these tests."""

from types import SimpleNamespace

import httpx
import pytest
from knowledge_fixtures import GroundedModel, ask, upload
from PIL import Image
from sqlalchemy import func, select
from test_domain_postgres import creator
from test_knowledge import read_run, search

from app.restart import chat_worker, embeddings, gpu_client, gpu_ocr, gpu_retrieval, knowledge
from app.restart.models import ChunkEmbedding, Document, Installation, ProcessingPolicy
from app.restart.parsing import NativeProcessor, ParseLimited

pytestmark = pytest.mark.acceptance("QA01", "QA02", "FMT03", "INV01", "INV10")
VECTOR = [1.0] + [0.0] * 1023


@pytest.fixture(params=["runtime", "postgres_runtime"])
def gpu_runtime(request):
    return request.getfixturevalue(request.param)


def configured(r, monkeypatch):
    r.settings.retrieval_mode = "spark"
    calls = []

    def compute(settings, texts, *, query=None):
        calls.append((list(texts), query))
        return [0.8] * len(texts) if query is not None else [VECTOR[:] for _ in texts]

    monkeypatch.setattr(embeddings, "compute", compute)
    monkeypatch.setattr(gpu_retrieval, "compute", compute)
    return calls


def test_vector_index_search_chat_and_cascade(gpu_runtime, monkeypatch):
    r = gpu_runtime
    owner = creator(r)("gpu-owner")
    uploaded = upload(r, owner)
    calls = configured(r, monkeypatch)
    assert embeddings.run_one(r.factory, r.settings)
    assert not embeddings.run_one(r.factory, r.settings)
    found = search(r, owner).json()
    assert (
        found["retrieval_status"] == "ready"
        and found["items"][0]["version_id"] == uploaded["version_id"]
    )
    run = ask(r, owner, uploaded["document_id"]).json()
    model = GroundedModel()
    before = len(calls)
    assert chat_worker.run_one(r.factory, r.settings, adapter=model)
    assert read_run(r, owner, run)["status"] == "completed"
    assert len(calls) == before + 2  # vector + rerank once; revalidation reuses the bound order
    with r.factory.begin() as db:
        knowledge.clear_document_content(db, uploaded["document_id"], [uploaded["version_id"]])
        knowledge.verify_cleared(db, uploaded["document_id"], [uploaded["version_id"]])
    with r.factory() as db:
        assert db.scalar(select(func.count()).select_from(ChunkEmbedding)) == 0


def test_restricted_and_other_users_content_never_sent(gpu_runtime, monkeypatch):
    r = gpu_runtime
    owner, other = creator(r)("gpu-owner"), creator(r)("gpu-other")
    one = upload(r, owner)
    upload(r, other, data="另一人的秘密文本".encode())
    calls = configured(r, monkeypatch)
    while embeddings.run_one(r.factory, r.settings):
        pass
    calls.clear()
    assert search(r, owner).json()["retrieval_status"] == "ready"
    assert all("另一人" not in t for texts, _ in calls for t in texts)
    with r.factory.begin() as db:
        policy = db.get(ProcessingPolicy, one["document_id"])
        policy.external_processing_forbidden = True
        policy.revision += 1
    calls.clear()
    result = search(r, owner).json()
    assert result["retrieval_status"] == "restricted" and result["items"]
    assert calls == []


def test_repeated_chunks_share_inference_with_individual_bindings(gpu_runtime, monkeypatch):
    r = gpu_runtime
    one = upload(r, creator(r)("gpu-owner"), data=("重复验收文本\n" * 70).encode())
    calls = configured(r, monkeypatch)
    assert embeddings.run_one(r.factory, r.settings)
    assert calls == [(["重复验收文本"], None)]
    assert not embeddings.run_one(r.factory, r.settings)
    with r.factory() as db:
        _, generation, rows = embeddings.ready_document(db, r.settings, one["document_id"])
        assert len(rows) == 70
        for row in rows:
            stored = db.get(ChunkEmbedding, row.id)
            assert embeddings.verified(r.settings, stored, row, generation) == tuple(VECTOR)


def test_pending_documents_precede_completed_generations(gpu_runtime, monkeypatch):
    r = gpu_runtime
    owner = creator(r)("gpu-owner")
    older = upload(r, owner, data="较早的资料".encode())
    newer = upload(r, owner, data="较新的资料".encode())
    calls = configured(r, monkeypatch)
    assert embeddings.run_one(r.factory, r.settings)
    assert calls[0][0] == ["较新的资料"]
    original = embeddings.ready_document
    visited = []

    def tracked(db, settings, identity):
        visited.append(identity)
        return original(db, settings, identity)

    monkeypatch.setattr(embeddings, "ready_document", tracked)
    assert embeddings.run_one(r.factory, r.settings)
    assert visited == [older["document_id"], older["document_id"]]
    assert newer["document_id"] not in visited


def test_index_late_policy_change_discards_vector(gpu_runtime, monkeypatch):
    r = gpu_runtime
    one = upload(r, creator(r)("gpu-owner"))
    configured(r, monkeypatch)

    def revoke(settings, texts, *, query=None):
        with r.factory.begin() as db:
            policy = db.get(ProcessingPolicy, one["document_id"])
            policy.external_processing_forbidden, policy.revision = True, policy.revision + 1
        return [VECTOR[:] for _ in texts]

    monkeypatch.setattr(embeddings, "compute", revoke)
    assert embeddings.run_one(r.factory, r.settings)
    with r.factory() as db:
        assert db.scalar(select(func.count()).select_from(ChunkEmbedding)) == 0


def test_oversized_input_does_not_starve_other_documents(gpu_runtime, monkeypatch):
    r = gpu_runtime
    owner = creator(r)("gpu-owner")
    normal = upload(r, owner, data="可索引文本".encode())
    upload(r, owner, data="超限示例".encode())
    configured(r, monkeypatch)

    def bounded(settings, texts, *, query=None):
        if "超限示例" in texts:
            raise gpu_client.GPUUnavailable("GPU_INPUT_LIMIT")
        return [VECTOR[:] for _ in texts]

    monkeypatch.setattr(embeddings, "compute", bounded)
    assert embeddings.run_one(r.factory, r.settings)
    assert not embeddings.run_one(r.factory, r.settings)
    with r.factory() as db:
        _, generation, rows = embeddings.ready_document(db, r.settings, normal["document_id"])
        assert db.scalar(select(func.count()).select_from(ChunkEmbedding)) == len(rows)
        assert all(
            embeddings.verified(r.settings, db.get(ChunkEmbedding, row.id), row, generation)
            for row in rows
        )


def test_search_late_revocation_rejects_before_rerank(gpu_runtime, monkeypatch):
    r = gpu_runtime
    owner = creator(r)("gpu-owner")
    one = upload(r, owner)
    configured(r, monkeypatch)
    embeddings.run_one(r.factory, r.settings)
    calls = []

    def revoke(settings, texts, *, query=None):
        calls.append(query)
        with r.factory.begin() as db:
            db.get(Document, one["document_id"]).lifecycle = "private_isolated"
            db.get(Installation, 1).revision += 1
        return [VECTOR]

    monkeypatch.setattr(gpu_retrieval, "compute", revoke)
    response = search(r, owner)
    assert response.status_code == 409
    assert calls == [None]


def test_unavailable_and_tampered_vectors_fall_back_visibly(gpu_runtime, monkeypatch):
    r = gpu_runtime
    owner = creator(r)("gpu-owner")
    upload(r, owner)
    configured(r, monkeypatch)
    embeddings.run_one(r.factory, r.settings)

    def unavailable(*args, **kwargs):
        raise gpu_client.GPUUnavailable("GPU_BUSY")

    monkeypatch.setattr(gpu_retrieval, "compute", unavailable)
    result = search(r, owner).json()
    assert result["retrieval_status"] == "unavailable" and result["items"]
    with r.factory.begin() as db:
        row = db.scalar(select(ChunkEmbedding))
        row.signature = "0" * 64
    assert search(r, owner).json()["retrieval_status"] == "partial"
    assert embeddings.run_one(r.factory, r.settings)


def test_busy_retry_recovers_and_rechecks_authority(gpu_runtime, monkeypatch):
    r = gpu_runtime
    owner = creator(r)("gpu-owner")
    one = upload(r, owner)
    configured(r, monkeypatch)
    embeddings.run_one(r.factory, r.settings)
    monkeypatch.setattr(gpu_retrieval, "sleep", lambda _: None)
    calls = []

    def busy_once(settings, texts, *, query=None):
        calls.append(query)
        if len(calls) == 1:
            raise gpu_client.GPUUnavailable("GPU_BUSY")
        return [0.8] * len(texts) if query is not None else [VECTOR[:] for _ in texts]

    monkeypatch.setattr(gpu_retrieval, "compute", busy_once)
    assert search(r, owner).json()["retrieval_status"] == "ready"
    assert len(calls) == 3
    calls.clear()

    def busy_after_revocation(settings, texts, *, query=None):
        calls.append(query)
        with r.factory.begin() as db:
            policy = db.get(ProcessingPolicy, one["document_id"])
            policy.external_processing_forbidden = True
            policy.revision += 1
        raise gpu_client.GPUUnavailable("GPU_BUSY")

    monkeypatch.setattr(gpu_retrieval, "compute", busy_after_revocation)
    assert search(r, owner).status_code == 409
    assert calls == [None]


@pytest.mark.parametrize(
    "change", ["request", "input", "profile", "device", "dimensions", "nonfinite"]
)
def test_model_responses_are_bound_and_finite(monkeypatch, change):
    def response(base, key, path, payload, timeout):
        value = {
            "schema_version": 1,
            "request_id": payload["request_id"],
            "profile": gpu_client.EMBED_PROFILE,
            "device": "cuda:0",
            "input_sha256": gpu_client.fingerprint({"texts": payload["texts"], "query": None}),
            "vectors": [VECTOR[:]],
        }
        if change == "dimensions":
            value["vectors"] = [[1.0]]
        elif change == "nonfinite":
            value["vectors"][0][1] = float("nan")
        else:
            value[
                {
                    "request": "request_id",
                    "input": "input_sha256",
                    "profile": "profile",
                    "device": "device",
                }[change]
            ] = "wrong"
        return value

    monkeypatch.setattr(gpu_client, "post", response)
    settings = SimpleNamespace(
        retrieval_base_url="http://model.invalid",
        retrieval_api_key="private",
        retrieval_timeout_seconds=1,
    )
    with pytest.raises(gpu_client.GPUUnavailable, match="GPU_RESPONSE_INVALID"):
        gpu_client.compute(settings, ["text"])


def test_transport_auth_limits_redirect_busy_timeout(monkeypatch):
    real_client = httpx.Client
    statuses = [302, 429, 401, 413]
    for status in statuses:

        def handle(request, status=status):
            assert request.headers["authorization"] == "Bearer private-test"
            return httpx.Response(status, headers={"location": "https://untrusted.invalid"})

        monkeypatch.setattr(
            gpu_client.httpx,
            "Client",
            lambda **kwargs: real_client(transport=httpx.MockTransport(handle), **kwargs),
        )
        expected = {429: "GPU_BUSY", 413: "GPU_INPUT_LIMIT"}.get(status, "GPU_UNAVAILABLE")
        with pytest.raises(gpu_client.GPUUnavailable, match=expected):
            gpu_client.post("http://configured.invalid", "private-test", "/v1/embeddings", {}, 1)
    monkeypatch.setattr(
        gpu_client.httpx,
        "Client",
        lambda **kwargs: real_client(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, content=b"x" * 101)),
            **kwargs,
        ),
    )
    with pytest.raises(gpu_client.GPUUnavailable, match="GPU_RESPONSE_INVALID"):
        gpu_client.post(
            "http://configured.invalid", "private-test", "/v1/embeddings", {}, 1, max_bytes=100
        )


@pytest.mark.parametrize("change", [None, "identity", "truncated", "model", "coordinate"])
def test_ocr_protocol_scales_original_coordinates_and_rejects_bad_evidence(monkeypatch, change):
    settings = SimpleNamespace(
        ocr_base_url="http://ocr.invalid",
        ocr_api_key="private",
        ocr_timeout_seconds=1,
        parser_max_units=1000,
        parser_max_text_chars=10000,
    )
    checks = []
    monkeypatch.setattr(gpu_ocr, "guard", lambda s: checks.append(True))

    def response(base, key, path, payload, timeout):
        sent = payload["image"]
        value = {
            "schema_version": 1,
            "request_id": payload["request_id"],
            "component": "ocr",
            "coordinate_space": "image_pixels",
            "image": {k: sent[k] for k in ("sha256", "width", "height")},
            "result": {
                "truncated": False,
                "texts": [
                    {
                        "text": "GPU 测试",
                        "score": 0.99,
                        "bbox": [0, 0, sent["width"], sent["height"]],
                    }
                ],
                "models": [
                    {"repository": repo, "revision": revision, "device": "cuda:0"}
                    for repo, revision in gpu_ocr.MODELS.items()
                ],
            },
        }
        if change == "identity":
            value["request_id"] = "wrong"
        if change == "truncated":
            value["result"]["truncated"] = True
        if change == "model":
            value["result"]["models"][0]["revision"] = "wrong"
        if change == "coordinate":
            value["result"]["texts"][0]["bbox"][2] += 1
        return value

    monkeypatch.setattr(gpu_ocr, "post", response)
    image = Image.new("RGB", (5000, 1000), "white")
    if change:
        with pytest.raises(ParseLimited):
            gpu_ocr.recognize(image, settings)
    else:
        regions, _ = gpu_ocr.recognize(image, settings)
        assert regions[0]["bbox"] == [0, 0, 5000, 1000]
        assert checks == [True, True]


def test_ocr_remote_requires_task_and_honors_restrictions(runtime):
    runtime.settings.ocr_mode = "spark"
    processor = NativeProcessor(runtime.settings)
    assert processor.restricted_for("text.md")
    assert not processor.restricted_for("scan.pdf")
    with pytest.raises(ParseLimited, match="OCR_CONTEXT_REQUIRED"):
        gpu_ocr.guard(SimpleNamespace())


def test_verified_pre_gpu_snapshot_restores_without_derived_vectors(runtime, monkeypatch, tmp_path):
    import json

    from test_personal_recovery import capture, target

    from app.restart import recovery
    from app.restart.backups import read_backup

    owner = creator(runtime)("legacy-owner")
    upload(runtime, owner)
    configured(runtime, monkeypatch)
    assert embeddings.run_one(runtime.factory, runtime.settings)
    backup_id = capture(runtime)
    manifest, blobs = read_backup(runtime.settings, backup_id)
    # Exercise conversion after the normal authenticated backup reader boundary.
    old = json.loads(blobs["database.json"])
    old.pop("chunk_embeddings")
    manifest["schema"] = "20261020_e002"
    blobs["database.json"] = json.dumps(old).encode()
    monkeypatch.setattr(recovery, "read_backup", lambda *_: (manifest, blobs))
    _, engine, factory, _ = target(runtime, tmp_path, backup_id)
    try:
        with factory() as db:
            assert db.scalar(select(func.count()).select_from(Document)) == 1
            assert db.scalar(select(func.count()).select_from(ChunkEmbedding)) == 0
    finally:
        engine.dispose()
