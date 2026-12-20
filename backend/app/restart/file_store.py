"""Instance-scoped immutable files. No filename or caller-supplied storage path is used."""

import hashlib
import os
from pathlib import Path

from app.core.errors import ApiError


class FileStore:
    def __init__(self, settings):
        self.root = settings.object_root
        self.limit = settings.upload_max_bytes

    def path(self, reference):
        parts = Path(reference).parts
        if not parts or any(p in {".", ".."} for p in parts) or Path(reference).is_absolute():
            raise ApiError(503, "STORAGE_UNAVAILABLE", "Invalid managed object reference.")
        target = self.root / reference
        for current in [self.root, *target.parents, target]:
            if current.is_symlink() or os.path.isjunction(current):
                raise ApiError(503, "STORAGE_UNAVAILABLE", "Managed files cannot use links.")
        if not target.resolve().is_relative_to(self.root.resolve()):
            raise ApiError(503, "STORAGE_UNAVAILABLE", "Invalid managed object reference.")
        return target

    def write(self, reference, data):
        target = self.path(reference)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        except FileExistsError:
            if self.read(reference) != data:
                raise ApiError(
                    409, "OBJECT_CONTENT_CONFLICT", "Managed content cannot be overwritten."
                ) from None
        except OSError as exc:
            raise ApiError(
                503, "STORAGE_UNAVAILABLE", "Managed content could not be stored."
            ) from exc

    def read(self, reference):
        try:
            path = self.path(reference)
            if path.stat().st_size > self.limit:
                raise ApiError(503, "OBJECT_CONTENT_MISMATCH", "Managed content exceeds its limit.")
            with path.open("rb") as handle:
                data = handle.read(self.limit + 1)
            if len(data) > self.limit:
                raise ApiError(503, "OBJECT_CONTENT_MISMATCH", "Managed content exceeds its limit.")
            return data
        except OSError as exc:
            raise ApiError(503, "STORAGE_UNAVAILABLE", "Managed content is unavailable.") from exc

    def remove(self, reference):
        try:
            self.path(reference).unlink(missing_ok=True)
        except OSError as exc:
            raise ApiError(503, "CLEANUP_INCOMPLETE", "Managed temporary content remains.") from exc


def checksum(data):
    return hashlib.sha256(data).hexdigest()


def object_reference(object_id):
    return f"originals/{object_id}.bin"


def part_reference(intake_id, number):
    return f"intakes/{intake_id}/{number}.part"
