"""User-selected project documentation; ordinary employee-private file ingestion."""

import hashlib
import json
import subprocess

from domain_fixtures import subject
from knowledge_fixtures import upload

from app.restart.private_files import no_links

INTRODUCTIONS = {"README.md", "DEVELOPMENT.md", "current_state.md", "backend/README.md"}
API_CONTRACT = "docs/api/restart-openapi.yaml"


def documentation_paths(root):
    root = root.resolve()
    output = subprocess.check_output(
        [
            "git",
            "ls-files",
            "--cached",
            "--others",
            "--exclude-standard",
            "-z",
            "--",
            "*.md",
            API_CONTRACT,
        ],
        cwd=root,
    )
    paths = []
    for relative in sorted(set(output.decode("utf-8").split("\0")) - {""}):
        if relative not in INTRODUCTIONS and not relative.startswith("docs/"):
            continue
        path = no_links(root / relative)
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError("Documentation must remain inside the current project.")
        paths.append(path)
    if not paths:
        raise ValueError("Project documentation is required.")
    return paths


def import_personal_documents(runtime, root, directory):
    if runtime.settings.environment != "test" or runtime.settings.auth_mode != "dev":
        raise ValueError("Project acceptance ingestion requires an isolated test runtime.")
    if directory.exists():
        raise ValueError("Use a fresh immutable documentation snapshot directory.")
    paths = documentation_paths(root)
    directory.mkdir(parents=True)
    owner = {"id": runtime.admin_id}
    items = []
    for path in paths:
        relative = path.relative_to(root.resolve()).as_posix()
        data = path.read_bytes()
        data.decode("utf-8-sig")
        snapshot = directory / relative
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        snapshot.write_bytes(data)
        filename = relative.replace("/", "__") + (".txt" if relative == API_CONTRACT else "")
        candidate = upload(runtime, owner, data, filename=filename, title=relative)
        if candidate["processing_state"] != "ready":
            raise RuntimeError("Project documentation processing did not become ready.")
        document = runtime.request("GET", f"/api/v1/documents/{candidate['document_id']}").json()
        if (
            document["original_uploader_id"] != runtime.admin_id
            or document["first_shared_at"] is not None
            or document["scope_states"]
            or document["current_version_id"] != candidate["version_id"]
        ):
            raise RuntimeError("Project documents must remain employee-private.")
        items.append(
            {
                "path": relative,
                "admitted_filename": filename,
                "sha256": hashlib.sha256(data).hexdigest(),
                "bytes": len(data),
                "document_id": candidate["document_id"],
                "version_id": candidate["version_id"],
                "processing_state": candidate["processing_state"],
            }
        )
    result = {
        "corpus_kind": "real_project_documentation",
        "visibility": "employee_private",
        "owner_user_id": runtime.admin_id,
        "owner_subject": subject(runtime, owner),
        "repository_head": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=root, text=True
        ).strip(),
        "snapshot_kind": "working_tree_bytes",
        "count": len(items),
        "items": items,
    }
    (directory.parent / "project-documents.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return result
