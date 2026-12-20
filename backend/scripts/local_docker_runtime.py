"""Verify a cold personal-library copy inside its dedicated local Docker volume."""

import argparse
import hashlib
import json
import os
import tarfile
from pathlib import Path
from time import monotonic, sleep

from sqlalchemy import inspect, select, text
from sqlalchemy.engine import make_url

from app.restart.backup_keys import BackupKeys
from app.restart.config import RestartSettings
from app.restart.control import verify_current
from app.restart.database import HEAD, create_database, sessions, verify_database
from app.restart.documents import safe_version
from app.restart.file_worker import enqueue_rescan
from app.restart.models import DocumentVersion, FileTask


def table_fingerprints(connection, schemas):
    # timestamptz JSON follows the server timezone, not the stored instant.
    connection.execute(text("SELECT set_config('TimeZone', 'UTC', true)"))
    result = {}
    for schema in schemas:
        quoted_schema = connection.dialect.identifier_preparer.quote(schema)
        for table in sorted(inspect(connection).get_table_names(schema=schema)):
            quoted_table = connection.dialect.identifier_preparer.quote(table)
            rows = sorted(
                json.dumps(json.loads(row), sort_keys=True, separators=(",", ":"))
                for row in connection.scalars(
                    text(f"SELECT row_to_json(t)::text FROM {quoted_schema}.{quoted_table} AS t")
                )
            )
            result[f"{schema}.{table}"] = {
                "rows": len(rows),
                "sha256": hashlib.sha256("\n".join(rows).encode()).hexdigest(),
            }
    return result


def import_files(snapshot=Path("/snapshot"), root=Path("/runtime")):
    manifest = json.loads((snapshot / "source.json").read_bytes())
    marker = root / ".copy-complete.json"
    if marker.exists():
        existing = json.loads(marker.read_bytes())
        if existing["snapshot_id"] != manifest["snapshot_id"]:
            raise ValueError("Refusing to replace another local snapshot.")
        return existing
    if any(root.iterdir()):
        raise ValueError("The target runtime volume must be empty before its first copy.")
    expected = manifest["files"]
    seen = set()
    with tarfile.open(snapshot / "personal-files.tar", "r") as archive:
        for member in archive:
            relative = Path(member.name)
            target = root / relative
            if (
                not member.isfile()
                or relative.is_absolute()
                or ".." in relative.parts
                or relative.parts[0] not in {"data", "control", "backups", "keys"}
                or member.name not in expected
                or member.name in seen
                or not target.resolve().is_relative_to(root.resolve())
            ):
                raise ValueError("Invalid personal snapshot member.")
            payload = archive.extractfile(member).read()
            if hashlib.sha256(payload).hexdigest() != expected[member.name]:
                raise ValueError("Personal snapshot checksum mismatch.")
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(payload)
            seen.add(member.name)
    if seen != set(expected):
        raise ValueError("Personal snapshot is incomplete.")
    receipt = {"snapshot_id": manifest["snapshot_id"], "files": len(seen), "copied": True}
    marker.write_text(json.dumps(receipt), encoding="utf-8")
    for path in [root, *root.rglob("*")]:
        if path.is_symlink():
            raise ValueError("Links are forbidden in the local runtime volume.")
        os.chown(path, 10001, 10001)
        path.chmod(0o700 if path.is_dir() else 0o600)
    return receipt


def verify_copy(snapshot=Path("/snapshot")):
    expected = json.loads((snapshot / "source.json").read_bytes())
    settings = RestartSettings()
    if settings.instance_id != expected["instance_id"]:
        raise ValueError("The copied installation must retain its original identity.")
    engine = create_database(settings)
    try:
        verify_database(engine, settings.instance_id, require_head=False)
        with engine.connect() as connection:
            if connection.scalar(text("SELECT version_num FROM alembic_version")) not in {
                HEAD,
                "20261020_e002",
            }:
                raise ValueError("Unsupported copied schema; no migration was performed.")
            actual = table_fingerprints(connection, expected["schemas"])
        if actual != expected["tables"]:
            raise ValueError("Database rows do not match the cold source snapshot.")
        for name, digest in expected["files"].items():
            if hashlib.sha256((Path("/runtime") / name).read_bytes()).hexdigest() != digest:
                raise ValueError("A copied original, fact or backup differs from its source.")
        with sessions(engine)() as db:
            verify_current(db, settings)
        BackupKeys(settings)
        return {
            "snapshot_id": expected["snapshot_id"],
            "table_count": len(actual),
            "file_count": len(expected["files"]),
            "rows_originals_versions_ownership_equal": True,
            "facts_and_keys_valid": True,
        }
    finally:
        engine.dispose()


def rescan_copy(snapshot=Path("/snapshot"), root=Path("/runtime")):
    expected = json.loads((snapshot / "source.json").read_bytes())
    settings = RestartSettings()
    url = make_url(settings.database_url.get_secret_value())
    marker = json.loads((root / ".copy-complete.json").read_bytes())
    if (
        settings.environment != "local"
        or url.host != "postgres"
        or url.database != "rag_restart_docker_local"
        or settings.instance_id != expected["instance_id"]
        or marker["snapshot_id"] != expected["snapshot_id"]
    ):
        raise ValueError("Rescan only the verified independent local Docker copy.")
    finished = root / ".rescanned-copy.json"
    if finished.exists():
        return json.loads(finished.read_bytes())
    engine = create_database(settings)
    try:
        factory = sessions(engine)
        pending = root / ".rescan-copy-pending.json"
        if pending.exists():
            progress = json.loads(pending.read_bytes())
        else:
            with factory() as db:
                verify_current(db, settings)
                versions = list(db.scalars(select(DocumentVersion.id)))
            progress = {"snapshot_id": expected["snapshot_id"], "versions": versions, "queued": []}
            pending.write_text(json.dumps(progress), encoding="utf-8")
        for version_id in progress["versions"]:
            if version_id in progress["queued"]:
                continue
            with factory() as db:
                if not safe_version(db, settings, db.get(DocumentVersion, version_id)):
                    existing = db.scalar(
                        select(FileTask.id).where(
                            FileTask.version_id == version_id,
                            FileTask.phase == "scan",
                            FileTask.state.in_(["queued", "running"]),
                        )
                    )
                    if not existing:
                        enqueue_rescan(db, settings, version_id)
            progress["queued"].append(version_id)
            pending.write_text(json.dumps(progress), encoding="utf-8")
        until = monotonic() + 240
        while monotonic() < until:
            with factory() as db:
                valid = sum(
                    safe_version(db, settings, db.get(DocumentVersion, v))
                    for v in progress["versions"]
                )
            if valid == len(progress["versions"]):
                result = {"snapshot_id": expected["snapshot_id"], "real_scanned_versions": valid}
                finished.write_text(json.dumps(result), encoding="utf-8")
                return result
            sleep(2)
        raise ValueError(
            "Copied versions still need valid real scan receipts; access stays blocked."
        )
    finally:
        engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["import-files", "verify-copy", "rescan-copy"])
    args = parser.parse_args()
    actions = {"import-files": import_files, "verify-copy": verify_copy, "rescan-copy": rescan_copy}
    result = actions[args.action]()
    print(json.dumps(result))
