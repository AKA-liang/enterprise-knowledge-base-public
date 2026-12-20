"""Restore to an empty isolated target; replay current independent facts before opening."""

import argparse
import hmac
import json
from uuid import UUID, uuid4

from sqlalchemy import DateTime, delete, func, inspect, select, update
from sqlalchemy.exc import SQLAlchemyError

from app.core.errors import ApiError
from app.restart.backups import create_backup, read_backup, source_fingerprint
from app.restart.control import AUTHORITY, FactStore, utc_datetime, verify_current
from app.restart.database import HEAD, create_database, lock_installation, sessions, verify_database
from app.restart.file_store import FileStore
from app.restart.models import (
    Base,
    Department,
    Document,
    DocumentVersion,
    FileObject,
    IndexGeneration,
    Installation,
    IsolationPlan,
    Membership,
    Operation,
    ProcessingPolicy,
    RecoveryRun,
    RoleAssignment,
    ScanReceipt,
    SecurityEvent,
    SecurityRetentionPolicy,
    User,
    VersionSafetyState,
    now,
)
from app.restart.purge import (
    clear_runtime,
    emit_purge_event,
    ensure_purge_operation,
    row_from_fact,
    verify_runtime,
)
from app.restart.purge_schemas import RecoveryView


def verify_restored_runtime(db, settings):
    from app.restart.agent_cache import reconcile
    from app.restart.agent_models import AgentCache
    from app.restart.file_store import checksum

    # Transient tasks never resume from an older backup, even with valid originals.
    reconcile(db, settings, close_all=True, force=True)
    db.flush()
    if db.scalar(select(AgentCache.id).where(AgentCache.state != "cleaned").limit(1)):
        raise ApiError(503, "AGENT_CACHE_CLEANUP_FAILED", "Restored task copies remain.")
    store = FileStore(settings)
    for obj in db.scalars(select(FileObject).where(FileObject.storage_ref.is_not(None))):
        try:
            content = store.read(obj.storage_ref)
        except (ApiError, OSError) as exc:
            raise ApiError(
                503, "RESTORE_OBJECT_UNVERIFIED", "Restored managed objects need verification."
            ) from exc
        if len(content) != obj.size or checksum(content) != obj.sha256:
            raise ApiError(503, "RESTORE_OBJECT_UNVERIFIED", "Restored object verification failed.")
    from app.restart.knowledge import generation_rows

    for generation in db.scalars(
        select(IndexGeneration).where(IndexGeneration.manifest_ref.is_not(None))
    ):
        if not generation.manifest_ref.startswith("restart-db-chunks:v1:"):
            raise ApiError(
                503, "RESTORE_LAYER_UNAVAILABLE", "A registered restore layer is required."
            )
        generation_rows(db, generation)


def convert(table, values):
    return {
        key: utc_datetime(value)
        if value is not None and isinstance(table.c[key].type, DateTime)
        else value
        for key, value in values.items()
    }


def insertion_order():
    pending, result = dict(Base.metadata.tables), []
    while pending:
        progressed = False
        for name, table in list(pending.items()):
            dependencies = set()
            for constraint in table.foreign_key_constraints:
                columns = {e.parent.name for e in constraint.elements}
                if name == "documents" and columns & {
                    "current_version_id",
                    "current_generation_id",
                }:
                    continue
                if (
                    table.schema == "business"
                    and table.name == "objects"
                    and "current_snapshot_id" in columns
                ):
                    continue
                if name == "departments" and "parent_id" in columns:
                    continue
                if constraint.referred_table.key != name:
                    dependencies.add(constraint.referred_table.key)
            if dependencies <= {t.key for t in result}:
                result.append(table)
                pending.pop(name)
                progressed = True
        if not progressed:
            raise ApiError(
                503, "RESTORE_SCHEMA_UNSUPPORTED", "A complete restore order is required."
            )
    return result


