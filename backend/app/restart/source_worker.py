"""Explicit source worker; it shares the admitted original-file pipeline."""

import argparse
import json
from time import sleep

from sqlalchemy import select

from app.core.errors import ApiError
from app.restart import sources
from app.restart.audit import aware
from app.restart.business_schemas import SourceEvent
from app.restart.control import verify_current
from app.restart.database import lock_installation
from app.restart.models import Document, now
from app.restart.source_models import (
    BusinessObject,
    SourceConnection,
    SourceIdentity,
    SourceSyncRun,
)
from app.restart.worker_runtime import guarded_poll


def run_one(factory, settings, *, scanner=None, processor=None):
    process_file = False
    with factory.begin() as db:
        lock_installation(db)
        verify_current(db, settings)
        rows = list(
            db.scalars(
                select(SourceSyncRun)
                .where(SourceSyncRun.state.in_(["accepted", "processing", "retry_wait"]))
                .order_by(
                    (SourceSyncRun.state == "accepted").desc(),
                    SourceSyncRun.received_at,
                    SourceSyncRun.id,
                )
            )
        )
        row = next(
            (
                r
                for r in rows
                if r.state != "retry_wait" or r.retry_at and aware(r.retry_at) <= now()
            ),
            None,
        )
        if row is None:
            return False
        identity = db.get(SourceIdentity, row.identity_id, populate_existing=True)
        connection = db.get(SourceConnection, identity.connection_id, populate_existing=True)
        try:
            if not connection.enabled:
                sources.finish(db, row, "failed", "SOURCE_CONNECTION_FORBIDDEN")
            elif row.state == "retry_wait":
                sources.retry(db, row)
                process_file = True
            elif row.state == "processing":
                sources.reconcile_document(db, settings, row, identity)
                process_file = row.state == "processing"
            elif row.source_order is None:
                sources.finish(db, row, "ambiguous_order", "SOURCE_ORDER_AMBIGUOUS")
            elif identity.latest_order is not None and row.source_order <= identity.latest_order:
                sources.finish(
                    db,
                    row,
                    "superseded" if row.source_order < identity.latest_order else "ambiguous_order",
                    None if row.source_order < identity.latest_order else "SOURCE_ORDER_CONFLICT",
                )
            else:
                payload = SourceEvent.model_validate(row.payload)
                identity.latest_order, identity.revision = row.source_order, identity.revision + 1
                identity.source_state = row.source_state
                if row.source_state != "active":
                    obj = db.scalar(
                        select(BusinessObject).where(BusinessObject.identity_id == identity.id)
                    )
                    if obj:
                        obj.query_state, obj.revision = "unavailable", obj.revision + 1
                    doc = db.get(Document, identity.document_id) if identity.document_id else None
                    if doc:
                        sources.unlist_document(db, row, identity, doc)
                    sources.finish(db, row, "unlisted")
                    row.payload = {
                        **row.payload,
                        "raw_fields": None,
                        "content_base64": None,
                        "document_links": {},
                    }
                elif identity.object_kind == "record":
                    sources.process_record(db, row, identity, payload)
                else:
                    sources.initialize_document(db, settings, row, identity, connection, payload)
                    process_file = True
        except ApiError as exc:
            identity.safe_error = exc.code
            sources.finish(db, row, "failed", exc.code)
        db.flush()
    if process_file:
        from app.restart.file_worker import run_one as file_one

        file_one(factory, settings, scanner=scanner, processor=processor)
    return True


def main():
    from app.restart.config import RestartSettings
    from app.restart.database import create_database, sessions, verify_database

    parser = argparse.ArgumentParser(description="Restart source worker")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    settings = RestartSettings()
    engine = create_database(settings)
    verify_database(engine, settings.instance_id)
    while True:
        worked = guarded_poll(run_one, sessions(engine), settings, once=args.once)
        if args.once:
            print(json.dumps({"worked": worked}))
            break
        if not worked:
            sleep(1)


if __name__ == "__main__":
    main()
