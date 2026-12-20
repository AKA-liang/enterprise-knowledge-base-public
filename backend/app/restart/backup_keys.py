"""Versioned independent AES-256-GCM keys; old keys remain for existing snapshots."""

import argparse
import base64
import binascii
import json
import os
import re
from pathlib import Path
from uuid import uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.core.errors import ApiError
from app.restart.config import ROOT, RestartSettings
from app.restart.control import FactStore, canonical
from app.restart.models import now
from app.restart.private_files import key_unavailable, no_links, restrict_new, verify_private

FORMAT = "restart-backup-keyring-v1"
ALGORITHM = "AES-256-GCM"
MAGIC = b"RKB1\0"


def keyring_path(settings):
    configured = settings.backup_keyring_file or (
        ROOT.parent / "secrets" / "restart-backup" / f"{settings.instance_id}.json"
    )
    path = no_links(configured)
    for managed in (
        settings.object_root,
        settings.native_root,
        settings.facts_root,
        settings.backups_root,
        settings.agent_files_root,
    ):
        if path.is_relative_to(managed) or path.parent == managed:
            raise OSError("Backup keys must be outside managed data and backups.")
    return path


def new_key():
    return {
        "material": base64.b64encode(AESGCM.generate_key(bit_length=256)).decode(),
        "created_at": now().isoformat(),
    }


class BackupKeys:
    def __init__(self, settings):
        try:
            self.path = keyring_path(settings)
            verify_private(self.path.parent)
            verify_private(self.path)
            if self.path.stat().st_size > 65536:
                raise ValueError
            self.value = json.loads(self.path.read_bytes())
            value = self.value
            if (
                not isinstance(value, dict)
                or value["format"] != FORMAT
                or value["instance"] != settings.instance_id
                or not isinstance(value["keys"], dict)
                or not 1 <= len(value["keys"]) <= 64
                or value["active"] not in value["keys"]
            ):
                raise ValueError
            for identity, entry in value["keys"].items():
                if not re.fullmatch(r"[a-f0-9]{32}", identity):
                    raise ValueError
                if len(base64.b64decode(entry["material"], validate=True)) != 32:
                    raise ValueError
            self.active = value["active"]
            self.instance_id = settings.instance_id
        except (OSError, ValueError, TypeError, KeyError, binascii.Error) as exc:
            raise key_unavailable() from exc

    def metadata(self):
        return {
            "algorithm": ALGORITHM,
            "active_key_id": self.active,
            "retained_key_ids": sorted(self.value["keys"]),
        }

    def _aad(self, backup_id, reference, key_id):
        return canonical(
            {
                "format": "restart-backup-file-v1",
                "instance": self.instance_id,
                "backup_id": backup_id,
                "reference": reference,
                "key_id": key_id,
            }
        )

    def seal(self, backup_id, reference, data):
        nonce = os.urandom(12)
        material = base64.b64decode(self.value["keys"][self.active]["material"], validate=True)
        return (
            MAGIC
            + nonce
            + AESGCM(material).encrypt(nonce, data, self._aad(backup_id, reference, self.active))
        )

    def open(self, backup_id, reference, key_id, data):
        if key_id not in self.value["keys"]:
            raise key_unavailable()
        try:
            if not data.startswith(MAGIC) or len(data) < len(MAGIC) + 12 + 16:
                raise ValueError
            nonce, ciphertext = data[len(MAGIC) : len(MAGIC) + 12], data[len(MAGIC) + 12 :]
            key = base64.b64decode(self.value["keys"][key_id]["material"], validate=True)
            return AESGCM(key).decrypt(nonce, ciphertext, self._aad(backup_id, reference, key_id))
        except (InvalidTag, ValueError, TypeError) as exc:
            raise ApiError(
                503, "BACKUP_VERIFICATION_FAILED", "Encrypted backup verification failed."
            ) from exc


def initialize_keys(settings):
    try:
        path = keyring_path(settings)
        if path.exists():
            raise ApiError(
                409, "BACKUP_KEYS_ALREADY_CONFIGURED", "Existing backup keys are preserved."
            )
        if not path.parent.exists():
            # Windows Python's special 0700 handling adds explicit administrator
            # and owner-rights ACEs. Start empty, then install and verify our ACL
            # before creating or writing any key material.
            path.parent.mkdir(parents=True, mode=0o777 if os.name == "nt" else 0o700)
            restrict_new(path.parent)
        verify_private(path.parent)
        with path.open("xb") as stream:
            restrict_new(path)
            identity = uuid4().hex
            stream.write(
                canonical(
                    {
                        "format": FORMAT,
                        "instance": settings.instance_id,
                        "active": identity,
                        "keys": {identity: new_key()},
                    }
                )
            )
            stream.flush()
            os.fsync(stream.fileno())
        return BackupKeys(settings).metadata()
    except (OSError, ValueError, TypeError) as exc:
        raise key_unavailable() from exc


def rotate_keys(settings):
    # The existing cross-process fact lock also serializes key rotations; new
    # snapshots can finish with their old key because rotation never removes keys.
    with FactStore(settings).locked():
        keys = BackupKeys(settings)
        if len(keys.value["keys"]) >= 64:
            raise ApiError(409, "BACKUP_KEY_LIMIT_REACHED", "Retained key inventory needs review.")
        identity = uuid4().hex
        keys.value["keys"][identity] = new_key()
        keys.value["active"] = identity
        temporary = keys.path.with_name(keys.path.name + "." + uuid4().hex + ".tmp")
        try:
            with temporary.open("xb") as stream:
                restrict_new(temporary)
                stream.write(canonical(keys.value))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, keys.path)
            return BackupKeys(settings).metadata()
        except OSError as exc:
            raise key_unavailable() from exc


def main():
    parser = argparse.ArgumentParser(description="Explicit private backup key administration.")
    parser.add_argument("command", choices=["init", "rotate", "status"])
    parser.add_argument("--keyring", type=Path)
    args = parser.parse_args()
    settings = RestartSettings()
    if args.keyring:
        settings = settings.model_copy(update={"backup_keyring_file": args.keyring})
    action = {
        "init": initialize_keys,
        "rotate": rotate_keys,
        "status": lambda config: BackupKeys(config).metadata(),
    }[args.command]
    print(json.dumps(action(settings)))


if __name__ == "__main__":
    main()
