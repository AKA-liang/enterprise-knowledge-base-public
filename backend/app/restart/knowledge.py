"""Current-authority retrieval and history projection; stored answers are never a read grant."""

import math
import re
from collections import Counter

from sqlalchemy import delete, select

from app.core.errors import ApiError
from app.restart import content, documents
from app.restart.commands import decode_cursor, digest, encode_cursor
from app.restart.context import refresh_context
from app.restart.knowledge_schemas import CitationView, SearchHit, SearchPage, SegmentView
from app.restart.models import (
    AnswerSegment,
    ChatRun,
    Citation,
    Conversation,
    Document,
    DocumentVersion,
    IndexGeneration,
    ParsedChunk,
    ProcessingPolicy,
)
from app.restart.parsing import manifest

CHUNK_FIELDS = ("body", "anchor", "quality", "confidence", "table_data", "provenance")


def actor_key(ctx):
    return ctx.user_id or "visitor:" + ctx.visitor_session_id


def generation_rows(db, generation):
    rows = list(
        db.scalars(
            select(ParsedChunk)
            .where(ParsedChunk.generation_id == generation.id)
            .order_by(ParsedChunk.ordinal)
        )
    )
    values = [{field: getattr(row, field) for field in CHUNK_FIELDS} for row in rows]
    if not rows or generation.manifest_ref != manifest(values):
        raise ApiError(409, "INDEX_CONTENT_UNVERIFIED", "Parsed content needs verification.")
    for row in rows:
        if str(row.anchor.get("version_id")) != generation.version_id:
            raise ApiError(409, "INDEX_CONTENT_UNVERIFIED", "Parsed version binding differs.")
    return rows


def eligible(db, settings, ctx, selection):
    ctx = refresh_context(db, ctx)
    selected = [str(v) for v in selection.document_ids]
    docs = (
        [db.get(Document, i, populate_existing=True) for i in selected]
        if selected
        else list(
            db.scalars(
                select(Document).where(Document.lifecycle == "available").order_by(Document.id)
            )
        )
    )
    result = []
    for doc in docs:
        if doc is None or not documents.can_current(db, settings, ctx, doc):
            if selected:
                documents.unavailable()
            continue
        version = db.get(DocumentVersion, doc.current_version_id, populate_existing=True)
        generation = (
            db.get(IndexGeneration, doc.current_generation_id)
            if doc.current_generation_id
            else None
        )
        if not generation or generation.state != "ready" or generation.version_id != version.id:
            if selected:
                raise ApiError(409, "DOCUMENT_NOT_READY", "Selected content is not ready.")
            continue
        if not generation.manifest_ref:
            # B controlled readiness is not a real searchable index.
            if selected:
                raise ApiError(409, "DOCUMENT_NOT_READY", "Selected content is not indexed.")
            continue
        rows = generation_rows(db, generation)
        if any(str(r.anchor.get("document_id")) != doc.id for r in rows):
            raise ApiError(409, "INDEX_CONTENT_UNVERIFIED", "Parsed document binding differs.")
        content.read_verified(db, settings, version)
        result.append((doc, version, generation, rows))
    return ctx, result


def tokens(text):
    value = text.casefold()
    words = re.findall(r"[a-z0-9_]+|[\u3400-\u9fff]", value)
    chinese = re.findall(r"[\u3400-\u9fff]{2,}", value)
    return words + [s[n : n + 2] for s in chinese for n in range(len(s) - 1)]


def ranked(data, query, mode, *, reliable=False):
    folded_query = query.casefold()
    scores = {}
    if mode not in {"filename", "keyword"}:
        query_terms = set(tokens(query))
        bodies = Counter(
            row.body
            for _, _, _, rows in data
            for row in rows
            if not reliable or row.quality == "reliable"
        )
        frequencies, statistics, total_length = Counter(), {}, 0
        for body, copies in bodies.items():
            values = tokens(body)
            counts = Counter(term for term in values if term in query_terms)
            statistics[body] = counts, len(values)
            total_length += len(values) * copies
            for term in counts:
                frequencies[term] += copies
        count = bodies.total()
        average_length = total_length / max(1, count) or 1
        inverse = {
            t: math.log(1 + (count - frequencies[t] + 0.5) / (frequencies[t] + 0.5))
            for t in query_terms
        }
        # This request already contains only currently verified, authorized rows.
        # Repeated text shares arithmetic, not identity, access or citation state.
        for body, (counts, length) in statistics.items():
            scores[body] = sum(
                inverse[t]
                * counts[t]
                * 2.2
                / (counts[t] + 1.2 * (0.25 + 0.75 * length / average_length))
                for t in query_terms
                if counts[t]
            )
    candidates = []
    for doc, version, generation, rows in data:
        if mode == "filename":
            if (
                folded_query in (version.original_filename or "").casefold()
                or folded_query in (doc.title or "").casefold()
            ):
                candidates.append((1.0, doc, version, generation, None))
            continue
        for row in rows:
            if reliable and row.quality != "reliable":
                continue
            text = row.body
            if mode == "keyword":
                score = float(text.casefold().count(folded_query))
            else:
                score = scores[text]
            if score > 0:
                candidates.append((score, doc, version, generation, row))
    return sorted(candidates, key=lambda x: (-x[0], x[1].id, x[4].ordinal if x[4] else -1))


