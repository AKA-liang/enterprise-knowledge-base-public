"""Signed local full snapshots, explicit inventory, and whole-artifact retirement."""

import hashlib
import json
import os
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import select

from app.core.errors import ApiError
from app.restart.audit import aware
from app.restart.backup_keys import ALGORITHM, BackupKeys
from app.restart.control import FactStore, canonical, utc_datetime
from app.restart.file_store import FileStore, checksum
from app.restart.models import (
    Base,
    Document,
    DocumentVersion,
    Installation,
    ManagedBackup,
    PersonalPurge,
    PurgeBackup,
    now,
)
from app.restart.native_profiles import NativeProfileStore


class BackupStore:
    def __init__(self, settings):
        configured = settings.backup_root or settings.data_root.parent / "restart-backups"
        for parent in (configured, *configured.parents):
            if parent.is_symlink() or os.path.isjunction(parent):
                raise ApiError(
                    503, "BACKUP_STORAGE_UNAVAILABLE", "Managed backups cannot use links."
                )
        self.settings, self.root = settings, settings.backups_root
        self.facts = FactStore(settings)

    def path(self, reference):
        target = self.root / reference
        if not target.resolve().is_relative_to(self.root) or Path(reference).is_absolute():
            raise ApiError(503, "BACKUP_STORAGE_UNAVAILABLE", "Invalid managed backup reference.")
        for parent in [target, *target.parents]:
            if parent.is_symlink() or os.path.isjunction(parent):
                raise ApiError(
                    503, "BACKUP_STORAGE_UNAVAILABLE", "Managed backups cannot use links."
                )
        if any(
            self.root.is_relative_to(live) or live.is_relative_to(self.root)
            for live in [self.settings.object_root, self.settings.native_root]
        ):
            raise ApiError(
                503, "BACKUP_STORAGE_UNAVAILABLE", "Backups must be separate from live objects."
            )
        return target

    def initialize(self):
        marker = self.path("inventory.json")
        if marker.exists():
            self.inventory()
            return
        _, records = self.facts.read()
        if (
            any(r["kind"] == "backup" for r in records)
            or self.root.exists()
            and any(self.root.iterdir())
        ):
            raise ApiError(
                503, "BACKUP_INVENTORY_INCOMPLETE", "An existing backup inventory is required."
            )
        self.root.mkdir(parents=True, exist_ok=True)
        value = {"instance": self.settings.instance_id, "kind": "managed_local_full"}
        marker.write_bytes(canonical({**value, "signature": self.facts.sign(value)}))

    def catalog(self):
        _, records = self.facts.read()
        catalog = {}
        for row in records:
            if row["kind"] == "backup":
                catalog[row["payload"]["id"]] = {**row["payload"], "retired": False}
            elif row["kind"] == "backup_retired" and row["payload"]["id"] in catalog:
                catalog[row["payload"]["id"]]["retired"] = True
                catalog[row["payload"]["id"]]["retired_at"] = row["payload"]["recorded_at"]
        return catalog

    def inventory(self):
        try:
            marker = json.loads(self.path("inventory.json").read_bytes())
            signature = marker.pop("signature")
            if marker != {
                "instance": self.settings.instance_id,
                "kind": "managed_local_full",
            } or signature != self.facts.sign(marker):
                raise ValueError
            catalog = self.catalog()
            for path in self.root.iterdir():
                if path.name == "inventory.json":
                    continue
                if str(UUID(path.name)) not in catalog or not self.path(path.name).is_dir():
                    raise ValueError
            return catalog
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise ApiError(
                503,
                "BACKUP_INVENTORY_INCOMPLETE",
                "The complete managed backup inventory is required.",
            ) from exc

    def package_files(self, backup_id):
        base = self.path(str(UUID(backup_id)))
        files, directories = [], []

        def walk(directory):
            self.path(directory.relative_to(self.root))
            directories.append(directory)
            for path in directory.iterdir():
                self.path(path.relative_to(self.root))
                if path.is_dir():
                    walk(path)
                elif path.is_file():
                    files.append(path)
                else:
                    raise ApiError(
                        503, "BACKUP_INVENTORY_INCOMPLETE", "Unrecognized managed backup content."
                    )

        if base.exists():
            walk(base)
        return files, directories

    def retire(self, backup_id):
        catalog = self.inventory()
        if backup_id not in catalog:
            raise ApiError(404, "RESOURCE_NOT_FOUND", "Backup unavailable.")
        files, directories = self.package_files(backup_id)
        # Validate the entire resolved tree before deleting any file; never follow
        # a junction into live objects, another checkout or the independent ledger.
        for path in files:
            path.unlink()
        for path in reversed(directories):
            path.rmdir()
        if self.path(backup_id).exists():
            raise ApiError(503, "BACKUP_RETIREMENT_INCOMPLETE", "Managed backup bytes remain.")
        return str(uuid4())


