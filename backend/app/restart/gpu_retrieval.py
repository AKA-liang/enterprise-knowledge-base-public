"""Permission-first hybrid retrieval with explicit, bounded local fallback."""

from heapq import nsmallest
from time import sleep

from sqlalchemy import select

from app.core.errors import ApiError
from app.restart.context import refresh_context
from app.restart.embeddings import verified
from app.restart.gpu_client import GPUUnavailable, compute, fingerprint
from app.restart.models import ChunkEmbedding, ProcessingPolicy

PROFILE = "bm25-bge-m3-bge-reranker-v2-m3-v1"


def dense_candidates(vectors, query_vector, limit=40):
    scores = {}

    def scored():
        for match, vector in vectors:
            # verified() shares identical decoded bytes only within this request;
            # vectors retains each tuple, so its identity cannot be recycled here.
            identity = id(vector)
            if identity not in scores:
                scores[identity] = sum(a * b for a, b in zip(query_vector, vector, strict=True))
            yield scores[identity], *match[1:]

    return nsmallest(limit, scored(), key=lambda match: (-match[0], match[4].id))


def basis(db, ctx, data, query, reliable):
    policies = {d.id: db.get(ProcessingPolicy, d.id, populate_existing=True) for d, _, _, _ in data}
    return fingerprint(
        [
            ctx.user_id,
            ctx.visitor_session_id,
            ctx.access_revision,
            ctx.revision,
            sorted(ctx.department_ids),
            sorted(ctx.roles, key=str),
            query,
            reliable,
            [
                (
                    d.id,
                    d.revision,
                    d.authorization_revision,
                    v.id,
                    g.id,
                    g.manifest_ref,
                    policies[d.id].revision if policies[d.id] else None,
                )
                for d, v, g, _ in data
            ],
        ]
    )


def rank(
    db, settings, ctx, selection, data, query, mode, *, reliable=False, cache=None, network=True
):
    from app.restart.knowledge import eligible, ranked

    if mode != "natural" or settings.retrieval_mode != "spark" or not data:
        return ranked(data, query, mode, reliable=reliable), "local-char-bm25-v1", "local"
    key = basis(db, ctx, data, query, reliable)
    all_rows = {
        r.id: (0.0, d, v, g, r)
        for d, v, g, rows in data
        for r in rows
        if not reliable or r.quality == "reliable"
    }
    if cache and "basis" in cache:
        if cache["basis"] != key:
            raise ApiError(409, "ACCESS_CONTEXT_CHANGED", "Retrieval authority changed.")
        return (
            [(score, *all_rows[identity][1:]) for score, identity in cache["order"]],
            cache["profile"],
            cache["status"],
        )
    local = ranked(data, query, mode, reliable=reliable)
    if not network:
        return local, "local-char-bm25-v1", "unavailable"

    def check():
        db.expire_all()
        fresh_ctx, fresh_data = eligible(db, settings, refresh_context(db, ctx), selection)
        if basis(db, fresh_ctx, fresh_data, query, reliable) != key:
            raise ApiError(409, "ACCESS_CONTEXT_CHANGED", "Retrieval authority changed.")

    def infer(texts, *, query=None):
        for attempt in range(6):
            check()
            try:
                return compute(settings, texts, query=query)
            except GPUUnavailable as exc:
                # A busy response has not admitted inference. Recheck authority
                # before retrying so background indexing cannot force a stale send.
                if exc.code != "GPU_BUSY" or attempt == 5:
                    raise
                sleep(0.5)

    allowed = {
        d.id
        for d, _, _, _ in data
        if (p := db.get(ProcessingPolicy, d.id)) is not None
        and (not p.external_processing_forbidden or settings.retrieval_restricted_service)
    }
    rows = [m for m in all_rows.values() if m[1].id in allowed]
    stored = {
        e.chunk_id: e
        for e in db.scalars(
            select(ChunkEmbedding).where(ChunkEmbedding.chunk_id.in_([m[4].id for m in rows]))
        )
    }
    decoded = {}
    vectors = [
        (m, v)
        for m in rows
        if (v := verified(settings, stored.get(m[4].id), m[4], m[3], decoded=decoded)) is not None
    ]
    status, profile, matches = (
        "restricted" if not allowed else "partial",
        "local-char-bm25-v1",
        local,
    )
    try:
        if vectors:
            query_vector = infer([query])[0]
            check()
            dense = dense_candidates(vectors, query_vector)
            # RRF merges independent retrieval scores without treating BM25 as a
            # probability. Restricted documents retain their local ranking only.
            scores = {}
            for source in (local[:40], dense):
                for n, m in enumerate(source):
                    if m[1].id in allowed:
                        scores[m[4].id] = scores.get(m[4].id, 0) + 1 / (61 + n)
            candidates = sorted(scores, key=lambda identity: (-scores[identity], identity))[:32]
            values = infer([all_rows[i][4].body for i in candidates], query=query)
            check()
            matched_locally = {m[4].id for m in local}
            head = [
                (score, *all_rows[i][1:])
                for i, score in zip(candidates, values, strict=True)
                if score >= 0.1 or i in matched_locally
            ]
            head.sort(key=lambda m: (-m[0], m[4].id))
            included = {m[4].id for m in head}
            matches = head + [m for m in local if m[4].id not in included]
            profile = PROFILE
            status = "ready" if len(vectors) == len(all_rows) else "partial"
    except GPUUnavailable:
        check()
        matches, profile, status = local, "local-char-bm25-v1", "unavailable"
    if cache is not None:
        cache.update(
            basis=key, order=[(m[0], m[4].id) for m in matches], profile=profile, status=status
        )
    return matches, profile, status
