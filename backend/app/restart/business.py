"""Object authorization precedes field projection, filtering, pagination and model use."""

import json

from sqlalchemy import select

from app.core.errors import ApiError
from app.restart import documents
from app.restart.business_schemas import BusinessObjectView, CustomerFieldsView, RecordView
from app.restart.commands import decode_cursor, digest, encode_cursor
from app.restart.context import refresh_context
from app.restart.models import CustomerUnit, Department, Document, User
from app.restart.source_models import (
    BusinessDocumentLink,
    BusinessGrant,
    BusinessObject,
    BusinessProcessingPolicy,
    BusinessType,
    CustomerFieldPolicy,
    RecordSnapshot,
    SourceConnection,
    SourceIdentity,
    SourceSyncRun,
)

PROVENANCE = {"source_name", "business_key", "source_version", "source_updated_at", "synced_at"}


def require_admin(db, ctx):
    ctx = refresh_context(db, ctx)
    if ctx.kind != "employee" or not ctx.has_role("company_knowledge_admin"):
        raise ApiError(403, "ACTION_FORBIDDEN", "Company knowledge administration is required.")
    return ctx


def target_valid(db, kind, identity):
    model = {
        "department": Department,
        "employee": User,
        "customer_unit": CustomerUnit,
        "customer_account": User,
    }.get(kind)
    if kind == "company":
        return identity is None
    row = db.get(model, identity, populate_existing=True) if model and identity else None
    return bool(
        row
        and row.status == "active"
        and (
            model is not User
            or row.account_kind == ("employee" if kind == "employee" else "customer")
        )
    )


def authorized(db, ctx, obj):
    if ctx.kind == "visitor" or not obj:
        return False
    for g in db.scalars(
        select(BusinessGrant).where(
            BusinessGrant.object_id == obj.id, BusinessGrant.state == "active"
        )
    ):
        if not target_valid(db, g.target_kind, g.target_id):
            continue
        if ctx.kind == "employee" and (
            g.target_kind == "company"
            or g.target_kind == "department"
            and g.target_id in ctx.department_ids
            or g.target_kind == "employee"
            and g.target_id == ctx.user_id
        ):
            return True
        if ctx.kind == "customer" and (
            g.target_kind == "customer_unit"
            and g.target_id == ctx.customer_unit_id
            or g.target_kind == "customer_account"
            and g.target_id == ctx.user_id
        ):
            return True
    return False


def allowed_codes(db, ctx, obj):
    typ = db.get(BusinessType, obj.type_id, populate_existing=True)
    fields = set(typ.field_registry)
    if ctx.kind == "customer":
        policy = db.get(CustomerFieldPolicy, typ.id, populate_existing=True)
        fields &= set(policy.allowed_field_codes if policy else [])
        if not fields:
            raise ApiError(
                403, "CUSTOMER_FIELDS_UNAVAILABLE", "This object type has no customer query fields."
            )
    return fields


def accessible(db, ctx, obj):
    identity = db.get(SourceIdentity, obj.identity_id, populate_existing=True) if obj else None
    return bool(
        obj
        and authorized(db, ctx, obj)
        and obj.query_state == "available"
        and identity
        and identity.source_state == "active"
        and obj.current_snapshot_id
    )


def project(db, settings, ctx, snapshot, field_codes=None):
    obj = db.get(BusinessObject, snapshot.object_id, populate_existing=True)
    if not accessible(db, ctx, obj):
        documents.unavailable()
    codes = allowed_codes(db, ctx, obj)
    if field_codes is not None:
        codes &= set(field_codes)
    identity = db.get(SourceIdentity, obj.identity_id)
    connection = db.get(SourceConnection, identity.connection_id)
    run = db.get(SourceSyncRun, snapshot.run_id)
    provenance = {
        "source_name": connection.name,
        "business_key": identity.external_key,
        "source_version": run.source_version_key,
        "source_updated_at": run.source_updated_at.isoformat(),
        "synced_at": run.ready_at.isoformat() if run.ready_at else None,
    }
    typ = db.get(BusinessType, obj.type_id)
    fields = {
        k: v
        for k, v in snapshot.raw_fields.items()
        if k in codes and typ.field_registry[k]["type"] != "attachments"
    }
    links = []
    for link in db.scalars(
        select(BusinessDocumentLink).where(BusinessDocumentLink.snapshot_id == snapshot.id)
    ):
        doc = db.get(Document, link.document_id, populate_existing=True)
        if link.field_code in codes and doc and documents.can_current(db, settings, ctx, doc):
            links.append(
                {
                    "field_code": link.field_code,
                    "document_id": doc.id,
                    "version_id": doc.current_version_id,
                    "title": doc.title or "",
                }
            )
    return RecordView(
        object_ref=obj.id,
        record_ref=snapshot.id,
        allowed_fields=fields,
        allowed_provenance={k: v for k, v in provenance.items() if k in codes},
        document_links=links,
        newer_version_available=obj.current_snapshot_id != snapshot.id,
        sync_error=identity.safe_error or connection.safe_error,
    )