def restore_backup(source_settings, target_settings, backup_id):
    from app.restart.cli import initialize
    from app.restart.native_profiles import NativeProfileStore

    manifest, blobs = read_backup(source_settings, backup_id)
    if (
        target_settings.environment not in {"test", "local"}
        or manifest["schema"] not in {HEAD, "20261020_e002"}
        or source_settings.object_root == target_settings.object_root
        or source_settings.native_root == target_settings.native_root
        or source_settings.agent_files_root == target_settings.agent_files_root
        or source_fingerprint(target_settings) == manifest["source_database"]
        or FactStore(target_settings).sign(str(target_settings.object_root))
        == manifest["source_objects"]
        or FactStore(target_settings).sign(str(target_settings.native_root))
        == manifest.get("source_native")
        or source_settings.instance_id != target_settings.instance_id
        or source_settings.facts_root != target_settings.facts_root
        or source_settings.backups_root != target_settings.backups_root
        or not hmac.compare_digest(
            source_settings.command_hmac_secret.get_secret_value(),
            target_settings.command_hmac_secret.get_secret_value(),
        )
    ):
        raise ApiError(
            409,
            "ISOLATED_RESTORE_TARGET_REQUIRED",
            "Use a separate empty local target with current independent facts.",
        )
    snapshot = json.loads(blobs["database.json"])
    # This single additive migration contains only disposable derived vectors.
    # Keep the signed source artifact unchanged; older content and authority are
    # restored verbatim, then the current index worker may rebuild embeddings.
    if manifest["schema"] == "20261020_e002" and set(snapshot) == set(Base.metadata.tables) - {
        "chunk_embeddings"
    }:
        snapshot["chunk_embeddings"] = []
    if set(snapshot) != set(Base.metadata.tables):
        raise ApiError(
            409,
            "RESTORE_SCHEMA_UNSUPPORTED",
            "The backup schema must match the current application.",
        )
    engine = create_database(target_settings)
    try:
        # Reject nonempty/unknown targets before even upgrading their schema.
        tables = set(inspect(engine).get_table_names())
        known_tables = {
            t.name: t
            for t in Base.metadata.tables.values()
            if not t.schema or engine.dialect.name == "sqlite"
        }
        if tables - (set(known_tables) | {"alembic_version"}):
            raise ApiError(
                409,
                "ISOLATED_RESTORE_TARGET_REQUIRED",
                "Restore requires an empty isolated database.",
            )
        with engine.connect() as connection:
            for name in tables - {
                "restart_installation",
                "security_retention_policies",
                "alembic_version",
            }:
                if connection.scalar(select(func.count()).select_from(known_tables[name])):
                    raise ApiError(
                        409,
                        "ISOLATED_RESTORE_TARGET_REQUIRED",
                        "Restore requires an empty isolated database.",
                    )
        store = FileStore(target_settings)
        from app.restart.agent_cache import AgentFileStore

        agent_store = AgentFileStore(target_settings)
        if agent_store.root.exists() and any(agent_store.root.iterdir()):
            raise ApiError(
                409, "ISOLATED_RESTORE_TARGET_REQUIRED", "Restore needs empty task storage."
            )
        profiles = NativeProfileStore(target_settings)
        if profiles.root.exists() and any(profiles.root.iterdir()):
            raise ApiError(
                409, "ISOLATED_RESTORE_TARGET_REQUIRED", "Restore requires empty native storage."
            )
        if store.root.exists() and any(store.root.iterdir()):
            raise ApiError(
                409,
                "ISOLATED_RESTORE_TARGET_REQUIRED",
                "Restore requires empty isolated object storage.",
            )
        initialize(target_settings, engine)
        with engine.connect() as connection:
            for table in Base.metadata.tables.values():
                if table.name not in {
                    "restart_installation",
                    "security_retention_policies",
                } and connection.scalar(select(func.count()).select_from(table)):
                    raise ApiError(
                        409,
                        "ISOLATED_RESTORE_TARGET_REQUIRED",
                        "Restore requires an empty isolated database.",
                    )
        store = FileStore(target_settings)
        if any(store.root.iterdir()):
            raise ApiError(
                409,
                "ISOLATED_RESTORE_TARGET_REQUIRED",
                "Restore requires empty isolated object storage.",
            )
        with engine.begin() as connection:
            connection.execute(
                update(Installation).values(
                    recovery_state="isolated_restore", control_sequence=0, control_digest=None
                )
            )
        # Validate every target reference before copying any backup bytes.
        for ref in blobs:
            if ref != "database.json":
                if ref.startswith("objects/"):
                    store.path(ref.removeprefix("objects/"))
                elif ref.startswith("native/"):
                    profiles.path(ref.removeprefix("native/"))
                else:
                    raise ApiError(409, "BACKUP_VERIFICATION_FAILED", "Unsupported backup member.")
        with engine.begin() as connection:
            connection.execute(delete(SecurityRetentionPolicy))
            deferred = []
            for table in insertion_order():
                if table.name == "restart_installation":
                    continue
                for raw in snapshot[table.key]:
                    values = convert(table, raw)
                    delayed = {}
                    for name in (
                        ["current_version_id", "current_generation_id"]
                        if table.name == "documents"
                        else ["current_snapshot_id"]
                        if table.key == "business.objects"
                        else ["parent_id"]
                        if table.name == "departments"
                        else [
                            c.parent.name
                            for c in table.foreign_keys
                            if c.column.table.name == table.name
                        ]
                    ):
                        delayed[name], values[name] = values[name], None
                    connection.execute(table.insert().values(**values))
                    if delayed:
                        deferred.append((table, values["id"], delayed))
            for table, identity, values in deferred:
                connection.execute(table.update().where(table.c.id == identity).values(**values))
            identity = str(uuid4())
            connection.execute(
                RecoveryRun.__table__.insert().values(
                    id=identity,
                    backup_id=backup_id,
                    state="isolated_restore",
                    fact_sequence=0,
                    verified_sequence=0,
                    created_at=now(),
                )
            )
        for ref, content in blobs.items():
            if ref.startswith("objects/"):
                store.write(ref.removeprefix("objects/"), content)
            elif ref.startswith("native/"):
                profiles.write(ref.removeprefix("native/"), content)
        profiles.inventory()
        return identity
    finally:
        engine.dispose()