def search(db, settings, ctx, payload):
    from app.restart.sources import document_status
    from app.restart.web import provenance

    ctx, data = eligible(db, settings, ctx, payload.selection)
    basis = {
        "actor": actor_key(ctx),
        "access": ctx.access_revision,
        "revision": ctx.revision,
        "query": digest(settings, payload.model_copy(update={"cursor": None})),
    }
    after = decode_cursor(settings, payload.cursor, basis) if payload.cursor else None
    from app.restart.gpu_retrieval import rank

    matches, profile, status = rank(
        db, settings, ctx, payload.selection, data, payload.query, payload.match_mode
    )
    start = 0
    if after:
        indices = [i for i, m in enumerate(matches) if (m[4].id if m[4] else m[1].id) == after]
        if not indices:
            raise ApiError(409, "ACCESS_CONTEXT_CHANGED", "Search results changed.")
        start = indices[0] + 1
    chosen = matches[start : start + settings.search_page_size]
    items = [
        SearchHit(
            document_id=d.id,
            version_id=v.id,
            generation_id=g.id,
            chunk_id=c.id if c else None,
            title=d.title or "",
            filename=v.original_filename or "",
            text=c.body if c else "",
            quality=c.quality if c else "reliable",
            anchor=c.anchor if c else None,
            table_data=c.table_data if c else None,
            source_sync=document_status(db, d.id),
            web_source=provenance(db, d.id, v.id),
        )
        for _, d, v, g, c in chosen
    ]
    cursor = (
        encode_cursor(
            settings, {**basis, "last_id": chosen[-1][4].id if chosen[-1][4] else chosen[-1][1].id}
        )
        if chosen and start + len(chosen) < len(matches)
        else None
    )
    return SearchPage(
        items=items, next_cursor=cursor, retrieval_profile=profile, retrieval_status=status
    )


def owned_conversation(db, ctx, identity):
    row = db.get(Conversation, identity, populate_existing=True)
    if row is None or row.actor_key != actor_key(ctx):
        documents.unavailable()
    return row


def source_chunk(db, settings, ctx, identity, *, historical=False):
    if historical:
        citation = db.get(Citation, identity)
        if citation is None or citation.record_snapshot_id:
            documents.unavailable()
        view = citation_view(db, settings, ctx, citation)
        if view.visibility != "visible":
            documents.unavailable()
        chunk = db.get(ParsedChunk, citation.chunk_id)
    else:
        chunk = db.get(ParsedChunk, identity)
        if chunk is None:
            documents.unavailable()
    generation = db.get(IndexGeneration, chunk.generation_id)
    version = db.get(DocumentVersion, generation.version_id)
    doc = db.get(Document, version.document_id, populate_existing=True)
    if not historical and (
        not documents.can_current(db, settings, ctx, doc)
        or doc.current_version_id != version.id
        or doc.current_generation_id != generation.id
    ):
        documents.unavailable()
    generation_rows(db, generation)
    content.read_verified(db, settings, version)
    return SearchHit(
        document_id=doc.id,
        version_id=version.id,
        generation_id=generation.id,
        chunk_id=chunk.id,
        title=version.display_title,
        filename=version.original_filename,
        text=chunk.body,
        quality=chunk.quality,
        anchor=chunk.anchor,
        table_data=chunk.table_data,
    )


