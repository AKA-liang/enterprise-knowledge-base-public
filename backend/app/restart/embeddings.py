"""Authenticated, local derived vectors. The GPU server keeps no corpus or authority."""

import base64
import hashlib
import hmac
import math
import struct

from sqlalchemy import or_, select

from app.restart import content, documents
from app.restart.control import verify_current
from app.restart.database import lock_installation
from app.restart.gpu_client import DIMENSIONS, EMBED_PROFILE, GPUUnavailable, compute, fingerprint
from app.restart.models import (
    ChunkEmbedding,
    Document,
    DocumentVersion,
    IndexGeneration,
    ParsedChunk,
    ProcessingPolicy,
    User,
)


def source_hash(chunk, generation):
    return fingerprint(
        [chunk.id, generation.id, generation.version_id, generation.manifest_ref, chunk.body]
    )


def signature(settings, chunk_id, source, encoded):
    return hmac.new(
        settings.command_hmac_secret.get_secret_value().encode(),
        fingerprint([EMBED_PROFILE, chunk_id, source, encoded]).encode(),
        hashlib.sha256,
    ).hexdigest()


def encode(vector):
    return base64.b64encode(struct.pack("<" + "f" * DIMENSIONS, *vector)).decode("ascii")


def verified(settings, row, chunk, generation, *, decoded=None):
    if (
        row is None
        or row.profile != EMBED_PROFILE
        or row.source_sha256 != source_hash(chunk, generation)
        or not hmac.compare_digest(
            row.signature, signature(settings, row.chunk_id, row.source_sha256, row.vector_b64)
        )
    ):
        return None
    # Each chunk still verifies its own source and signature before reuse. The
    # caller owns this request/batch-local map; no corpus survives across calls.
    if decoded is not None and row.vector_b64 in decoded:
        return decoded[row.vector_b64]
    try:
        data = base64.b64decode(row.vector_b64, validate=True)
        vector = struct.unpack("<" + "f" * DIMENSIONS, data)
        if (
            any(not math.isfinite(v) for v in vector)
            or not 0.98 <= sum(v * v for v in vector) <= 1.02
        ):
            return None
        if decoded is not None:
            decoded[row.vector_b64] = vector
        return vector
    except (ValueError, struct.error):
        return None


def ready_document(db, settings, identity):
    from app.restart.knowledge import generation_rows

    doc = db.get(Document, identity, populate_existing=True)
    if doc is None or doc.lifecycle != "available" or not doc.current_generation_id:
        return None
    owner = db.get(User, doc.maintainer_id, populate_existing=True) if doc.maintainer_id else None
    if owner is None or owner.status != "active":
        return None
    policy = db.get(ProcessingPolicy, doc.id, populate_existing=True)
    if (
        policy is None
        or policy.external_processing_forbidden
        and not settings.retrieval_restricted_service
    ):
        return None
    version = db.get(DocumentVersion, doc.current_version_id, populate_existing=True)
    generation = db.get(IndexGeneration, doc.current_generation_id, populate_existing=True)
    if (
        version is None
        or generation is None
        or generation.state != "ready"
        or generation.version_id != version.id
        or not generation.manifest_ref
        or not documents.safe_version(db, settings, version)
    ):
        return None
    content.read_verified(db, settings, version)
    rows = generation_rows(db, generation)
    if any(str(row.anchor.get("document_id")) != doc.id for row in rows):
        return None
    basis = (
        doc.id,
        doc.revision,
        doc.authorization_revision,
        version.id,
        generation.id,
        generation.manifest_ref,
        policy.revision,
    )
    return basis, generation, rows


def run_one(factory, settings):
    if settings.retrieval_mode != "spark":
        return False
    with factory() as db:
        verify_current(db, settings)
        incomplete = (
            select(ParsedChunk.id)
            .outerjoin(ChunkEmbedding, ChunkEmbedding.chunk_id == ParsedChunk.id)
            .where(
                ParsedChunk.generation_id == Document.current_generation_id,
                or_(ChunkEmbedding.chunk_id.is_(None), ChunkEmbedding.profile != EMBED_PROFILE),
            )
            .correlate(Document)
            .exists()
        )
        ids = list(
            db.scalars(
                select(Document.id)
                .join(DocumentVersion, Document.current_version_id == DocumentVersion.id)
                .where(Document.lifecycle == "available")
                .order_by(incomplete.desc(), DocumentVersion.created_at.desc(), Document.id)
            )
        )
    for identity in ids:
        with factory() as db:
            verify_current(db, settings)
            prepared = ready_document(db, settings, identity)
            if prepared is None:
                continue
            basis, generation, rows = prepared
            stored = {
                e.chunk_id: e
                for e in db.scalars(
                    select(ChunkEmbedding).where(ChunkEmbedding.chunk_id.in_([r.id for r in rows]))
                )
            }
            decoded = {}
            missing = [
                r
                for r in rows
                if r.body.strip()
                and verified(settings, stored.get(r.id), r, generation, decoded=decoded) is None
            ]
            if not missing:
                continue
            # Repeated schema/document lines share inference, but keep their own
            # authenticated chunk/version binding. Bound writes to keep the
            # installation lock short even for very repetitive documents.
            texts = list(dict.fromkeys(r.body for r in missing))[:32]
            selected = set(texts)
            pending = [
                (r.id, r.body, source_hash(r, generation)) for r in missing if r.body in selected
            ][:256]
            vectors = dict.fromkeys(texts)
        try:
            vectors.update(zip(texts, compute(settings, texts), strict=True))
        except GPUUnavailable as exc:
            if exc.code == "GPU_INPUT_LIMIT":
                # Preserve local retrieval for this document without starving
                # unrelated documents behind a permanently oversized input.
                continue
            raise
        # Do not retain a DB/authority lock during inference. A changed version,
        # policy, safety receipt or lifecycle discards the late derived result.
        with factory.begin() as db:
            lock_installation(db)
            verify_current(db, settings)
            current = ready_document(db, settings, identity)
            if current is None or current[0] != basis:
                return True
            rows = {r.id: r for r in current[2]}
            for chunk_id, _, source in pending:
                if chunk_id not in rows or source_hash(rows[chunk_id], current[1]) != source:
                    return True
            for chunk_id, body, source in pending:
                encoded = encode(vectors[body])
                db.merge(
                    ChunkEmbedding(
                        chunk_id=chunk_id,
                        profile=EMBED_PROFILE,
                        source_sha256=source,
                        vector_b64=encoded,
                        signature=signature(settings, chunk_id, source, encoded),
                    )
                )
        return True
    return False