def apply_authority(db, records):
    snapshots = [r["payload"] for r in records if r["kind"] == "authority"]
    if not snapshots:
        return
    current = snapshots[-1]
    if current.get("snapshot_schema") != 1 or "identity_operations" not in current:
        raise ApiError(503, "RESTORE_CURRENT_STATE_MISSING", "Current identity facts are required.")
    for model in AUTHORITY:
        from app.restart.source_models import BusinessGrant, BusinessObject

        if model in {Document, VersionSafetyState, ScanReceipt, BusinessObject}:
            continue
        primary = next(iter(model.__table__.primary_key.columns)).name
        values_by_id = {str(v[primary]): v for v in current.get(model.__tablename__, [])}
        for row in db.scalars(select(model)):
            values = values_by_id.get(str(getattr(row, primary)))
            if values:
                converted = convert(model.__table__, values)
                if (
                    model is ProcessingPolicy
                    and converted["changed_by"]
                    and not db.get(User, converted["changed_by"])
                ):
                    converted["changed_by"] = None
                for key, value in converted.items():
                    setattr(row, key, value)
            elif hasattr(row, "valid_to"):
                row.valid_to = now()
            elif model.__tablename__ == "document_grants" or model is BusinessGrant:
                row.state = "revoked"
            elif model.__tablename__ == "security_log_view_grants":
                row.revoked_at = now()
            elif model is User:
                row.status = "disabled"
            elif model is IsolationPlan:
                row.state = "superseded"
        db.flush()  # Close old active relationships before inserting replacements.
        if model is User:
            for raw in current["identity_operations"]:
                if not db.get(User, raw["target_id"]):
                    continue
                values = convert(Operation.__table__, raw)
                if values["actor_user_id"] and not db.get(User, values["actor_user_id"]):
                    values["actor_user_id"] = None
                op = db.get(Operation, values["id"])
                if op is None:
                    db.add(Operation(**values))
                else:
                    for key, value in values.items():
                        setattr(op, key, value)
            db.flush()
            for op in db.scalars(
                select(Operation).where(
                    Operation.state.in_(["pending", "pending_reconciliation"]),
                    Operation.action.in_(
                        [
                            "account.create",
                            "registration.create",
                            "account.disable",
                            "account.enable",
                            "account.offboard",
                        ]
                    ),
                )
            ):
                user = db.get(User, op.target_id)
                if user and user.identity_operation_id != op.id:
                    op.state, op.phase, op.safe_error = (
                        "failed",
                        "superseded",
                        "ACCESS_CONTEXT_CHANGED",
                    )
                    op.revision += 1
            for user in db.scalars(select(User).where(User.identity_operation_id.is_not(None))):
                if not db.get(Operation, user.identity_operation_id):
                    raise ApiError(
                        503,
                        "RESTORE_CURRENT_STATE_MISSING",
                        "Current pending identity operation is required.",
                    )
        # Replay known identities and scopes; missing new content or prerequisite
        # approval records remain unavailable until their authoritative resync.
        if model.__tablename__ in {
            "account_status_events",
            "personal_isolation_plans",
            "maintenance_handovers",
            "security_cleanup_operations",
            "security_log_view_grants",
            "role_assignments",
            "department_memberships",
            "processing_policies",
            "object_grants",
            "customer_field_policies",
            "business_processing_policies",
        }:
            for identity, raw in values_by_id.items():
                if db.get(
                    model,
                    int(identity)
                    if primary == "id" and model is SecurityRetentionPolicy
                    else identity,
                ):
                    continue
                values = convert(model.__table__, raw)
                if model.__table__.schema == "business":
                    from app.restart.source_models import BusinessObject, BusinessType

                    if values.get("object_id") and not db.get(BusinessObject, values["object_id"]):
                        continue
                    if values.get("type_id") and not db.get(BusinessType, values["type_id"]):
                        continue
                if model in {RoleAssignment, Membership}:
                    user = db.get(User, values["user_id"])
                    scope = values.get("department_id") or values.get("scope_id")
                    if (
                        not user
                        or user.account_kind != "employee"
                        or (scope and not db.get(Department, scope))
                    ):
                        continue
                if "document_id" in values and not db.get(Document, values["document_id"]):
                    continue
                if (
                    model is ProcessingPolicy
                    and values["changed_by"]
                    and not db.get(User, values["changed_by"])
                ):
                    values["changed_by"] = None
                if model.__tablename__ == "account_status_events" and not all(
                    db.get(User, values[k]) for k in ("user_id", "actor_user_id")
                ):
                    continue
                if model.__tablename__ == "account_status_events" and not db.get(
                    Operation, values["operation_id"]
                ):
                    db.add(
                        Operation(
                            id=values["operation_id"],
                            actor_key="system:recovery",
                            method="REPLAY",
                            resource_ref="account_status_event",
                            key=values["id"],
                            command_hash="0" * 64,
                            action="recovery.status_event",
                            request_id=str(uuid4()),
                            state="applied",
                            phase="replayed",
                        )
                    )
                    db.flush()
                if model is IsolationPlan:
                    from app.restart.models import StatusEvent

                    if not db.get(StatusEvent, values["status_event_id"]):
                        raise ApiError(
                            503,
                            "RESTORE_CURRENT_STATE_MISSING",
                            "The current isolation event is required.",
                        )
                db.add(model(**values))
            db.flush()
    for values in current.get("documents", []):
        doc = db.get(Document, values["id"])
        if not doc:
            continue
        for key in ("lifecycle", "revision", "authorization_revision"):
            setattr(doc, key, values[key])
        doc.first_shared_at = (
            utc_datetime(values["first_shared_at"]) if values["first_shared_at"] else None
        )
        doc.maintainer_id = (
            values["maintainer_id"]
            if values["maintainer_id"] and db.get(User, values["maintainer_id"])
            else None
        )
        version = (
            db.get(DocumentVersion, values["current_version_id"])
            if values["current_version_id"]
            else None
        )
        generation = (
            db.get(IndexGeneration, values["current_generation_id"])
            if values["current_generation_id"]
            else None
        )
        doc.current_version_id = version.id if version and version.document_id == doc.id else None
        doc.current_generation_id = (
            generation.id
            if generation and version and generation.version_id == version.id
            else None
        )
        if values["current_version_id"] and doc.current_version_id is None:
            doc.lifecycle, doc.title = "unlisted", None
        elif version:
            doc.title = version.display_title
    from app.restart.source_models import BusinessObject, RecordSnapshot

    for values in current.get("objects", []):
        obj = db.get(BusinessObject, values["id"])
        if obj:
            for key in ("query_state", "revision", "authorization_revision"):
                setattr(obj, key, values[key])
            snapshot = (
                db.get(RecordSnapshot, values["current_snapshot_id"])
                if values["current_snapshot_id"]
                else None
            )
            obj.current_snapshot_id = (
                snapshot.id if snapshot and snapshot.object_id == obj.id else None
            )
            if values["current_snapshot_id"] and not obj.current_snapshot_id:
                obj.query_state = "unavailable"
    for values in current.get("version_safety_states", []):
        row = db.get(VersionSafetyState, values["version_id"])
        if row:
            for key in ("state", "revision", "isolation_event_ref"):
                setattr(row, key, values[key])
            for key in ("effective_receipt_id", "latest_receipt_id"):
                setattr(
                    row,
                    key,
                    values[key] if values[key] and db.get(ScanReceipt, values[key]) else None,
                )
            if row.state == "passed" and not row.effective_receipt_id:
                row.state = "unknown"
    cutoffs = []
    for snapshot in snapshots:
        for values in snapshot.get("scan_receipts", []):
            if values["revoked_at"]:
                row = db.get(ScanReceipt, values["id"])
                if row:
                    row.revoked_at = utc_datetime(values["revoked_at"])
        cutoffs += [
            utc_datetime(v["cutoff"])
            for v in snapshot.get("security_cleanup_operations", [])
            if v["state"] == "complete"
        ]
    from app.restart.retention import cutoff_for

    cutoffs.append(cutoff_for(db.get(SecurityRetentionPolicy, 1).days))
    from app.restart.audit import aware

    db.execute(
        delete(SecurityEvent).where(SecurityEvent.created_at <= max(aware(v) for v in cutoffs))
    )