def source_image(db, settings, source):
    import io

    from PIL import Image

    from app.restart.models import DocumentVersion

    data = content.read_verified(db, settings, db.get(DocumentVersion, str(source.version_id)))
    anchor = source.anchor
    if anchor.kind == "pdf_page":
        import pymupdf

        with pymupdf.open(stream=data, filetype="pdf") as pdf:
            page = pdf[anchor.page - 1]
            scale = anchor.preview_scale
            if page.rect.width * page.rect.height * scale * scale > 16000000:
                raise ApiError(
                    409, "PREVIEW_RESOURCE_LIMIT", "This source page exceeds preview limits."
                )
            return page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False).tobytes("png")
    if anchor.kind == "image_region":
        with Image.open(io.BytesIO(data)) as image:
            frame = int(anchor.image_ref.rsplit(":", 1)[-1])
            image.seek(frame - 1)
            output = io.BytesIO()
            image.convert("RGB").save(output, format="PNG")
            return output.getvalue()
    raise ApiError(409, "SOURCE_IMAGE_UNAVAILABLE", "This source is shown as positioned text.")


def owned_run(db, ctx, identity):
    row = db.get(ChatRun, identity, populate_existing=True)
    if row is None:
        documents.unavailable()
    owned_conversation(db, ctx, row.conversation_id)
    return row


def citation_allowed(db, settings, ctx, row):
    if row.web_result_id:
        from app.restart.web import owned_result

        if ctx.kind != "employee":
            return False
        try:
            owned_result(db, ctx.user_id, row.web_result_id)
            return True
        except ApiError:
            return False
    if row.record_snapshot_id:
        from app.restart import business

        try:
            view = business.citation_view(db, settings, ctx, row)
            return set(row.field_codes or []) <= set(view.allowed_fields) | set(
                view.allowed_provenance
            )
        except ApiError as exc:
            if exc.code in {"RESOURCE_NOT_FOUND", "CUSTOMER_FIELDS_UNAVAILABLE"}:
                return False
            raise
    doc = db.get(Document, row.document_id, populate_existing=True)
    version = db.get(DocumentVersion, row.version_id, populate_existing=True)
    if row.cleared or not doc or not version or not documents.safe_version(db, settings, version):
        return False
    if documents.can_current(db, settings, ctx, doc):
        return True
    return documents.history_allowed(db, ctx, doc)


def citation_view(db, settings, ctx, row):
    owned_run(db, ctx, row.run_id)
    if row.cleared:
        return CitationView(
            citation_id=row.id,
            visibility="cleared",
            source_kind="web"
            if row.web_result_id
            else "business"
            if row.record_snapshot_id
            else "document",
        )
    if row.web_result_id:
        if not citation_allowed(db, settings, ctx, row):
            return CitationView(citation_id=row.id, source_kind="web", visibility="restricted")
        from app.restart.web import owned_result
        from app.restart.web_schemas import WebResultView

        result = owned_result(db, ctx.user_id, row.web_result_id)
        return CitationView(
            citation_id=row.id,
            source_kind="web",
            visibility="visible",
            title=result.title,
            text=result.snippet,
            web_result=WebResultView.model_validate(result, from_attributes=True).model_dump(
                mode="json"
            ),
        )
    if not citation_allowed(db, settings, ctx, row):
        return CitationView(
            citation_id=row.id,
            source_kind="business" if row.record_snapshot_id else "document",
            visibility="restricted",
        )
    if row.record_snapshot_id:
        from app.restart import business

        view = business.citation_view(db, settings, ctx, row)
        return CitationView(
            citation_id=row.id,
            source_kind="business",
            visibility="visible",
            record_ref=row.record_snapshot_id,
            business_record=view.model_dump(mode="json"),
            text=__import__("json").dumps(
                {**view.allowed_fields, **view.allowed_provenance}, ensure_ascii=False
            ),
            newer_version_available=view.newer_version_available,
        )
    chunk = db.get(ParsedChunk, row.chunk_id) if row.chunk_id else None
    if chunk is None or chunk.quality != "reliable":
        return CitationView(citation_id=row.id, visibility="restricted")
    generation = db.get(IndexGeneration, chunk.generation_id)
    if (
        generation is None
        or generation.version_id != row.version_id
        or str(chunk.anchor.get("document_id")) != row.document_id
        or str(chunk.anchor.get("version_id")) != row.version_id
    ):
        raise ApiError(409, "INDEX_CONTENT_UNVERIFIED", "Citation source identity differs.")
    generation_rows(db, generation)
    version = db.get(DocumentVersion, row.version_id)
    content.read_verified(db, settings, version)
    doc = db.get(Document, row.document_id)
    from app.restart.web import provenance

    return CitationView(
        citation_id=row.id,
        visibility="visible",
        document_id=doc.id,
        version_id=version.id,
        title=version.display_title,
        text=chunk.body,
        anchor=chunk.anchor,
        table_data=chunk.table_data,
        newer_version_available=doc.current_version_id != version.id,
        web_source=provenance(db, doc.id, version.id),
    )


