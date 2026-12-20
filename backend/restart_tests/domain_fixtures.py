from uuid import uuid4

from app.restart.models import (
    Document,
    DocumentGrant,
    DocumentVersion,
    FileObject,
    IndexGeneration,
    Installation,
    ProcessingPolicy,
    ScanReceipt,
    User,
    VersionSafetyState,
    now,
)


def subject(runtime, account):
    with runtime.factory() as db:
        return db.get(User, account["id"]).idp_subject


def seed_document(
    runtime, owner_id, *, scopes=(), origin="manual", title="有效标题", maintainer=None
):
    """Controlled metadata/scan facts only; never claims a real scanner or intake flow."""
    with runtime.factory.begin() as db:
        doc = Document(
            origin_kind=origin,
            personal_owner_id=owner_id if origin == "manual" else None,
            original_uploader_id=owner_id,
            maintainer_id=maintainer or owner_id,
            first_shared_at=now() if scopes else None,
        )
        db.add(doc)
        db.flush()
        version = add_version(db, doc, owner_id, 1, title)
        doc.current_version_id, doc.title = version.id, title
        for kind, target in scopes:
            db.add(
                DocumentGrant(
                    document_id=doc.id,
                    target_kind=kind,
                    state="active",
                    activation_request_id=str(uuid4()),
                    department_id=target if kind == "department" else None,
                    customer_unit_id=target if kind == "customer_unit" else None,
                    customer_user_id=target if kind == "customer_account" else None,
                )
            )
        db.add(ProcessingPolicy(document_id=doc.id, external_processing_forbidden=False))
        db.get(Installation, 1).revision += 1
        db.flush()
        return {"id": doc.id, "version_id": version.id, "revision": doc.revision}


def add_version(db, doc, creator, number, title):
    obj = FileObject(storage_ref=f"fixture/{uuid4()}", sha256="f" * 64, size=10)
    db.add(obj)
    db.flush()
    version = DocumentVersion(
        document_id=doc.id,
        version_number=number,
        object_id=obj.id,
        display_title=title,
        original_filename=title + ".docx",
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        created_by=creator,
    )
    db.add(version)
    db.flush()
    receipt = ScanReceipt(
        object_id=obj.id,
        sha256=obj.sha256,
        size=obj.size,
        engine_ref="controlled-fixture",
        evidence_kind="test",
        policy_revision=1,
        result="passed",
    )
    db.add(receipt)
    db.flush()
    db.add(
        VersionSafetyState(version_id=version.id, state="passed", effective_receipt_id=receipt.id)
    )
    db.flush()
    generation = IndexGeneration(
        version_id=version.id, profile_ref="controlled-fixture", state="ready"
    )
    db.add(generation)
    db.flush()
    if number == 1:
        doc.current_generation_id = generation.id
    return version


def new_unit(runtime, name="客户单位"):
    response = runtime.request("POST", "/api/v1/admin/customer-units", {"name": name})
    assert response.status_code == 201, response.text
    return response.json()["resource"]


def join_unit(runtime, account, unit):
    request = runtime.request(
        "POST",
        "/api/v1/customer-membership-requests",
        {"unit_id": unit["id"]},
        subject=subject(runtime, account),
    )
    assert request.status_code == 201, request.text
    row = request.json()["resource"]
    response = runtime.request(
        "POST",
        f"/api/v1/admin/customer-membership-requests/{row['id']}/decisions",
        {"decision": "approve"},
        revision=row["revision"],
    )
    assert response.status_code == 200, response.text
    return response
