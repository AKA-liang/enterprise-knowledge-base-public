"""Version-owned converter profiles, included in purge and local recovery."""

import hmac
import json
import os
import re
import tempfile
from contextlib import contextmanager
from uuid import UUID

from app.core.errors import ApiError
from app.restart.control import FactStore, canonical
from app.restart.file_store import FileStore


class NativeProfileStore(FileStore):
    def __init__(self, settings):
        configured = settings.native_profile_root or settings.data_root / "native"
        for path in [configured, *configured.parents]:
            if path.is_symlink() or os.path.isjunction(path):
                raise ApiError(503, "STORAGE_UNAVAILABLE", "Native profiles cannot use links.")
        super().__init__(settings)
        self.root, self.facts = settings.native_root, FactStore(settings)
        if any(
            self.root.is_relative_to(other) or other.is_relative_to(self.root)
            for other in [settings.object_root, settings.facts_root, settings.backups_root]
        ):
            raise ApiError(503, "STORAGE_UNAVAILABLE", "Native profiles need separate storage.")

    @contextmanager
    def allocate(self, version_id):
        owner = str(UUID(str(version_id)))
        self.path("check")
        self.root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="p-", dir=self.root) as name:
            from pathlib import Path

            folder = Path(name)
            value = {"version_id": owner, "profile": folder.name}
            self.write(
                f"{folder.name}/owner.json",
                canonical({**value, "signature": self.facts.sign(value)}),
            )
            yield folder

    def inventory(self):
        self.path("check")
        if not self.root.exists():
            return {}
        result = {}
        for folder in self.root.iterdir():
            try:
                if not re.fullmatch(r"p-[a-z0-9_]+", folder.name):
                    raise ValueError
                checked = self.path(folder.name)
                if not checked.is_dir():
                    raise ValueError
                value = json.loads(self.read(f"{folder.name}/owner.json"))
                if not isinstance(value, dict) or not isinstance(value.get("version_id"), str):
                    raise ValueError
                signature = value.pop("signature")
                if (
                    set(value) != {"version_id", "profile"}
                    or value["profile"] != folder.name
                    or str(UUID(value["version_id"])) != value["version_id"]
                    or not hmac.compare_digest(signature, self.facts.sign(value))
                ):
                    raise ValueError
                result[folder.name] = value["version_id"]
            except (OSError, ValueError, TypeError, KeyError) as exc:
                raise ApiError(
                    503, "PURGE_INVENTORY_INCOMPLETE", "Native profile inventory is unverified."
                ) from exc
        return result

    def owned(self, version_ids):
        owners = set(version_ids)
        return [name for name, owner in self.inventory().items() if owner in owners]

    def clear(self, version_ids):
        for name in self.owned(version_ids):
            directory = self.path(name)
            for path in sorted(directory.rglob("*"), key=lambda p: len(p.parts), reverse=True):
                reference = path.relative_to(self.root).as_posix()
                checked = self.path(reference)
                if checked.is_file():
                    self.remove(reference)
                elif checked.is_dir():
                    checked.rmdir()
            directory.rmdir()