def run_view(db, settings, ctx, row):
    from app.restart.knowledge_schemas import ChatRunView

    citations = {
        c.id: citation_view(db, settings, ctx, c)
        for c in db.scalars(select(Citation).where(Citation.run_id == row.id).order_by(Citation.id))
    }
    segments = []
    for s in db.scalars(
        select(AnswerSegment).where(AnswerSegment.run_id == row.id).order_by(AnswerSegment.ordinal)
    ):
        cleared = s.cleared or any(citations[i].visibility == "cleared" for i in s.source_ids)
        hidden = (
            s.kind == "excerpt" or any(citations[i].source_kind == "business" for i in s.source_ids)
        ) and any(citations[i].visibility != "visible" for i in s.source_ids)
        segments.append(
            SegmentView(
                segment_id=s.id,
                kind=s.kind,
                source_refs=s.source_ids,
                visibility="cleared" if cleared else "hidden" if hidden else "visible",
                text=None if cleared or hidden else s.body,
                reason_code="PERSONAL_CONTENT_CLEARED"
                if cleared
                else "SOURCE_ACCESS_REVOKED"
                if hidden
                else None,
            )
        )
    return ChatRunView(
        run_id=row.id,
        message_id=row.id,
        conversation_id=row.conversation_id,
        status=row.state,
        safe_error=row.safe_error,
        question=row.question,
        segments=segments,
        citations=list(citations.values()),
    )


def clear_document_content(db, document_id, version_ids):
    from app.restart.web import clear_document

    clear_document(db, document_id)
    citations = list(db.scalars(select(Citation).where(Citation.document_id == document_id)))
    ids = {c.id for c in citations}
    runs = {c.run_id for c in citations}
    for s in db.scalars(select(AnswerSegment)):
        if ids.intersection(s.source_ids):
            s.body, s.cleared = None, True
    for row in db.scalars(select(ChatRun)):
        if row.id in runs or any(p.get("document_id") == document_id for p in row.plan):
            runs.add(row.id)
            row.web_choice = {"enabled": False}
            row.question, row.plan = None, []
            row.selection = {"mode": "documents", "document_ids": []}
            if row.state in {"queued", "running"}:
                row.state, row.safe_error, row.token = (
                    "context_changed",
                    "PERSONAL_CONTENT_CLEARED",
                    None,
                )
        elif document_id in row.selection.get("document_ids", []):
            runs.add(row.id)
            row.web_choice = {"enabled": False}
            row.question, row.selection = None, {"mode": "documents", "document_ids": []}
            row.state, row.safe_error, row.token = (
                "context_changed",
                "PERSONAL_CONTENT_CLEARED",
                None,
            )
    from app.restart.web import clear_run_context

    clear_run_context(db, runs)
    for citation in citations:
        citation.cleared, citation.chunk_id = True, None
    db.flush()
    generations = list(
        db.scalars(select(IndexGeneration).where(IndexGeneration.version_id.in_(version_ids)))
    )
    for generation in generations:
        db.execute(delete(ParsedChunk).where(ParsedChunk.generation_id == generation.id))
        generation.state, generation.manifest_ref = "retired", None


def verify_cleared(db, document_id, version_ids):
    from app.restart.web_models import WebCapture

    if any(
        c.source_url or c.result_id or c.evidence
        for c in db.scalars(select(WebCapture).where(WebCapture.document_id == document_id))
    ):
        raise ApiError(503, "PURGE_VERIFICATION_FAILED", "Saved web provenance remains.")
    if db.scalar(
        select(ParsedChunk.id)
        .join(IndexGeneration)
        .where(IndexGeneration.version_id.in_(version_ids))
        .limit(1)
    ):
        raise ApiError(503, "PURGE_VERIFICATION_FAILED", "Parsed content remains.")
    citations = list(db.scalars(select(Citation).where(Citation.document_id == document_id)))
    ids, runs = {c.id for c in citations}, {c.run_id for c in citations}
    from app.restart.web import verify_cleared_context

    verify_cleared_context(db, runs)
    if any(not c.cleared or c.chunk_id for c in citations):
        raise ApiError(503, "PURGE_VERIFICATION_FAILED", "Source content links remain.")
    if any(
        s.body or not s.cleared
        for s in db.scalars(select(AnswerSegment))
        if ids.intersection(s.source_ids)
    ):
        raise ApiError(503, "PURGE_VERIFICATION_FAILED", "Associated answer content remains.")
    if any(
        (r.id in runs and r.question)
        or any(p.get("document_id") == document_id for p in r.plan)
        or document_id in r.selection.get("document_ids", [])
        for r in db.scalars(select(ChatRun))
    ):
        raise ApiError(503, "PURGE_VERIFICATION_FAILED", "Associated chat context remains.")