def replay_current(factory, settings, identity):
    try:
        for _ in range(3):
            head, records = FactStore(settings).read()
            with factory.begin() as db:
                db.info["control_replaying"] = True
                marker = lock_installation(db)
                run = db.get(RecoveryRun, identity)
                if run is None:
                    raise ApiError(404, "RESOURCE_NOT_FOUND", "Recovery run unavailable.")
                marker.recovery_state, run.state = "replaying", "replaying"
                apply_authority(db, records)
                db.flush()
                for fact in records:
                    if fact["kind"] == "purge":
                        row = row_from_fact(db, fact)
                        from app.restart.personal_lifecycle import cancel_document_work

                        op = ensure_purge_operation(db, row)
                        cancel_document_work(db, db.get(Document, row.document_id), op, purge=True)
                        clear_runtime(db, settings, row)
                        verify_runtime(db, settings, row)
                        row.runtime_state = "complete"
                        emit_purge_event(db, row, op)
                run.fact_sequence = head["sequence"]
                db.flush()
                verify_restored_runtime(db, settings)
            latest, _ = FactStore(settings).read()
            if latest != head:
                continue
            with factory.begin() as db:
                db.info["control_replaying"] = True
                marker = lock_installation(db)
                run = db.get(RecoveryRun, identity)
                run.state, marker.recovery_state = "ready_to_open", "ready_to_open"
                marker.control_sequence, marker.control_digest = head["sequence"], head["digest"]
                marker.revision = max(marker.revision, head["sequence"]) + 1
                run.verified_sequence, run.verified_at, run.safe_error = (
                    head["sequence"],
                    now(),
                    None,
                )
            return
        raise ApiError(503, "CONTROL_FACTS_MOVING", "Replay must catch up with current facts.")
    except (ApiError, OSError, SQLAlchemyError) as exc:
        with factory.begin() as db:
            db.info["control_replaying"] = True
            marker = lock_installation(db)
            run = db.get(RecoveryRun, identity)
            marker.recovery_state = "blocked"
            if run:
                run.state, run.safe_error = (
                    "blocked",
                    exc.code if isinstance(exc, ApiError) else "RESTORE_STORAGE_UNAVAILABLE",
                )
        raise


