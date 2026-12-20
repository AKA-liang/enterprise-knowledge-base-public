"""Delivery tools reject stale, failed, duplicate and uncovered evidence."""

from copy import deepcopy

import pytest

from scripts.export_restart_case_runs import source_manifest
from scripts.export_restart_stage_audit import build_audit, check_report, source_inventory

pytestmark = pytest.mark.acceptance("API04", "BOOT01", "OPS04")


def report():
    files, checksum = source_manifest()
    return {
        "source_files": files,
        "source_manifest_sha256": checksum,
        "cases": [
            {
                "subscenario_ref": "evidence-probe",
                "conclusion": "passed",
                "run_source_manifest_sha256": checksum,
            }
        ],
    }


@pytest.mark.parametrize("damage", ["stale", "missing_file", "failed", "duplicate", "skipped"])
def test_delivery_rejects_invalid_evidence(damage):
    value = report()
    if damage == "stale":
        value["source_manifest_sha256"] = "0" * 64
    elif damage == "missing_file":
        value["source_files"].pop()
    elif damage in {"failed", "skipped"}:
        value["cases"][0]["conclusion"] = damage
    else:
        value["cases"].append(deepcopy(value["cases"][0]))
    with pytest.raises(ValueError):
        check_report(value)


def test_delivery_requires_actual_route_success_and_denial_evidence():
    with pytest.raises(ValueError, match="Missing success/denial runtime evidence"):
        build_audit(report())


def test_restart_worker_inventory_has_current_gates_and_no_automatic_legacy_work():
    result = source_inventory()
    assert result["automatic_workers"] == result["automatic_legacy_schedules"] == []
    assert {worker["module"] for worker in result["workers"]} == {
        "app.restart.file_worker",
        "app.restart.chat_worker",
        "app.restart.retention",
        "app.restart.purge",
        "app.restart.source_worker",
        "app.restart.source_poller",
        "app.restart.agent_cache_worker",
    }
