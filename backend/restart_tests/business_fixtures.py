"""Synthetic registered source contract; it is not an OA/project vendor adapter."""

import base64
from uuid import uuid4

from sqlalchemy import select

from app.restart import source_worker
from app.restart.file_worker import run_one as file_one
from app.restart.models import Installation, RoleAssignment
from app.restart.source_models import BusinessObject, BusinessType, SourceSyncRun
from app.restart.source_registration import register

TOKEN = "synthetic-connector-only-token-00000000001"


def provision(r):
    with r.factory.begin() as db:
        db.add(
            RoleAssignment(user_id=r.admin_id, role="company_knowledge_admin", scope_kind="company")
        )
        db.get(Installation, 1).revision += 1
        connection = register(
            db,
            name="测试项目来源",
            kind="project",
            configuration_ref="synthetic-project-v1",
            token=TOKEN,
            ordering_contract="synthetic-monotonic-v1",
            types={
                "project": {
                    "name": {"type": "text", "lookup": True},
                    "status": {"type": "text"},
                    "owner": {"type": "text"},
                    "progress": {"type": "number"},
                    "private_note": {"type": "text"},
                    "attachments": {"type": "attachments"},
                }
            },
        )
    return connection


def event(connection, key="P-001", version="v1", sequence=1, **extra):
    return {
        "connection_ref": connection,
        "object_kind": "record",
        "external_key": key,
        "source_version_key": version,
        "ordering_evidence": {"contract": "synthetic-monotonic-v1", "sequence": sequence},
        "state": "active",
        "source_updated_at": "2026-10-20T00:00:00Z",
        "type_code": "project",
        "raw_fields": {
            "name": "青松项目",
            "status": "实施中",
            "owner": "林晓",
            "progress": 42,
            "private_note": "INTERNAL-ONLY-9281",
        },
        **extra,
    }


def send(r, payload, *, token=TOKEN, key=None):
    return r.client.post(
        "/api/v1/internal/source-events",
        json=payload,
        headers={"X-Source-Token": token, "Idempotency-Key": key or str(uuid4())},
    )


def drain(r, **extra):
    from test_file_intake import ControlledScanner

    for _ in range(20):
        worked = source_worker.run_one(
            r.factory,
            r.settings,
            scanner=extra.get("scanner", ControlledScanner()),
            processor=extra.get("processor"),
        )
        if not worked:
            break
    for _ in range(10):
        if not file_one(
            r.factory,
            r.settings,
            scanner=extra.get("scanner", ControlledScanner()),
            processor=extra.get("processor"),
        ):
            break


def ingest(r, connection, **extra):
    response = send(r, event(connection, **extra))
    assert response.status_code == 202, response.text
    drain(r)
    with r.factory() as db:
        row = db.get(SourceSyncRun, response.json()["sync_run_id"])
        assert row.state == "effective", row.safe_error
        obj = db.scalar(select(BusinessObject).where(BusinessObject.identity_id == row.identity_id))
        return obj.id


def object_view(r, identity):
    response = r.request("GET", "/api/v1/business/objects")
    assert response.status_code == 200, response.text
    return next(o for o in response.json()["items"] if o["id"] == identity)


def grants(r, identity, targets):
    current = object_view(r, identity)
    response = r.request(
        "PUT",
        f"/api/v1/business/objects/{identity}/grants",
        {"targets": targets},
        revision=current["revision"],
    )
    assert response.status_code == 200, response.text
    return response.json()["resource"]


def fields(r, codes):
    with r.factory() as db:
        typ = db.scalar(select(BusinessType))
        type_id = typ.id
    current = r.request("GET", f"/api/v1/business/object-types/{type_id}/customer-fields")
    response = r.request(
        "PUT",
        f"/api/v1/business/object-types/{type_id}/customer-fields",
        {"allowed_field_codes": codes},
        revision=current.json()["revision"],
    )
    assert response.status_code == 200, response.text
    return response.json()["resource"]


def document_event(
    connection, version="v1", sequence=1, text="青松项目制度：项目例会每周一召开。", **extra
):
    return event(
        connection,
        key="document-1",
        version=version,
        sequence=sequence,
        object_kind="document",
        type_code=None,
        raw_fields=None,
        title="项目制度",
        filename="制度.txt",
        declared_format="txt",
        content_base64=base64.b64encode(text.encode()).decode(),
        **extra,
    )