def open_recovery(factory, settings, identity, provider):
    try:
        with factory.begin() as db:
            db.info["control_replaying"] = True
            marker = lock_installation(db)
            head, _ = verify_current(db, settings, require_open=False)
            run = db.get(RecoveryRun, identity)
            if not run or run.state != "ready_to_open" or run.verified_sequence != head["sequence"]:
                raise ApiError(
                    409,
                    "RESTORE_VERIFICATION_REQUIRED",
                    "Current recovery verification is required.",
                )
            from app.restart.models import PersonalPurge

            for row in db.scalars(select(PersonalPurge)):
                verify_runtime(db, settings, row)
            verify_restored_runtime(db, settings)
            for user in db.scalars(select(User).where(User.status == "active")):
                external = provider.get(user.idp_subject)
                if (
                    external is None
                    or external.subject != user.idp_subject
                    or not external.enabled
                    or external.username != user.login_key
                ):
                    raise ApiError(
                        503,
                        "RESTORE_IDENTITY_UNVERIFIED",
                        "Current identity verification is required.",
                    )
            # A fact arriving during identity verification invalidates this opening.
            latest, _ = FactStore(settings).read()
            if latest != head:
                raise ApiError(409, "CONTROL_REPLAY_REQUIRED", "Replay newer facts before opening.")
            fact = FactStore(settings).append(
                "recovery_open",
                {
                    "run_id": run.id,
                    "backup_id": run.backup_id,
                    "runtime": source_fingerprint(settings),
                    "verified_sequence": head["sequence"],
                },
                expected=head,
            )
            marker.control_sequence, marker.control_digest = fact["sequence"], fact["digest"]
            run.state, marker.recovery_state = "open", "open"
    except (ApiError, OSError, SQLAlchemyError) as exc:
        with factory.begin() as db:
            db.info["control_replaying"] = True
            marker = lock_installation(db)
            marker.recovery_state = "blocked"
            run = db.get(RecoveryRun, identity)
            if run:
                run.state = "blocked"
                run.safe_error = (
                    exc.code if isinstance(exc, ApiError) else "RESTORE_VERIFICATION_FAILED"
                )
        raise


