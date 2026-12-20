"""Ranking equivalence and integrity boundaries of request-local arithmetic reuse."""

import math
from types import SimpleNamespace as Record

import pytest
import retrieval_reference
from pydantic import SecretStr

from app.restart import embeddings, gpu_retrieval, knowledge
from app.restart.gpu_client import EMBED_PROFILE

pytestmark = pytest.mark.acceptance("QA01", "QA02", "INV01", "INV10")


def corpus(size=120, unique=17):
    bodies = [
        f"合成项目 青松 {i} owner LIN_XIAO，预算原值 {i % 7}。审批通过。"
        if i % 3
        else f"GPU 任务缓存 {i} 分钟；下载文件和 BGE 文档。"
        for i in range(unique)
    ] + ["", "...", "青松 青松 LIN_XIAO"]
    data = []
    for d in range(3):
        doc = Record(id=f"d{d}", title=f"青松 FILE {d}")
        version = Record(original_filename=f"example-{d}.txt")
        generation = Record(id=f"g{d}")
        rows = [
            Record(
                id=f"c{i:06}",
                ordinal=i,
                body=bodies[i % len(bodies)],
                quality="uncertain" if i % 9 == 0 else "reliable",
            )
            for i in range(d, size, 3)
        ]
        data.append((doc, version, generation, rows))
    return data


@pytest.mark.parametrize("mode", ["natural", "keyword", "filename"])
@pytest.mark.parametrize("query", ["青松 LIN_XIAO", "任务缓存", "FILE", "不存在", "...", ""])
@pytest.mark.parametrize("reliable", [False, True])
def test_ranked_matches_original_scores_order_and_identities(mode, query, reliable):
    data = corpus()
    expected = retrieval_reference.ranked(data, query, mode, reliable=reliable)
    assert knowledge.ranked(data, query, mode, reliable=reliable) == expected


def test_different_request_and_changed_body_do_not_reuse_statistics():
    data = corpus()
    knowledge.ranked(data, "青松", "natural")
    for _, _, _, rows in data:
        for row in rows:
            row.body = "新版本 kiwi 可用" if row.ordinal % 2 else "撤销旧文本"
    assert knowledge.ranked(data[:1], "kiwi", "natural") == retrieval_reference.ranked(
        data[:1], "kiwi", "natural"
    )
    assert knowledge.ranked(data, "青松", "natural") == []


def test_dense_repeated_and_unique_vectors_preserve_ties_and_top_boundary():
    data = corpus(200)
    shared = tuple([1.0] + [0.0] * 1023)
    different = tuple([0.5, math.sqrt(0.75)] + [0.0] * 1022)
    query = [1.0] + [0.0] * 1023
    vectors = [
        (
            (0, d, v, g, r),
            tuple(1.0 if i == r.ordinal else 0.0 for i in range(1024))
            if r.ordinal % 5 == 0
            else shared
            if r.ordinal % 3
            else different,
        )
        for d, v, g, rows in data
        for r in rows
    ]
    for limit in (1, 40, 200, 220):
        assert gpu_retrieval.dense_candidates(vectors, query, limit) == (
            retrieval_reference.dense_candidates(vectors, query, limit)
        )
    assert gpu_retrieval.dense_candidates([], query) == []


def signed_vector(settings, chunk, generation, vector):
    encoded = embeddings.encode(vector)
    source = embeddings.source_hash(chunk, generation)
    return Record(
        chunk_id=chunk.id,
        profile=EMBED_PROFILE,
        source_sha256=source,
        vector_b64=encoded,
        signature=embeddings.signature(settings, chunk.id, source, encoded),
    )


def test_decoded_reuse_never_skips_each_source_signature_or_profile_check():
    settings = Record(command_hmac_secret=SecretStr("synthetic-key-not-a-real-credential"))
    generation = Record(id="g1", version_id="v1", manifest_ref="m1")
    one, two = Record(id="c1", body="相同正文"), Record(id="c2", body="相同正文")
    vector = [1.0] + [0.0] * 1023
    a, b = [signed_vector(settings, c, generation, vector) for c in (one, two)]
    decoded = {}
    first = embeddings.verified(settings, a, one, generation, decoded=decoded)
    assert first == tuple(vector)
    assert embeddings.verified(settings, b, two, generation, decoded=decoded) is first
    b.signature = "0" * 64
    assert embeddings.verified(settings, b, two, generation, decoded=decoded) is None
    b = signed_vector(settings, two, generation, vector)
    two.body = "篡改正文"
    assert embeddings.verified(settings, b, two, generation, decoded=decoded) is None
    two.body = "相同正文"
    generation.version_id = "v2"
    assert embeddings.verified(settings, b, two, generation, decoded=decoded) is None
    generation.version_id = "v1"
    b.profile = "other-profile"
    assert embeddings.verified(settings, b, two, generation, decoded=decoded) is None


@pytest.mark.parametrize("value", [float("nan"), float("inf"), 0.0, 2.0])
def test_invalid_vectors_never_enter_request_reuse(value):
    settings = Record(command_hmac_secret=SecretStr("synthetic-key-not-a-real-credential"))
    generation = Record(id="g", version_id="v", manifest_ref="m")
    chunk = Record(id="c", body="合成资料")
    row = signed_vector(settings, chunk, generation, [value] + [0.0] * 1023)
    decoded = {}
    assert embeddings.verified(settings, row, chunk, generation, decoded=decoded) is None
    assert decoded == {}
