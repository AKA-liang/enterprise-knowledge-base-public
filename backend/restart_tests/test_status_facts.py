from sqlalchemy import select

from app.restart.models import OutboxEvent, StatusEvent


def test_repeated_disable_does_not_create_a_new_effective_stop_time(runtime, create_account):
    account = create_account()
    path = f"/api/v1/admin/accounts/{account['id']}/status-events"
    first = runtime.request(
        "POST", path, {"action": "disable"}, revision=account["revision"]
    ).json()
    repeated = runtime.request(
        "POST", path, {"action": "disable"}, revision=first["resource"]["revision"]
    ).json()
    with runtime.factory() as db:
        events = list(db.scalars(select(StatusEvent).where(StatusEvent.user_id == account["id"])))
        assert len(events) == 1
        facts = db.scalar(
            select(OutboxEvent).where(
                OutboxEvent.operation_id == repeated["operation_id"],
                OutboxEvent.event_type == "account.disable.accepted",
            )
        ).payload
        assert facts["previous_status"] == facts["new_status"] == "disabled"
        assert facts["status_event_id"] is None


def test_inactive_department_assignments_remain_configured_but_not_effective(
    runtime,
    create_account,
    create_department,
):
    account = create_account()
    department = create_department()
    path = f"/api/v1/admin/accounts/{account['id']}"
    roles = [
        {
            "role": "department_knowledge_admin",
            "scope_kind": "department",
            "scope_id": department["id"],
        }
    ]
    account = runtime.request(
        "PUT", path + "/role-assignments", {"assignments": roles}, revision=account["revision"]
    ).json()["resource"]
    runtime.request(
        "POST",
        f"/api/v1/admin/departments/{department['id']}/status-events",
        {"action": "deactivate"},
        revision=department["revision"],
    )
    current = runtime.request("GET", path).json()
    assert len(current["role_assignments"]) == 1
    saved = runtime.request(
        "PUT",
        path + "/role-assignments",
        {
            "assignments": [*roles, {"role": "company_knowledge_admin", "scope_kind": "company"}],
        },
        revision=current["revision"],
    )
    assert saved.status_code == 200


def test_uuid_path_spelling_does_not_create_a_second_command(runtime, create_department):
    from uuid import uuid4

    department = create_department()
    path = f"/api/v1/admin/departments/{department['id']}"
    key = str(uuid4())
    first = runtime.request("PATCH", path, {"name": "once"}, key=key, revision=1)
    replay = runtime.request(
        "PATCH",
        f"/api/v1/admin/departments/{department['id'].upper()}",
        {"name": "once"},
        key=key,
        revision=1,
    )
    assert first.status_code == replay.status_code == 200
    assert first.json()["operation_id"] == replay.json()["operation_id"]