def reconcile_current(factory, settings):
    """Repair a committed independent intent after an interrupted DB commit."""
    head, records = FactStore(settings).read()
    with factory.begin() as db:
        db.info["control_replaying"] = True
        marker = lock_installation(db)
        apply_authority(db, records)
        from app.restart.backups import sync_catalog

        sync_catalog(db, settings)
        for fact in records:
            if fact["kind"] == "purge":
                row_from_fact(db, fact)
        marker.control_sequence, marker.control_digest = head["sequence"], head["digest"]
        marker.revision += 1


def main():
    from app.restart.config import RestartSettings
    from app.restart.identity import RestartIdentityProvider

    parser = argparse.ArgumentParser(
        description="Managed local backup and isolated recovery; no production restore target."
    )
    parser.add_argument(
        "command", choices=("backup", "restore", "replay", "open", "reconcile", "status")
    )
    parser.add_argument("--backup-id")
    parser.add_argument("--run-id")
    parser.add_argument("--target-env")
    args = parser.parse_args()
    if args.command in {"restore", "replay", "open"} and not args.target_env:
        parser.error("restore/replay/open require an explicit --target-env")
    try:
        if args.backup_id:
            args.backup_id = str(UUID(args.backup_id))
        if args.run_id:
            args.run_id = str(UUID(args.run_id))
    except ValueError:
        parser.error("backup and recovery identifiers must be UUIDs")
    source = RestartSettings()
    settings = RestartSettings(_env_file=args.target_env) if args.target_env else source
    engine = create_database(settings)
    factory = sessions(engine)
    try:
        if args.command != "restore":
            verify_database(engine, settings.instance_id)
        if args.command == "backup":
            with factory.begin() as db:
                verify_current(db, settings)
                row = create_backup(db, settings)
                print(json.dumps({"backup_id": row.id, "state": row.state}))
        elif args.command == "restore":
            if not args.target_env or not args.backup_id:
                parser.error("restore requires --target-env and --backup-id")
            identity = restore_backup(source, settings, str(UUID(args.backup_id)))
            print(json.dumps({"restore_run_id": identity, "state": "isolated_restore"}))
        elif args.command == "reconcile":
            reconcile_current(factory, settings)
            print(json.dumps({"state": "current_facts_reconciled"}))
        elif args.command in {"replay", "open"}:
            if not args.run_id:
                parser.error("replay/open requires --run-id")
            if args.command == "replay":
                replay_current(factory, settings, args.run_id)
            else:
                open_recovery(factory, settings, args.run_id, RestartIdentityProvider(settings))
            with factory() as db:
                print(
                    RecoveryView.model_validate(
                        db.get(RecoveryRun, args.run_id), from_attributes=True
                    ).model_dump_json()
                )
        else:
            with factory() as db:
                verify_current(db, settings)
                print(json.dumps({"state": db.get(Installation, 1).recovery_state}))
    except (ApiError, OSError, SQLAlchemyError) as exc:
        print(
            json.dumps(
                {
                    "state": "blocked",
                    "safe_error": exc.code
                    if isinstance(exc, ApiError)
                    else "RECOVERY_STORAGE_UNAVAILABLE",
                }
            )
        )
        raise SystemExit(2) from None
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
