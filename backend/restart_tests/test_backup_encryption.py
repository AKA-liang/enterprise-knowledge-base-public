"""Real encrypted bytes, key rotation, legacy compatibility and closed failures."""

import json
import os
import subprocess
from uuid import uuid4

import pytest
from test_domain_postgres import creator
from test_file_intake import activated

from app.core.errors import ApiError
from app.restart.backup_keys import MAGIC, BackupKeys, initialize_keys, rotate_keys
from app.restart.backups import BackupStore, create_backup, read_backup, remember
from app.restart.control import FactStore, canonical
from app.restart.file_store import checksum

pytestmark = pytest.mark.acceptance("B01", "B02", "R01", "R02", "OPS04")


def capture(r):
    with r.factory.begin() as db:
        return create_backup(db, r.settings).id


def test_new_backup_encrypts_actual_database_and_original_bytes(runtime):
    r = runtime
    owner = creator(r)("private-backup-owner")
    original = b"private-original-do-not-store-as-plaintext-843"
    activated(r, owner, original)
    identity = capture(r)
    manifest, blobs = read_backup(r.settings, identity)
    store = BackupStore(r.settings)
    assert manifest["encryption"]["algorithm"] == "AES-256-GCM"
    assert b"private-backup-owner" in blobs["database.json"]
    assert original in blobs.values()
    for ref, expected in manifest["files"].items():
        stored = store.path(f"{identity}/{ref}").read_bytes()
        assert stored.startswith(MAGIC)
        assert original not in stored and b"private-backup-owner" not in stored
        assert checksum(stored) == expected["stored_sha256"]
        assert len(stored) == expected["stored_size"]
    assert not any("key" in ref for ref in manifest["files"])


def test_rotation_preserves_old_backups_and_changes_new_key_without_rewriting(runtime):
    r = runtime
    first = capture(r)
    store = BackupStore(r.settings)
    original_bytes = store.path(f"{first}/database.json").read_bytes()
    first_manifest, first_blobs = read_backup(r.settings, first)
    rotated = rotate_keys(r.settings)
    second = capture(r)
    second_manifest, _ = read_backup(r.settings, second)
    assert len(rotated["retained_key_ids"]) == 2
    assert first_manifest["encryption"]["key_id"] != second_manifest["encryption"]["key_id"]
    assert store.path(f"{first}/database.json").read_bytes() == original_bytes
    assert read_backup(r.settings, first)[1] == first_blobs
    saved_keys = r.settings.backup_keyring_file.read_bytes()
    with pytest.raises(ApiError) as error:
        initialize_keys(r.settings)
    assert error.value.code == "BACKUP_KEYS_ALREADY_CONFIGURED"
    assert r.settings.backup_keyring_file.read_bytes() == saved_keys


@pytest.mark.parametrize("damage", ["backup", "reference", "key", "nonce", "tag"])
def test_aead_rejects_rebinding_wrong_key_and_tampering(runtime, damage):
    keys = BackupKeys(runtime.settings)
    identity, reference, key_id = str(uuid4()), "objects/original", keys.active
    data = keys.seal(identity, reference, b"private test data")
    if damage == "backup":
        identity = str(uuid4())
    elif damage == "reference":
        reference = "objects/other"
    elif damage == "key":
        key_id = uuid4().hex
    else:
        offset = len(MAGIC) if damage == "nonce" else len(data) - 1
        data = data[:offset] + bytes([data[offset] ^ 1]) + data[offset + 1 :]
    with pytest.raises(ApiError) as error:
        keys.open(identity, reference, key_id, data)
    assert error.value.status_code == 503
    assert error.value.code == (
        "BACKUP_KEY_UNAVAILABLE" if damage == "key" else "BACKUP_VERIFICATION_FAILED"
    )


def test_missing_key_stops_new_snapshot_before_intent_or_data_copy(runtime, tmp_path):
    r = runtime
    settings = r.settings.model_copy(
        update={"backup_keyring_file": tmp_path / "missing" / "keys.json"}
    )
    before = FactStore(r.settings).read()
    with pytest.raises(ApiError) as error, r.factory.begin() as db:
        create_backup(db, settings)
    assert error.value.code == "BACKUP_KEY_UNAVAILABLE"
    assert FactStore(r.settings).read() == before
    assert list(BackupStore(r.settings).root.iterdir()) == [
        BackupStore(r.settings).path("inventory.json")
    ]


@pytest.mark.parametrize("damage", ["hardlink", "permissions", "wrong_instance", "inside_backup"])
def test_private_key_storage_rejects_invalid_protection_or_scope(runtime, tmp_path, damage):
    r = runtime
    path = r.settings.backup_keyring_file
    settings = r.settings
    if damage == "hardlink":
        os.link(path, path.parent / "key-copy.json")
    elif damage == "permissions":
        if os.name == "nt":
            subprocess.run(
                ["icacls", str(path), "/grant", "*S-1-1-0:R"], check=True, capture_output=True
            )
        else:
            path.chmod(0o644)
    elif damage == "wrong_instance":
        settings = r.settings.model_copy(update={"instance_id": "rag-restart-other"})
    else:
        settings = r.settings.model_copy(
            update={"backup_keyring_file": r.settings.backups_root / "keys.json"}
        )
    with pytest.raises(ApiError) as error:
        BackupKeys(settings)
    assert error.value.code == "BACKUP_KEY_UNAVAILABLE"


def test_legacy_plaintext_full_package_is_read_without_keys_or_rewriting(runtime, tmp_path):
    r = runtime
    identity = capture(r)
    store = BackupStore(r.settings)
    manifest, blobs = read_backup(r.settings, identity)
    manifest.pop("format")
    manifest.pop("encryption")
    for ref, value in blobs.items():
        store.path(f"{identity}/{ref}").write_bytes(value)
        manifest["files"][ref] = {"sha256": checksum(value), "size": len(value)}
    signed = {**manifest, "signature": FactStore(r.settings).sign(manifest)}
    manifest_bytes = canonical(signed)
    store.path(f"{identity}/manifest.json").write_bytes(manifest_bytes)
    with r.factory.begin() as db:
        catalog = store.catalog()[identity]
        remember(db, r.settings, "backup", {**catalog, "digest": checksum(manifest_bytes)})
    settings = r.settings.model_copy(update={"backup_keyring_file": tmp_path / "missing.json"})
    assert read_backup(settings, identity)[1] == blobs
    assert store.path(f"{identity}/manifest.json").read_bytes() == manifest_bytes
    assert json.loads(blobs["database.json"])