def remember(db, settings, kind, payload):
    from app.restart.control import verify_current

    db.flush()
    head, _ = verify_current(db, settings)
    fact = FactStore(settings).append(
        kind, {**payload, "recorded_at": now().isoformat()}, expected=head
    )
    marker = db.get(Installation, 1)
    marker.control_sequence, marker.control_digest = fact["sequence"], fact["digest"]
    marker.revision += 1
    return fact


def sync_catalog(db, settings):
    for identity, item in BackupStore(settings).catalog().items():
        row = db.get(ManagedBackup, identity)
        if row is None:
            row = ManagedBackup(
                id=identity,
                captured_at=utc_datetime(item["captured_at"]),
                fact_sequence=item["fact_sequence"],
                document_ids=item["document_ids"],
                digest=item["digest"],
                state=item["state"],
            )
            db.add(row)
        if item["retired"]:
            row.state, row.retired_at = "retired", utc_datetime(item["retired_at"])


def source_fingerprint(settings):
    from sqlalchemy.engine import make_url

    url = make_url(settings.database_url.get_secret_value())
    database = (
        str(Path(url.database).resolve())
        if url.get_backend_name() == "sqlite" and url.database
        else url.database
    )
    return FactStore(settings).sign(
        {"host": url.host, "port": url.port, "database": database, "options": dict(url.query)}
    )


def create_backup(db, settings):
    from app.restart.database import HEAD, lock_installation

    lock_installation(db)
    from app.restart.control import verify_current
    from app.restart.models import PersonalPurge
    from app.restart.purge import verify_runtime

    verify_current(db, settings)
    for purge in db.scalars(select(PersonalPurge).where(PersonalPurge.runtime_state == "complete")):
        verify_runtime(db, settings, purge)
    keys = BackupKeys(settings)
    store = BackupStore(settings)
    store.inventory()
    db.flush()
    identity, captured = str(uuid4()), now()
    head, _ = FactStore(settings).read()
    doc_ids = list(db.scalars(select(Document.id).where(Document.lifecycle != "purged")))
    catalog_item = {
        "id": identity,
        "captured_at": captured.isoformat(),
        "fact_sequence": head["sequence"],
        "document_ids": doc_ids,
        "digest": "",
        "state": "creating",
    }
    # An interrupted copy remains a known artifact with its original deadlines.
    # Register the intent independently before creating any backup bytes.
    remember(db, settings, "backup", catalog_item)
    root = store.path(identity)
    root.mkdir(exist_ok=False)
    snapshot = {
        table.key: [dict(row) for row in db.execute(select(table)).mappings()]
        for table in Base.metadata.tables.values()
    }
    database_bytes = json.dumps(
        snapshot, default=lambda value: value.isoformat(), ensure_ascii=False, separators=(",", ":")
    ).encode()
    files = {"database.json": database_bytes}
    originals = FileStore(settings)
    if originals.root.exists():
        for path in originals.root.rglob("*"):
            reference = path.relative_to(originals.root).as_posix()
            checked = originals.path(reference)
            if checked.is_file():
                files["objects/" + reference] = originals.read(reference)
    profiles = NativeProfileStore(settings)
    owners = profiles.inventory()
    known_versions = set(db.scalars(select(DocumentVersion.id)))
    if set(owners.values()) - known_versions:
        raise ApiError(503, "BACKUP_VERIFICATION_FAILED", "Native profiles need reconciliation.")
    for name in owners:
        for path in profiles.path(name).rglob("*"):
            reference = path.relative_to(profiles.root).as_posix()
            if profiles.path(reference).is_file():
                files["native/" + reference] = profiles.read(reference)
    stored_files = {}
    for reference, content in files.items():
        encrypted = keys.seal(identity, reference, content)
        target = store.path(f"{identity}/{reference}")
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as stream:
            stream.write(encrypted)
            stream.flush()
            os.fsync(stream.fileno())
        stored_files[reference] = {
            "sha256": checksum(content),
            "size": len(content),
            "stored_sha256": checksum(encrypted),
            "stored_size": len(encrypted),
        }
    manifest = {
        "format": "restart-encrypted-full-v1",
        "encryption": {"algorithm": ALGORITHM, "key_id": keys.active},
        "id": identity,
        "instance": settings.instance_id,
        "schema": HEAD,
        "captured_at": captured.isoformat(),
        "fact_sequence": head["sequence"],
        "document_ids": doc_ids,
        "source_database": source_fingerprint(settings),
        "source_objects": FactStore(settings).sign(str(settings.object_root)),
        "source_native": FactStore(settings).sign(str(settings.native_root)),
        "files": stored_files,
    }
    signed = {**manifest, "signature": FactStore(settings).sign(manifest)}
    with store.path(f"{identity}/manifest.json").open("xb") as stream:
        stream.write(canonical(signed))
        stream.flush()
        os.fsync(stream.fileno())
    digest = hashlib.sha256(canonical(signed)).hexdigest()
    remember(
        db,
        settings,
        "backup",
        {
            **catalog_item,
            "digest": digest,
            "state": "available",
        },
    )
    row = ManagedBackup(
        id=identity,
        state="available",
        captured_at=captured,
        fact_sequence=head["sequence"],
        document_ids=doc_ids,
        digest=digest,
    )
    db.add(row)
    return row


