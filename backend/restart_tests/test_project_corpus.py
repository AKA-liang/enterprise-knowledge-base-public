"""Existing personal-library rules apply to real project documentation too."""

import hashlib
import subprocess
from pathlib import Path

import pytest
from domain_fixtures import subject
from project_corpus import documentation_paths, import_personal_documents
from test_domain_postgres import creator

pytestmark = pytest.mark.acceptance("FMT01", "AUTH04", "AUTH05", "BOOT01")


def repository(path):
    path.mkdir()
    (path / "docs").mkdir()
    (path / "secrets").mkdir()
    (path / "README.md").write_text(
        "# Real project notes\nProject code is P027.\n", encoding="utf-8"
    )
    (path / "docs/guide.md").write_text(
        "# Guide\nThe saved original value is 73.\n", encoding="utf-8"
    )
    (path / "secrets/private.md").write_text("Not project documentation.\n", encoding="utf-8")
    subprocess.run(["git", "init", "--quiet", str(path)], check=True, capture_output=True)
    subprocess.run(["git", "add", "--all"], cwd=path, check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "--quiet",
            "-m",
            "fixture documentation",
        ],
        cwd=path,
        check=True,
        capture_output=True,
    )
    return path


def test_documentation_selection_excludes_secrets_and_unrelated_markdown(tmp_path):
    root = repository(tmp_path / "repo")
    (root / "AGENTS.md").write_text(
        "Agent instructions are not documentation inputs.", encoding="utf-8"
    )
    assert [p.relative_to(root).as_posix() for p in documentation_paths(root)] == [
        "README.md",
        "docs/guide.md",
    ]


def test_project_files_use_actual_private_intake_and_remain_invisible_to_other_actors(
    runtime, tmp_path
):
    r = runtime
    root = repository(tmp_path / "repo")
    result = import_personal_documents(r, root, tmp_path / "snapshot")
    assert result["count"] == 2 and result["visibility"] == "employee_private"
    assert result["owner_user_id"] == r.admin_id
    other = creator(r)("other-employee")
    customer = creator(r)("other-customer", kind="customer")
    assert r.client.post("/api/v1/public/sessions").status_code == 201
    for item in result["items"]:
        owner_view = r.request("GET", f"/api/v1/documents/{item['document_id']}")
        assert owner_view.status_code == 200 and owner_view.json()["first_shared_at"] is None
        for actor in [other, customer]:
            denied = r.request(
                "GET", f"/api/v1/documents/{item['document_id']}", subject=subject(r, actor)
            )
            assert (
                denied.status_code == 404 and denied.json()["error"]["code"] == "RESOURCE_NOT_FOUND"
            )
        assert r.client.get(f"/api/v1/public/documents/{item['document_id']}").status_code == 404
        found = r.request(
            "POST",
            "/api/v1/knowledge/search",
            {
                "query": "P027" if item["path"] == "README.md" else "73",
                "selection": {"mode": "documents", "document_ids": [item["document_id"]]},
            },
        )
        assert found.status_code == 200 and found.json()["items"]
        assert all(h["version_id"] == item["version_id"] for h in found.json()["items"])


def test_project_import_refuses_non_test_runtime_before_snapshot_or_upload(runtime, tmp_path):
    runtime.settings.environment = "production"
    with pytest.raises(ValueError):
        import_personal_documents(runtime, Path.cwd(), tmp_path / "snapshot")
    assert not (tmp_path / "snapshot").exists()


def test_api_contract_is_a_private_text_original_with_unchanged_bytes(runtime, tmp_path):
    from local_acceptance import assert_originals, parsed_lines

    r = runtime
    root = repository(tmp_path / "repo")
    api = root / "docs/api/restart-openapi.yaml"
    api.parent.mkdir()
    original = b"openapi: 3.1.0\ninfo:\n  title: API-CONTRACT-38\n"
    api.write_bytes(original)
    result = import_personal_documents(r, root, tmp_path / "snapshot")
    assert result["count"] == 3
    item = next(i for i in result["items"] if i["path"] == "docs/api/restart-openapi.yaml")
    assert item["admitted_filename"] == "docs__api__restart-openapi.yaml.txt"
    assert item["sha256"] == hashlib.sha256(original).hexdigest()
    assert_originals(r.request, result)
    assert parsed_lines(r, result, tmp_path / "snapshot") == 7
