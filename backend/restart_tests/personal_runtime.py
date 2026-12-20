"""Persistent loopback development profile; personal files never follow demo cleanup."""

import argparse
import json
import os
import re
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import select

from app.restart.identity import ExternalIdentity
from app.restart.models import User
from app.restart.private_files import no_links, restrict_new, verify_private

ROOT = Path(__file__).resolve().parents[2]


def personal_directory(value, *, root=ROOT):
    allowed = (root / "data/restart-personal").resolve()
    folder = no_links(value)
    if folder == allowed or not folder.is_relative_to(allowed):
        raise ValueError("Use an owned personal profile below data/restart-personal.")
    if folder.exists():
        verify_private(folder)
        if not (folder / "runtime.private.json").exists() and any(folder.iterdir()):
            raise ValueError("An existing personal profile needs its private ownership record.")
    else:
        folder.mkdir(parents=True)
        restrict_new(folder)
    return folder


@contextmanager
def instance_lock(folder):
    path = no_links(folder / ".runtime.lock")
    with path.open("a+b") as stream:
        if stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError("The personal profile is already running.") from exc
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def private_record(folder):
    path = no_links(folder / "runtime.private.json")
    if not path.exists():
        return None
    verify_private(path)
    if path.stat().st_size > 10000:
        raise ValueError("Invalid personal profile ownership record.")
    value = json.loads(path.read_bytes())
    if (
        not isinstance(value, dict)
        or value.get("format") != "restart-personal-profile-v1"
        or value.get("directory") != str(folder)
        or not re.fullmatch(r"restart_personal_[a-f0-9]{32}", value.get("schema", ""))
        or not re.fullmatch(r"rag-restart-personal-[a-f0-9]{12}", value.get("instance_id", ""))
        or not re.fullmatch(r"[a-f0-9]{64}", value.get("command_hmac_secret", ""))
    ):
        raise ValueError("Invalid personal profile ownership record.")
    return value


def save_private_record(folder, settings, schema):
    path = folder / "runtime.private.json"
    with path.open("xb") as stream:
        restrict_new(path)
        value = {
            "format": "restart-personal-profile-v1",
            "directory": str(folder),
            "schema": schema,
            "instance_id": settings.instance_id,
            "command_hmac_secret": settings.command_hmac_secret.get_secret_value(),
        }
        stream.write(json.dumps(value).encode())
        stream.flush()
        os.fsync(stream.fileno())


def resume_provider(factory, provider):
    # This is still a test identity adapter; unknown external creates stay unknown.
    with factory() as db:
        for user in db.scalars(select(User)):
            if user.idp_subject and user.status in {"active", "disabled", "offboarded"}:
                provider.users[user.idp_subject] = ExternalIdentity(
                    user.idp_subject,
                    user.login_key,
                    user.status == "active",
                    instance_id=provider.instance_id,
                )


def main():
    parser = argparse.ArgumentParser(description="Stop only the owned local personal profile.")
    parser.add_argument("--directory", type=Path, required=True)
    args = parser.parse_args()
    if not args.directory.exists():
        raise ValueError("The existing personal profile is required.")
    folder = personal_directory(args.directory)
    if not private_record(folder):
        raise ValueError("The existing personal ownership record is required.")
    flag = no_links(folder / "stop")
    flag.write_text("stop", encoding="utf-8")
    print("Stop requested; the personal database, files and versions are retained.")


if __name__ == "__main__":
    main()