def read_backup(settings, backup_id):
    store = BackupStore(settings)
    catalog = store.inventory()
    item = catalog.get(backup_id)
    if not item or item["retired"] or item.get("state") != "available":
        raise ApiError(409, "BACKUP_UNAVAILABLE", "The backup cannot be restored.")
    try:
        signed = json.loads(store.path(f"{backup_id}/manifest.json").read_bytes())
        if hashlib.sha256(canonical(signed)).hexdigest() != item["digest"]:
            raise ValueError
        signature = signed.pop("signature")
        if (
            signature != store.facts.sign(signed)
            or signed["id"] != backup_id
            or signed["instance"] != settings.instance_id
        ):
            raise ValueError
        encryption = signed.get("encryption")
        if encryption is None:
            if "format" in signed:
                raise ValueError
            keys = None
        else:
            if (
                signed.get("format") != "restart-encrypted-full-v1"
                or encryption["algorithm"] != ALGORITHM
            ):
                raise ValueError
            keys = BackupKeys(settings)
        blobs = {}
        for ref, expected in signed["files"].items():
            content = store.path(f"{backup_id}/{ref}").read_bytes()
            if keys:
                if (
                    len(content) != expected["stored_size"]
                    or checksum(content) != expected["stored_sha256"]
                ):
                    raise ValueError
                content = keys.open(backup_id, ref, encryption["key_id"], content)
            if len(content) != expected["size"] or checksum(content) != expected["sha256"]:
                raise ValueError
            blobs[ref] = content
        return signed, blobs
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ApiError(
            503, "BACKUP_VERIFICATION_FAILED", "Managed backup verification failed."
        ) from exc


def assess_purge(db, settings, purge):
    store = BackupStore(settings)
    catalog = store.inventory()
    residual = False
    for identity, item in catalog.items():
        backup = db.get(ManagedBackup, identity)
        if backup is None:
            backup = ManagedBackup(
                id=identity,
                captured_at=utc_datetime(item["captured_at"]),
                fact_sequence=item["fact_sequence"],
                document_ids=item["document_ids"],
                digest=item["digest"],
                state=item.get("state", "creating"),
            )
            db.add(backup)
        if purge.document_id not in item["document_ids"]:
            continue
        link = db.get(PurgeBackup, (purge.id, identity))
        if link is None:
            link = PurgeBackup(
                purge_id=purge.id, backup_id=identity, deadline_at=purge.backup_deadline_at
            )
            db.add(link)
        exists = store.path(identity).exists()
        deadlines = list(
            db.scalars(
                select(PersonalPurge.backup_deadline_at).where(
                    PersonalPurge.document_id.in_(item["document_ids"])
                )
            )
        )
        earliest = min(
            (aware(value) for value in deadlines), default=aware(purge.backup_deadline_at)
        )
        if exists and now() >= earliest:
            evidence = store.retire(identity)
            remember(db, settings, "backup_retired", {"id": identity, "evidence_id": evidence})
            exists = False
        if exists:
            link.state, backup.state = "isolated_dirty", "isolated_dirty"
            residual = True
        else:
            # A missing registered artifact is physical absence. Record a durable
            # retirement receipt before any future restore can use the old catalog.
            if not item["retired"]:
                remember(
                    db, settings, "backup_retired", {"id": identity, "evidence_id": str(uuid4())}
                )
            link.state, link.evidence_id, link.verified_at = "retired", str(uuid4()), now()
            backup.state, backup.retired_at = "retired", now()
    purge.backup_state = "isolated_dirty" if residual else "complete"
