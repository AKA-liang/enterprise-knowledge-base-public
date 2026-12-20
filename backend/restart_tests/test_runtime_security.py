import json
from pathlib import Path

import pytest

from app.restart.runtime_security import audit_storage, volume_verdict

pytestmark = pytest.mark.acceptance("OPS01", "B01", "R01", "BOOT01")


@pytest.mark.parametrize(
    "observation",
    [
        None,
        {},
        {"verified": True},
        {"ReturnValue": 5},
        {
            "ReturnValue": False,
            "ProtectionStatus": 1,
            "ConversionStatus": 1,
            "EncryptionPercentage": 100,
        },
    ],
)
def test_missing_or_untyped_volume_evidence_is_never_an_encryption_pass(observation):
    assert volume_verdict(observation) == "unknown"


def test_actual_volume_fields_require_complete_encryption_and_active_protection():
    observed = {
        "ReturnValue": 0,
        "ProtectionStatus": 1,
        "ConversionStatus": 1,
        "EncryptionPercentage": 100,
    }
    assert volume_verdict(observed) == "passed"
    for key in ["ProtectionStatus", "ConversionStatus", "EncryptionPercentage"]:
        assert volume_verdict({**observed, key: 0}) == "failed"


def test_audit_verifies_keys_and_facts_but_retains_unknown_disk_and_development_tls(runtime):
    r = runtime
    report = audit_storage(r.settings, engine=r.engine, volume_reader=lambda _: None)
    assert report["checks"]["backup_keys"]["status"] == "passed"
    assert report["checks"]["fact_integrity"]["status"] == "passed"
    assert report["checks"]["database_watermark"]["status"] == "passed"
    assert report["checks"]["database_transport"]["status"] == "development_only"
    assert not report["storage_security_passed"]
    assert not report["business_data_modified"]
    serialized = json.dumps(report)
    material = json.loads(r.settings.backup_keyring_file.read_bytes())["keys"]
    assert r.settings.command_hmac_secret.get_secret_value() not in serialized
    assert all(entry["material"] not in serialized for entry in material.values())


def test_audit_checks_actual_database_permissions_instead_of_configuration(runtime, monkeypatch):
    from app.restart import runtime_security

    observed = []

    def permissions(path):
        observed.append(Path(path))
        raise OSError("Observed access to other accounts.")

    monkeypatch.setattr(runtime_security, "verify_private", permissions)
    report = audit_storage(runtime.settings, engine=runtime.engine, volume_reader=lambda _: None)
    database = Path(runtime.engine.url.database)
    assert database in observed
    assert report["checks"]["database_permissions"] == {
        "status": "failed",
        "safe_error": "PRIVATE_DIRECTORY_REQUIRED",
    }
    assert not report["storage_security_passed"]
