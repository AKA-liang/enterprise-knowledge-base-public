"""Independent body-free facts. This directory is excluded from application backups."""

import hashlib
import hmac
import json
import os
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic, sleep

from sqlalchemy import select

from app.core.errors import ApiError
from app.restart.models import (
    CustomerMembership,
    CustomerUnit,
    Department,
    Document,
    DocumentGrant,
    Installation,
    IsolationPlan,
    MaintenanceHandover,
    Membership,
    Operation,
    ProcessingPolicy,
    RoleAssignment,
    ScanReceipt,
    SecurityCleanup,
    SecurityLogViewGrant,
    SecurityRetentionPolicy,
    StatusEvent,
    User,
    VersionSafetyState,
)
from app.restart.source_models import (
    BusinessGrant,
    BusinessObject,
    BusinessProcessingPolicy,
    BusinessType,
    CustomerFieldPolicy,
    SourceConnection,
    SourceIdentity,
)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def utc_datetime(value):
    parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


class FactStore:
    def __init__(self, settings):
        configured = settings.control_root or settings.data_root.parent / "restart-control"
        for parent in (configured, *configured.parents):
            if parent.is_symlink() or os.path.isjunction(parent):
                raise ApiError(
                    503, "CONTROL_FACTS_UNAVAILABLE", "Control storage cannot use links."
                )
        self.settings, self.root = settings, settings.facts_root
        self.key = settings.command_hmac_secret.get_secret_value().encode()

    def sign(self, value):
        return hmac.new(
            self.key, b"restart-control\0" + canonical(value), hashlib.sha256
        ).hexdigest()

    @contextmanager
    def locked(self):
        if not self.root.exists():
            raise ApiError(503, "CONTROL_FACTS_UNAVAILABLE", "Current control facts are missing.")
        stream = None
        try:
            stream = self.path(".lock").open("a+b")
            if stream.tell() == 0:
                stream.write(b"0")
                stream.flush()
            until = monotonic() + 5
            while True:
                try:
                    stream.seek(0)
                    if os.name == "nt":
                        import msvcrt

                        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if monotonic() >= until:
                        raise ApiError(
                            503, "CONTROL_FACTS_UNAVAILABLE", "Control storage is busy."
                        ) from None
                    sleep(0.01)
        except (OSError, ApiError) as exc:
            if stream is not None:
                stream.close()
            if isinstance(exc, ApiError):
                raise
            raise ApiError(
                503, "CONTROL_FACTS_UNAVAILABLE", "Current control facts are unavailable."
            ) from exc
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            stream.close()

    def path(self, name):
        target = self.root / name
        if Path(name).name != name or not target.resolve().is_relative_to(self.root):
            raise ApiError(503, "CONTROL_FACTS_UNAVAILABLE", "Invalid control storage.")
        for parent in [target, self.root, *self.root.parents]:
            if parent.is_symlink() or os.path.isjunction(parent):
                raise ApiError(
                    503, "CONTROL_FACTS_UNAVAILABLE", "Control storage cannot use links."
                )
        for other in (self.settings.object_root, self.settings.backups_root):
            if self.root.is_relative_to(other) or other.is_relative_to(self.root):
                raise ApiError(
                    503,
                    "CONTROL_FACTS_UNAVAILABLE",
                    "Control facts must be outside managed backups and objects.",
                )
        return target

    def write(self, name, value, *, replace=False):
        target = self.path(name)
        temporary = self.path(name + ".tmp")
        try:
            with temporary.open("xb") as stream:
                stream.write(canonical(value))
                stream.flush()
                os.fsync(stream.fileno())
            if target.exists() and not replace:
                raise OSError("immutable record exists")
            os.replace(temporary, target)
        except OSError as exc:
            raise ApiError(
                503, "CONTROL_FACTS_UNAVAILABLE", "Control facts could not be persisted."
            ) from exc

    def initialize(self):
        self.path("head.json")
        if self.root.exists():
            self.read()
            return
        self.root.mkdir(parents=True, exist_ok=False)
        head = {
            "instance": self.settings.instance_id,
            "sequence": 0,
            "digest": self.sign({"genesis": self.settings.instance_id}),
        }
        self.write("head.json", {**head, "signature": self.sign(head)})

    def read(self):
        with self.locked():
            return self._read()

    def _read(self):
        try:
            head = json.loads(self.path("head.json").read_bytes())
            signature = head.pop("signature")
            if head["instance"] != self.settings.instance_id or not hmac.compare_digest(
                signature, self.sign(head)
            ):
                raise ValueError
            records, digest = [], self.sign({"genesis": self.settings.instance_id})
            sequence = head["sequence"]
            if type(sequence) is not int or sequence < 0:
                raise ValueError
            names = {p.name for p in self.root.iterdir()}
            if names != {"head.json", ".lock", *(f"{i:020d}.json" for i in range(1, sequence + 1))}:
                raise ValueError
            for i in range(1, sequence + 1):
                row = json.loads(self.path(f"{i:020d}.json").read_bytes())
                signed = row.pop("digest")
                if (
                    row["sequence"] != i
                    or row["previous"] != digest
                    or not hmac.compare_digest(signed, self.sign(row))
                ):
                    raise ValueError
                row["digest"], digest = signed, signed
                records.append(row)
            if head["digest"] != digest:
                raise ValueError
            return head, records
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ApiError(
                503, "CONTROL_FACTS_UNAVAILABLE", "Current complete control facts are required."
            ) from exc

    def append(self, kind, payload, *, expected=None):
        with self.locked():
            return self._append(kind, payload, expected=expected)

    def _append(self, kind, payload, *, expected=None):
        # Callers hold the database installation lock, including recovery workers.
        head, _ = self._read()
        if expected is not None and head != expected:
            raise ApiError(409, "CONTROL_REPLAY_REQUIRED", "Replay newer facts before writing.")
        row = {
            "sequence": head["sequence"] + 1,
            "previous": head["digest"],
            "kind": kind,
            "payload": payload,
        }
        row["digest"] = self.sign(row)
        self.write(f"{row['sequence']:020d}.json", row)
        head = {
            "instance": self.settings.instance_id,
            "sequence": row["sequence"],
            "digest": row["digest"],
        }
        self.write("head.json", {**head, "signature": self.sign(head)}, replace=True)
        return row