def query(db, settings, ctx, payload):
    from app.restart.business_schemas import RecordPage

    ctx = refresh_context(db, ctx)
    if ctx.kind == "visitor":
        raise ApiError(
            403, "BUSINESS_QUERY_FORBIDDEN", "Business queries require a current account."
        )
    selected = set(str(i) for i in payload.object_ids)
    objects = list(db.scalars(select(BusinessObject).order_by(BusinessObject.id)))
    if selected and any(not authorized(db, ctx, db.get(BusinessObject, i)) for i in selected):
        documents.unavailable()
    objects = [o for o in objects if (not selected or o.id in selected) and accessible(db, ctx, o)]
    rows = []
    for obj in objects:
        typ = db.get(BusinessType, obj.type_id)
        if payload.type_code and typ.code != payload.type_code:
            continue
        allowed = allowed_codes(db, ctx, obj)
        requested = {f.field for f in payload.filters} | (
            {payload.sort.field} if payload.sort else set()
        )
        if not requested <= allowed or (
            payload.field_codes is not None
            and not set(payload.field_codes) <= set(typ.field_registry)
        ):
            raise ApiError(
                400,
                "BUSINESS_FIELD_FORBIDDEN",
                "An unregistered or unavailable field was requested.",
            )
        snapshot = db.get(RecordSnapshot, obj.current_snapshot_id, populate_existing=True)
        view = project(db, settings, ctx, snapshot, payload.field_codes)
        # Conditions use the complete authorized projection, never hidden raw values.
        full = project(db, settings, ctx, snapshot)
        values = {**full.allowed_fields, **full.allowed_provenance}

        def matches(condition, values=values):
            value, wanted = values.get(condition.field), condition.value
            try:
                if value is None and condition.op in {"contains", "range"}:
                    return False
                if condition.op == "eq":
                    return type(value) is type(wanted) and value == wanted
                if condition.op == "in" and isinstance(wanted, list):
                    return any(type(value) is type(w) and value == w for w in wanted)
                if (
                    condition.op == "contains"
                    and isinstance(value, str)
                    and isinstance(wanted, str)
                ):
                    return wanted.casefold() in value.casefold()
                if condition.op == "range" and isinstance(wanted, list) and len(wanted) == 2:
                    return value is not None and wanted[0] <= value <= wanted[1]
            except TypeError:
                pass
            raise ApiError(
                400, "INVALID_BUSINESS_FILTER", "The field and filter values are incompatible."
            )

        if all(matches(c) for c in payload.filters):
            rows.append((view, values))
    if payload.sort:
        # Registry types are validated at intake; nulls have a deterministic position.
        try:
            rows.sort(
                key=lambda pair: (
                    pair[1].get(payload.sort.field) is None,
                    pair[1].get(payload.sort.field),
                    str(pair[0].object_ref),
                ),
                reverse=payload.sort.descending,
            )
        except TypeError:
            raise ApiError(
                400,
                "INVALID_BUSINESS_FILTER",
                "Select compatible registered field types for sorting.",
            ) from None
    basis = {
        "actor": ctx.user_id,
        "revision": ctx.revision,
        "access": ctx.access_revision,
        "query": digest(settings, payload.model_copy(update={"cursor": None})),
    }
    after = decode_cursor(settings, payload.cursor, basis) if payload.cursor else None
    if after:
        positions = [i for i, (v, _) in enumerate(rows) if str(v.record_ref) == after]
        if not positions:
            raise ApiError(409, "ACCESS_CONTEXT_CHANGED", "The record context changed.")
        rows = rows[positions[0] + 1 :]
    more = len(rows) > payload.limit
    chosen = [v for v, _ in rows[: payload.limit]]
    return RecordPage(
        items=chosen,
        has_more=more,
        next_cursor=encode_cursor(settings, {**basis, "last_id": str(chosen[-1].record_ref)})
        if more
        else None,
    )


