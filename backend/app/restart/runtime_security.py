"""Observe local storage controls; missing evidence never becomes a security pass."""

import argparse
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from app.core.errors import ApiError
from app.restart.backup_keys import BackupKeys
from app.restart.config import RestartSettings
from app.restart.control import FactStore
from app.restart.database import create_database
from app.restart.models import Installation
from app.restart.private_files import verify_private


def windows_volume(drive):
    if os.name != "nt" or not re.fullmatch(r"[A-Za-z]:", drive):
        return None
    shell = shutil.which("pwsh")
    if not shell:
        return None
    command = (
        "$ErrorActionPreference='Stop'; "
        "try { $v=Get-CimInstance -Namespace root/cimv2/security/MicrosoftVolumeEncryption "
        "-ClassName Win32_EncryptableVolume -Filter \"DriveLetter='" + drive + "'\"; "
        "$c=Invoke-CimMethod -InputObject $v -MethodName GetConversionStatus; "
        "[pscustomobject]@{ProtectionStatus=$v.ProtectionStatus;ConversionStatus=$c.ConversionStatus;"
        "EncryptionPercentage=$c.EncryptionPercentage;ReturnValue=$c.ReturnValue} "
        "| ConvertTo-Json -Compress "
        "} catch { exit 2 }"
    )
    try:
        result = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-Command", command],
            capture_output=True,
            timeout=15,
            check=False,
        )
        return json.loads(result.stdout) if result.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def volume_verdict(observed):
    fields = ("ReturnValue", "ProtectionStatus", "ConversionStatus", "EncryptionPercentage")
    if not isinstance(observed, dict) or any(type(observed.get(key)) is not int for key in fields):
        return "unknown"
    if observed["ReturnValue"] != 0:
        return "unknown"
    return (
        "passed"
        if (
            observed["ProtectionStatus"] == observed["ConversionStatus"] == 1
            and observed["EncryptionPercentage"] == 100
        )
        else "failed"
    )


def audit_storage(settings, *, engine=None, volume_reader=windows_volume):
    checks = {}
    paths = {
        "originals": settings.object_root,
        "control": settings.facts_root,
        "backups": settings.backups_root,
        "native": settings.native_root,
        "agent_cache": settings.agent_files_root,
    }
    for label, path in paths.items():
        if not path.exists() and label in {"native", "agent_cache"}:
            checks[label + "_permissions"] = {"status": "not_created"}
            continue
        try:
            verify_private(path)
            checks[label + "_permissions"] = {
                "status": "passed",
                "evidence": "actual_os_permissions",
            }
        except OSError:
            checks[label + "_permissions"] = {
                "status": "failed",
                "safe_error": "PRIVATE_DIRECTORY_REQUIRED",
            }
    try:
        keys = BackupKeys(settings)
        checks["backup_keys"] = {
            "status": "passed",
            **keys.metadata(),
            "evidence": "actual_keyring_and_os_permissions",
        }
        paths["keys"] = keys.path.parent
    except ApiError as exc:
        checks["backup_keys"] = {"status": "failed", "safe_error": exc.code}
    head = None
    try:
        head, records = FactStore(settings).read()
        checks["fact_integrity"] = {
            "status": "passed",
            "records_verified": len(records),
            "evidence": "signed_chain_and_head",
        }
    except ApiError as exc:
        checks["fact_integrity"] = {"status": "failed", "safe_error": exc.code}
    url = make_url(settings.database_url.get_secret_value())
    checks["database_watermark"] = {"status": "unknown", "safe_error": "DATABASE_NOT_OBSERVED"}
    checks["database_transport"] = {
        "status": "development_only" if settings.environment in {"local", "test"} else "unknown",
        "configured_sslmode": url.query.get("sslmode"),
        "negotiated_ssl": None,
    }
    if engine is not None and (url.get_backend_name() == "sqlite" or url.host == "127.0.0.1"):
        try:
            with engine.connect() as db:
                marker = db.execute(
                    select(Installation.control_sequence, Installation.control_digest).where(
                        Installation.id == 1
                    )
                ).one()
                checks["database_watermark"] = {
                    "status": "passed"
                    if head
                    and marker.control_sequence == head["sequence"]
                    and (not marker.control_sequence or marker.control_digest == head["digest"])
                    else "failed"
                }
                if url.get_backend_name() == "postgresql":
                    directory = db.scalar(text("SHOW data_directory"))
                    if directory and Path(directory).exists():
                        paths["database"] = Path(directory)
                    ssl = db.scalar(
                        text("SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()")
                    )
                    checks["database_transport"]["negotiated_ssl"] = ssl
                    if settings.environment not in {"local", "test"}:
                        checks["database_transport"]["status"] = (
                            "passed"
                            if ssl is True and url.query.get("sslmode") == "verify-full"
                            else "failed"
                        )
                elif url.database:
                    paths["database"] = Path(url.database)
        except (SQLAlchemyError, OSError, ValueError):
            checks["database_watermark"] = {
                "status": "unknown",
                "safe_error": "DATABASE_OBSERVATION_FAILED",
            }
    if "database" in paths:
        try:
            verify_private(paths["database"])
            checks["database_permissions"] = {
                "status": "passed",
                "evidence": "actual_database_location_os_permissions",
            }
        except OSError:
            checks["database_permissions"] = {
                "status": "failed",
                "safe_error": "PRIVATE_DIRECTORY_REQUIRED",
            }
    else:
        checks["database_storage"] = {
            "status": "unknown",
            "safe_error": "ACTUAL_DATABASE_LOCATION_NOT_OBSERVED",
        }
    drives = sorted({path.resolve().drive for path in paths.values() if path.exists()})
    for drive in drives:
        observed = volume_reader(drive)
        checks["volume:" + (drive or "filesystem")] = {
            "status": volume_verdict(observed),
            "evidence": "os_volume_observation",
            "observed": observed,
        }
    statuses = [check["status"] for check in checks.values()]
    return {
        "instance_id": settings.instance_id,
        "environment": settings.environment,
        "checks": checks,
        "storage_security_passed": all(s in {"passed", "not_created"} for s in statuses),
        "business_data_modified": False,
        "not_assessed": [
            "real identity/scanner/provider facts",
            "external rollback protection",
            "production recovery and capacity targets",
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--database-check", action="store_true")
    args = parser.parse_args()
    settings = RestartSettings()
    engine = None
    if args.database_check:
        url = make_url(settings.database_url.get_secret_value())
        if url.get_backend_name() != "sqlite" and url.host != "127.0.0.1":
            raise ValueError("This local audit cannot connect to external databases.")
        engine = create_database(settings)
    try:
        report = audit_storage(settings, engine=engine)
    finally:
        if engine:
            engine.dispose()
    serialized = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        args.output.write_text(serialized, encoding="utf-8")
    print(serialized)
    raise SystemExit(0 if report["storage_security_passed"] else 2)


if __name__ == "__main__":
    main()
