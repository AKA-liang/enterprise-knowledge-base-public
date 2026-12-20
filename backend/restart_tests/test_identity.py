import json
from dataclasses import replace
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.restart.models import AuditEvent, Membership, Operation, RoleAssignment, User
from app.restart.schemas import login_key
from app.restart.service import reconcile_operation


@pytest.mark.acceptance("AUTH01", "I01", "I02")
def test_unique_normalized_username_optional_repeated_contacts(runtime, create_account):
    employee = create_account("  Ａｌｉｃｅ  ", email="same@example.com", phone="123")
    customer = create_account("alice-customer", "customer", email="same@example.com", phone="123")
    blank = create_account("without-contact")
    assert employee["id"] != customer["id"]
    assert blank["email"] is None and blank["phone"] is None
    response = runtime.request(
        "POST",
        "/api/v1/admin/accounts",
        {
            "username": "aLiCe",
            "account_kind": "employee",
            "temporary_password": "other-password",
        },
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "USERNAME_ALREADY_EXISTS"
    assert runtime.provider.create_count == 3
    with runtime.factory() as db:
        row = db.get(User, employee["id"])
        assert row.login_key == login_key("ALICE") == "alice"
        assert row.idp_subject != db.get(User, customer["id"]).idp_subject


@pytest.mark.acceptance("AUTH02", "AUTH03")
def test_direct_multi_membership_and_compatible_roles(runtime, create_account, create_department):
    a = create_department("A")
    b = create_department("B")
    child = create_department("A1", a["id"])
    user = create_account()
    path = f"/api/v1/admin/accounts/{user['id']}"
    result = runtime.request(
        "PUT",
        path + "/department-memberships",
        {
            "department_ids": [a["id"], b["id"]],
        },
        revision=user["revision"],
    )
    assert result.status_code == 200
    user = result.json()["resource"]
    assignments = [
        {"role": "system_admin", "scope_kind": "company"},
        {"role": "company_knowledge_admin", "scope_kind": "company"},
        {"role": "department_knowledge_admin", "scope_kind": "department", "scope_id": a["id"]},
    ]
    result = runtime.request(
        "PUT", path + "/role-assignments", {"assignments": assignments}, revision=user["revision"]
    )
    assert result.status_code == 200
    with runtime.factory() as db:
        subject = db.get(User, user["id"]).idp_subject
    me = runtime.request("GET", "/api/v1/me", subject=subject).json()
    assert set(me["department_ids"]) == {a["id"], b["id"]}
    assert child["id"] not in me["department_ids"]
    assert {r["role"] for r in me["role_assignments"]} == {
        "system_admin",
        "company_knowledge_admin",
        "department_knowledge_admin",
    }
    assert {"identity.read", "identity.admin", "customer.admin", "documents.worklist"} <= set(
        me["capabilities"]
    )
    # Direct-only membership: joining A1 never adds A to this employee.
    user = result.json()["resource"]
    changed = runtime.request(
        "PUT",
        path + "/department-memberships",
        {
            "department_ids": [child["id"]],
        },
        revision=user["revision"],
    )
    assert changed.status_code == 200
    assert runtime.request("GET", "/api/v1/me", subject=subject).json()["department_ids"] == [
        child["id"]
    ]


@pytest.mark.acceptance("AUTH03", "API01")
def test_revocation_blocks_old_credentials_and_idempotent_replay(runtime, create_account):
    user = create_account()
    path = f"/api/v1/admin/accounts/{user['id']}"
    granted = runtime.request(
        "PUT",
        path + "/role-assignments",
        {
            "assignments": [{"role": "system_admin", "scope_kind": "company"}],
        },
        revision=user["revision"],
    ).json()["resource"]
    with runtime.factory() as db:
        subject = db.get(User, user["id"]).idp_subject
    key = str(uuid4())
    first = runtime.request(
        "POST", "/api/v1/admin/departments", {"name": "owned"}, key=key, subject=subject
    )
    assert first.status_code == 201
    runtime.request(
        "PUT", path + "/role-assignments", {"assignments": []}, revision=granted["revision"]
    )
    second = runtime.request(
        "POST", "/api/v1/admin/departments", {"name": "owned"}, key=key, subject=subject
    )
    assert second.status_code == 403
    assert second.json()["error"]["code"] == "ACTION_FORBIDDEN"
    assert runtime.request("GET", "/api/v1/admin/accounts", subject=subject).status_code == 403


def test_customer_cannot_receive_employee_roles_or_memberships_even_via_db(
    runtime,
    create_account,
    create_department,
):
    customer = create_account("customer", "customer")
    department = create_department()
    path = f"/api/v1/admin/accounts/{customer['id']}"
    for suffix, body in [
        ("/department-memberships", {"department_ids": [department["id"]]}),
        ("/role-assignments", {"assignments": [{"role": "system_admin", "scope_kind": "company"}]}),
    ]:
        result = runtime.request("PUT", path + suffix, body, revision=customer["revision"])
        assert result.status_code == 403
    with runtime.factory() as db:
        db.add(
            RoleAssignment(
                user_id=customer["id"],
                account_kind="employee",
                role="system_admin",
                scope_kind="company",
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()
        db.add(
            Membership(
                user_id=customer["id"], department_id=department["id"], account_kind="employee"
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()


@pytest.mark.acceptance("AUTH02", "AUTH03")
def test_department_deactivation_removes_only_its_effective_members_and_roles(
    runtime,
    create_account,
    create_department,
):
    a, b = create_department("A"), create_department("B")
    user = create_account()
    path = f"/api/v1/admin/accounts/{user['id']}"
    user = runtime.request(
        "PUT",
        path + "/department-memberships",
        {
            "department_ids": [a["id"], b["id"]],
        },
        revision=user["revision"],
    ).json()["resource"]
    runtime.request(
        "PUT",
        path + "/role-assignments",
        {
            "assignments": [
                {
                    "role": "department_knowledge_admin",
                    "scope_kind": "department",
                    "scope_id": a["id"],
                },
                {"role": "company_knowledge_admin", "scope_kind": "company"},
            ]
        },
        revision=user["revision"],
    )
    with runtime.factory() as db:
        subject = db.get(User, user["id"]).idp_subject
    old = runtime.request("GET", "/api/v1/me", subject=subject).json()
    response = runtime.request(
        "POST",
        f"/api/v1/admin/departments/{a['id']}/status-events",
        {"action": "deactivate"},
        revision=a["revision"],
    )
    assert response.status_code == 200
    new = runtime.request("GET", "/api/v1/me", subject=subject).json()
    assert new["department_ids"] == [b["id"]]
    assert [r["role"] for r in new["role_assignments"]] == ["company_knowledge_admin"]
    assert new["access_revision"] > old["access_revision"]


def test_parent_cycle_and_invalid_assignment_rejected_without_partial_write(
    runtime,
    create_account,
    create_department,
):
    a = create_department("A")
    child = create_department("child", a["id"])
    response = runtime.request(
        "PATCH",
        f"/api/v1/admin/departments/{a['id']}",
        {
            "parent_id": child["id"],
        },
        revision=a["revision"],
    )
    assert response.status_code == 400
    user = create_account()
    response = runtime.request(
        "PUT",
        f"/api/v1/admin/accounts/{user['id']}/department-memberships",
        {
            "department_ids": [a["id"], str(uuid4())],
        },
        revision=user["revision"],
    )
    assert response.status_code == 404
    with runtime.factory() as db:
        assert list(db.scalars(select(Membership).where(Membership.user_id == user["id"]))) == []


@pytest.mark.acceptance("OPS04", "API01")
def test_unknown_create_reconciles_exact_original_binding_without_recreation(runtime):
    runtime.provider.mode = "unknown_after"
    key = str(uuid4())
    body = {
        "username": "unknown",
        "account_kind": "employee",
        "temporary_password": "never-persist-this",
    }
    first = runtime.request("POST", "/api/v1/admin/accounts", body, key=key)
    assert first.status_code == 202
    op_id = first.json()["operation_id"]
    assert first.json()["state"] == "pending_reconciliation"
    repeated = runtime.request("POST", "/api/v1/admin/accounts", body, key=key)
    assert repeated.json()["operation_id"] == op_id and runtime.provider.create_count == 1
    with runtime.factory() as db:
        user = db.get(User, first.json()["resource"]["id"])
        assert user.status == "pending_identity" and user.idp_subject is None
        external = runtime.provider.find("unknown")
        # Same login key alone is insufficient to claim this identity.
        runtime.provider.users[external.subject] = replace(external, operation_id=str(uuid4()))
        assert (
            reconcile_operation(db, runtime.settings, runtime.provider, op_id).state
            == "pending_reconciliation"
        )
        assert db.get(User, user.id, populate_existing=True).idp_subject is None
        runtime.provider.users[external.subject] = external
        assert reconcile_operation(db, runtime.settings, runtime.provider, op_id).state == "applied"
        assert db.get(User, user.id, populate_existing=True).idp_subject == external.subject
        saved = json.dumps([e.__dict__ for e in db.scalars(select(AuditEvent))], default=str)
        saved += json.dumps([o.__dict__ for o in db.scalars(select(Operation))], default=str)
        assert "never-persist-this" not in saved
    assert runtime.provider.create_count == 1


def test_definite_identity_failure_has_no_login_and_can_use_a_new_command(runtime, create_account):
    runtime.provider.mode = "unavailable"
    response = runtime.request(
        "POST",
        "/api/v1/admin/accounts",
        {
            "username": "failed",
            "account_kind": "employee",
            "temporary_password": "private",
        },
    )
    assert response.status_code == 503
    op_id = response.json()["error"]["details"]["operation_id"]
    assert runtime.request("GET", f"/api/v1/operations/{op_id}").json()["state"] == "failed"
    with runtime.factory() as db:
        assert db.scalar(select(User).where(User.login_key == "failed")) is None
    runtime.provider.mode = None
    assert create_account("failed")["status"] == "active"


def test_disable_is_immediate_while_remote_unknown_and_enable_waits_for_confirmation(
    runtime, create_account
):
    user = create_account()
    with runtime.factory() as db:
        subject = db.get(User, user["id"]).idp_subject
    runtime.provider.mode = "unknown_before"
    path = f"/api/v1/admin/accounts/{user['id']}/status-events"
    disabled = runtime.request("POST", path, {"action": "disable"}, revision=user["revision"])
    assert disabled.status_code == 202
    assert runtime.request("GET", "/api/v1/me", subject=subject).status_code == 401
    runtime.provider.mode = None
    with runtime.factory() as db:
        reconcile_operation(db, runtime.settings, runtime.provider, disabled.json()["operation_id"])
    user = runtime.request("GET", f"/api/v1/admin/accounts/{user['id']}").json()
    runtime.provider.mode = "unknown_before"
    enabling = runtime.request("POST", path, {"action": "enable"}, revision=user["revision"])
    assert enabling.status_code == 202
    assert runtime.request("GET", "/api/v1/me", subject=subject).status_code == 401
    runtime.provider.mode = None
    with runtime.factory() as db:
        reconcile_operation(db, runtime.settings, runtime.provider, enabling.json()["operation_id"])
    assert runtime.request("GET", "/api/v1/me", subject=subject).status_code == 200