AUTHORITY = {
    SourceConnection: ("id", "enabled", "credential_digest", "revision"),
    SourceIdentity: ("id", "source_state", "latest_order", "latest_ready_run_id", "revision"),
    BusinessType: ("id", "revision"),
    BusinessObject: (
        "id",
        "query_state",
        "current_snapshot_id",
        "revision",
        "authorization_revision",
    ),
    BusinessGrant: (
        "id",
        "object_id",
        "target_kind",
        "target_id",
        "state",
        "changed_by",
        "revision",
    ),
    CustomerFieldPolicy: ("type_id", "allowed_field_codes", "revision", "changed_by"),
    BusinessProcessingPolicy: (
        "object_id",
        "external_processing_forbidden",
        "revision",
        "changed_by",
    ),
    User: ("id", "status", "idp_subject", "identity_operation_id", "access_revision", "revision"),
    Department: ("id", "status", "revision"),
    CustomerUnit: ("id", "status", "revision"),
    RoleAssignment: ("id", "user_id", "role", "scope_kind", "scope_id", "valid_from", "valid_to"),
    Membership: ("id", "user_id", "department_id", "valid_from", "valid_to"),
    CustomerMembership: ("id", "customer_user_id", "unit_id", "valid_from", "valid_to"),
    Document: (
        "id",
        "lifecycle",
        "maintainer_id",
        "personal_owner_id",
        "first_shared_at",
        "current_version_id",
        "current_generation_id",
        "revision",
        "authorization_revision",
    ),
    DocumentGrant: ("id", "document_id", "state", "revision"),
    ProcessingPolicy: ("document_id", "external_processing_forbidden", "revision", "changed_by"),
    VersionSafetyState: (
        "version_id",
        "state",
        "effective_receipt_id",
        "latest_receipt_id",
        "revision",
        "isolation_event_ref",
    ),
    ScanReceipt: ("id", "revoked_at"),
    SecurityRetentionPolicy: ("id", "days", "revision", "updated_at", "updated_by"),
    SecurityCleanup: (
        "id",
        "policy_revision",
        "cutoff",
        "state",
        "deleted_count",
        "attempt",
        "safe_error",
        "created_at",
        "completed_at",
    ),
    SecurityLogViewGrant: ("user_id", "granted_by", "valid_from", "revoked_at", "revision"),
    StatusEvent: ("id", "user_id", "action", "effective_at", "actor_user_id", "operation_id"),
    IsolationPlan: (
        "id",
        "document_id",
        "owner_id",
        "status_event_id",
        "effective_at",
        "due_at",
        "prior_lifecycle",
        "state",
        "cancelled_by_event_id",
    ),
    MaintenanceHandover: (
        "id",
        "document_id",
        "former_maintainer_id",
        "status_event_id",
        "state",
        "assigned_to",
        "created_at",
    ),
}


