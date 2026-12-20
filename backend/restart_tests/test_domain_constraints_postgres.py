from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from domain_fixtures import add_version, seed_document, subject
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from test_domain_postgres import creator

from app.restart.models import CustomerMembership, Document, RoleAssignment, VersionCandidate


@pytest.mark.acceptance("BOOT01", "INV03")
def test_native_schema_comparison_and_company_role_unique_guard(postgres_runtime):
    r = postgres_runtime
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.restart.ini"))
    config.attributes.update(restart_settings=r.settings, restart_engine=r.engine)
    command.check(config)
    with r.factory() as db, pytest.raises(IntegrityError):
        db.add(RoleAssignment(user_id=r.admin_id, role="system_admin", scope_kind="company"))
        db.commit()


@pytest.mark.acceptance("INV01", "INV03", "AUTH06")
@pytest.mark.parametrize("guard", ["one_customer_unit", "one_manual_candidate"])
def test_native_single_current_constraints(postgres_runtime, guard):
    r = postgres_runtime
    user = creator(r)(kind="customer" if guard == "one_customer_unit" else "employee")
    if guard == "one_customer_unit":
        request = r.request(
            "POST",
            "/api/v1/customer-membership-requests",
            {"proposed_unit_name": "unit"},
            subject=subject(r, user),
        ).json()["resource"]
        r.request(
            "POST",
            f"/api/v1/admin/customer-membership-requests/{request['id']}/decisions",
            {"decision": "approve"},
            revision=1,
        )
        with r.factory() as db, pytest.raises(IntegrityError):
            current = db.scalar(select(CustomerMembership))
            db.add(
                CustomerMembership(
                    customer_user_id=user["id"],
                    unit_id=current.unit_id,
                    approved_request_id=request["id"],
                )
            )
            db.commit()
    else:
        doc = seed_document(r, user["id"])
        with r.factory.begin() as db:
            row = db.get(Document, doc["id"])
            one = add_version(db, row, user["id"], 2, "candidate one")
            two = add_version(db, row, user["id"], 3, "candidate two")
            db.add(
                VersionCandidate(
                    document_id=row.id,
                    version_id=one.id,
                    origin="manual",
                    state="pending_review",
                    submitted_by=user["id"],
                )
            )
            second_id = two.id
        with r.factory() as db, pytest.raises(IntegrityError):
            db.add(
                VersionCandidate(
                    document_id=doc["id"],
                    version_id=second_id,
                    origin="manual",
                    state="pending_review",
                    submitted_by=user["id"],
                )
            )
            db.commit()