def object_view(db, obj):
    policy = db.get(BusinessProcessingPolicy, obj.id)
    return BusinessObjectView(
        id=obj.id,
        type_id=obj.type_id,
        source_identity_ref=obj.identity_id,
        query_state=obj.query_state,
        revision=obj.revision,
        grants=[
            {"kind": g.target_kind, "id": g.target_id}
            for g in db.scalars(
                select(BusinessGrant).where(
                    BusinessGrant.object_id == obj.id, BusinessGrant.state == "active"
                )
            )
        ],
        external_processing_forbidden=policy.external_processing_forbidden,
        sync_error=db.get(SourceIdentity, obj.identity_id).safe_error,
    )


def fields_view(db, typ):
    row = db.get(CustomerFieldPolicy, typ.id)
    return CustomerFieldsView(
        type_id=typ.id,
        allowed_field_codes=row.allowed_field_codes if row else [],
        revision=row.revision if row else 0,
    )


def processing_plan(db, settings, ctx, question, adapter):
    from app.restart.business_schemas import RecordQuery

    ctx = refresh_context(db, ctx)
    views, cursor = [], None
    while True:
        page = query(db, settings, ctx, RecordQuery(limit=50, cursor=cursor))
        views.extend(page.items)
        cursor = page.next_cursor
        if not cursor:
            break
    from collections import Counter

    from app.restart.knowledge import tokens

    terms = set(tokens(question))
    token_sets = {}
    for view in views:
        obj = db.get(BusinessObject, str(view.object_ref))
        registry = db.get(BusinessType, obj.type_id).field_registry
        token_sets[str(view.record_ref)] = set(
            tokens(
                json.dumps(
                    {
                        k: value
                        for k, value in view.allowed_fields.items()
                        if registry[k].get("lookup")
                    },
                    ensure_ascii=False,
                )
            )
        )
    frequencies = Counter(t for value in token_sets.values() for t in value)
    distinctive = {t for t in terms if 0 < frequencies[t] < len(views)}
    if distinctive:
        views = [v for v in views if distinctive.intersection(token_sets[str(v.record_ref)])]
    views.sort(
        key=lambda v: (
            -len(terms.intersection(tokens(json.dumps(v.allowed_fields, ensure_ascii=False)))),
            str(v.object_ref),
        )
    )
    plan, evidence, size = [], [], 0
    for view in views:
        obj = db.get(BusinessObject, str(view.object_ref))
        policy = db.get(BusinessProcessingPolicy, obj.id, populate_existing=True)
        if policy is None or policy.external_processing_forbidden and not adapter.restricted:
            raise ApiError(
                403, "EXTERNAL_PROCESSING_FORBIDDEN", "No compatible business processing service."
            )
        fields = {**view.allowed_fields, **view.allowed_provenance}
        text = json.dumps(fields, ensure_ascii=False, sort_keys=True)
        # Attachment names are document content; they never enter the model merely
        # because the business attachment field is allowed.
        plan.append(
            {
                "object_id": obj.id,
                "snapshot_id": str(view.record_ref),
                "revision": obj.revision,
                "policy_revision": policy.revision,
                "fields": sorted(fields),
                "actor_access_revision": ctx.access_revision,
                "context_revision": ctx.revision,
            }
        )
        if size + len(text) <= settings.chat_max_evidence_chars and len(evidence) < 16:
            evidence.append(
                {
                    "ref": str(view.record_ref),
                    "record_snapshot_id": str(view.record_ref),
                    "field_codes": sorted(fields),
                    "text": text,
                    "allowed_fields": view.allowed_fields,
                    "allowed_provenance": view.allowed_provenance,
                }
            )
            size += len(text)
    return plan, evidence


def citation_view(db, settings, ctx, citation):
    snapshot = db.get(RecordSnapshot, citation.record_snapshot_id)
    if snapshot is None:
        documents.unavailable()
    return project(db, settings, refresh_context(db, ctx), snapshot, citation.field_codes)