def encode(value):
    return utc_datetime(value).isoformat() if isinstance(value, datetime) else value


def authority_snapshot(db):
    snapshot = {
        model.__tablename__: [
            {name: encode(getattr(row, name)) for name in columns}
            for row in db.scalars(select(model))
        ]
        for model, columns in AUTHORITY.items()
    }
    snapshot["snapshot_schema"] = 1
    columns = (
        "id",
        "actor_key",
        "actor_user_id",
        "method",
        "resource_ref",
        "key",
        "command_hash",
        "action",
        "target_id",
        "request_id",
        "state",
        "phase",
        "safe_error",
        "revision",
        "created_at",
    )
    snapshot["identity_operations"] = [
        {name: encode(getattr(row, name)) for name in columns}
        for row in db.scalars(
            select(Operation).where(
                Operation.action.in_(
                    [
                        "account.create",
                        "registration.create",
                        "account.disable",
                        "account.enable",
                        "account.offboard",
                    ]
                )
            )
        )
    ]
    return snapshot


def track_changes(db, *_):
    if db.info.get("control_replaying"):
        return
    if any(isinstance(row, tuple(AUTHORITY)) for row in [*db.new, *db.dirty, *db.deleted]):
        db.info["authority_changed"] = True


def persist_authority(db):
    settings = db.info.get("restart_settings")
    if not settings or db.info.get("control_replaying"):
        return
    db.flush()
    if db.info.pop("authority_changed", False):
        from app.restart.agent_cache import reconcile
        from app.restart.database import lock_installation

        marker = lock_installation(db)
        reconcile(db, settings)
        db.flush()
        head, _ = verify_current(db, settings)
        row = FactStore(settings).append("authority", authority_snapshot(db), expected=head)
        marker.control_sequence, marker.control_digest = row["sequence"], row["digest"]


def verify_current(db, settings, *, require_open=True):
    head, records = FactStore(settings).read()
    marker = db.get(Installation, 1, populate_existing=True)
    if (
        not marker
        or marker.control_sequence != head["sequence"]
        or (marker.control_sequence and marker.control_digest != head["digest"])
    ):
        raise ApiError(
            503, "CONTROL_REPLAY_REQUIRED", "Reconcile current facts before business access."
        )
    if require_open and marker.recovery_state != "open":
        raise ApiError(
            503, "RESTORE_ISOLATED", "Recovery verification must finish before business access."
        )
    if require_open:
        opened = [r for r in records if r["kind"] == "recovery_open"]
        if opened:
            from app.restart.backups import source_fingerprint

            if opened[-1]["payload"]["runtime"] != source_fingerprint(settings):
                raise ApiError(
                    503, "RESTORE_ISOLATED", "A different verified recovery target is active."
                )
    return head, records