def document_processing_plan(db, settings, ctx, selection, question, adapter):
    ctx, data = eligible(db, settings, ctx, selection)
    from app.restart.gpu_retrieval import rank

    matches, _, _ = rank(
        db,
        settings,
        ctx,
        selection,
        data,
        question,
        "natural",
        reliable=True,
        cache=getattr(adapter, "retrieval_cache", None),
        network=False,
    )
    relevant = {d.id for _, d, _, _, _ in matches}
    if selection.mode == "documents":
        relevant |= {d.id for d, _, _, _ in data}
    plan = []
    for d, v, g, _ in data:
        if d.id not in relevant:
            continue
        p = db.get(ProcessingPolicy, d.id, populate_existing=True)
        if p is None or (p.external_processing_forbidden and not adapter.restricted):
            raise ApiError(
                403, "EXTERNAL_PROCESSING_FORBIDDEN", "No compatible processing service."
            )
        plan.append(
            {
                "document_id": d.id,
                "version_id": v.id,
                "generation_id": g.id,
                "manifest": g.manifest_ref,
                "revision": d.revision,
                "authorization_revision": d.authorization_revision,
                "policy_revision": p.revision,
                "actor_access_revision": ctx.access_revision,
                "actor_departments": sorted(ctx.department_ids),
                "actor_roles": [list(r) for r in sorted(ctx.roles)],
            }
        )
    evidence, size = [], 0
    for _, doc, version, generation, chunk in matches:
        if size + len(chunk.body) > settings.chat_max_evidence_chars:
            continue
        evidence.append(
            {
                "ref": chunk.id,
                "document_id": doc.id,
                "version_id": version.id,
                "generation_id": generation.id,
                "text": chunk.body,
                "table_data": chunk.table_data,
                "anchor": chunk.anchor,
            }
        )
        size += len(chunk.body)
        if len(evidence) >= 16:
            break
    return plan, evidence


def processing_plan(
    db,
    settings,
    ctx,
    selection,
    question,
    adapter,
    *,
    scope="documents",
    source_choice=None,
    web_run_id=None,
):
    # A model only chooses source categories. It receives no raw fields or titles
    # in this routing step and cannot name an object, SQL table or authorization.
    choice = "documents"
    if selection.mode != "documents" and ctx.kind != "visitor":
        if scope == "business":
            choice = "business"
        elif scope == "auto":
            from app.restart.business import authorized
            from app.restart.source_models import BusinessObject

            has_business = any(authorized(db, ctx, o) for o in db.scalars(select(BusinessObject)))
            if has_business:
                choice = source_choice or adapter.select_sources(question)
    if choice not in {"documents", "business", "both"}:
        raise ApiError(503, "MODEL_RESPONSE_INVALID", "Invalid source choice.")
    adapter.last_source_choice = choice
    evidence_settings = (
        settings.model_copy(
            update={"chat_max_evidence_chars": settings.chat_max_evidence_chars // 2}
        )
        if choice == "both"
        else settings
    )
    plan, evidence = [], []
    if choice in {"documents", "both"}:
        plan, evidence = document_processing_plan(
            db, evidence_settings, ctx, selection, question, adapter
        )
    if choice in {"business", "both"}:
        from app.restart.business import processing_plan as business_plan

        extra_plan, extra_evidence = business_plan(db, evidence_settings, ctx, question, adapter)
        plan += extra_plan
        evidence += extra_evidence
    if web_run_id:
        from app.restart.web import evidence as web_evidence

        extra = web_evidence(db, ctx, web_run_id)
        # Preserve a bounded place for each explicitly requested source category.
        evidence = evidence[: 16 - len(extra)]
        size = sum(len(e["text"]) for e in evidence)
        for item in extra:
            if size + len(item["text"]) > settings.chat_max_evidence_chars:
                raise ApiError(409, "WEB_EVIDENCE_LIMIT", "Requested web evidence exceeds context.")
            evidence.append(item)
            size += len(item["text"])
        plan += [
            {
                "web_result_id": e["ref"],
                "text_sha256": __import__("hashlib").sha256(e["text"].encode()).hexdigest(),
            }
            for e in extra
        ]
    return plan, evidence
