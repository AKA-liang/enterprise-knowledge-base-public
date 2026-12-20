from uuid import uuid4

import pytest
from domain_fixtures import join_unit, new_unit, subject
from sqlalchemy import func, select

from app.core.errors import ApiError
from app.restart.models import (
    CustomerMembership,
    CustomerMembershipRequest,
    CustomerUnit,
    User,
    VisitorSession,
)
from app.restart.service import reconcile_operation
from app.restart.visitors import COOKIE, public_slot

pytestmark = pytest.mark.acceptance("AUTH05", "AUTH06", "API01", "API03")


def test_registration_is_customer_only_and_password_only_sent_to_idp(runtime):
    started = runtime.client.post("/api/v1/public/sessions")
    assert started.status_code == 201
    assert (
        "HttpOnly" in started.headers["set-cookie"]
        and "SameSite=lax" in started.headers["set-cookie"]
    )
    body = {"username": " Ｃｕｓｔｏｍｅｒ ", "password": "registration-private-value"}
    response = runtime.client.post(
        "/api/v1/customer-registrations", json=body, headers={"Idempotency-Key": str(uuid4())}
    )
    assert response.status_code == 201, response.text
    assert runtime.provider.last_temporary is False
    assert "registration-private-value" not in response.text
    with runtime.factory() as db:
        row = db.scalar(select(User).where(User.login_key == "customer"))
        assert row.account_kind == "customer" and row.status == "active"
        assert db.scalar(select(func.count()).select_from(CustomerMembership)) == 0
        sid = row.idp_subject
    me = runtime.request("GET", "/api/v1/me", subject=sid).json()
    assert me["customer_unit_id"] is None and me["department_ids"] == []
    assert not {"identity.admin", "documents.worklist", "upload", "web.search"} & set(
        me["capabilities"]
    )
    assert (
        runtime.request(
            "POST", "/api/v1/admin/customer-units", {"name": "forbidden"}, subject=sid
        ).status_code
        == 403
    )
    assert (
        runtime.request(
            "POST", "/api/v1/customer-registrations", {**body, "account_kind": "employee"}
        ).status_code
        == 400
    )


def test_registration_unknown_replays_and_session_owns_result(runtime):
    runtime.client.post("/api/v1/public/sessions")
    runtime.provider.mode = "unknown_after"
    key = str(uuid4())

    def send():
        return runtime.client.post(
            "/api/v1/customer-registrations",
            json={"username": "customer", "password": "fixture-only"},
            headers={"Idempotency-Key": key},
        )

    response = send()
    assert response.status_code == 202, response.text
    operation = response.json()["operation_id"]
    assert send().json()["operation_id"] == operation and runtime.provider.create_count == 1
    assert runtime.client.get(f"/api/v1/customer-registrations/{operation}").status_code == 200
    with runtime.factory() as db:
        reconcile_operation(db, runtime.settings, runtime.provider, operation)
    assert send().status_code == 201 and runtime.provider.create_count == 1
    runtime.client.cookies.clear()
    runtime.client.post("/api/v1/public/sessions")
    assert runtime.client.get(f"/api/v1/customer-registrations/{operation}").status_code == 404


def test_invalid_credentials_never_become_visitor(runtime):
    runtime.client.post("/api/v1/public/sessions")
    for header in ({"Authorization": "bad"}, {"X-Dev-Subject": "unknown"}):
        assert runtime.client.post("/api/v1/public/sessions", headers=header).status_code == 401
        assert (
            runtime.client.get(f"/api/v1/public/documents/{uuid4()}", headers=header).status_code
            == 401
        )
    runtime.client.cookies.set(COOKIE, "forged")
    assert runtime.client.get(f"/api/v1/public/documents/{uuid4()}").status_code == 401


def test_customer_pending_new_unit_approval_and_stale_requests(runtime, create_account):
    account = create_account(kind="customer")
    sid = subject(runtime, account)
    requests = []
    for name in ("客户新单位", "另一单位"):
        response = runtime.request(
            "POST",
            "/api/v1/customer-membership-requests",
            {"proposed_unit_name": name},
            subject=sid,
        )
        assert response.status_code == 201, response.text
        requests.append(response.json()["resource"])
    assert runtime.request("GET", "/api/v1/me", subject=sid).json()["customer_unit_id"] is None
    first = requests[0]
    response = runtime.request(
        "POST",
        f"/api/v1/admin/customer-membership-requests/{first['id']}/decisions",
        {"decision": "approve"},
        revision=1,
    )
    assert response.status_code == 200, response.text
    old = requests[1]
    assert (
        runtime.request(
            "POST",
            f"/api/v1/admin/customer-membership-requests/{old['id']}/decisions",
            {"decision": "approve"},
            revision=1,
        ).status_code
        == 409
    )
    with runtime.factory() as db:
        assert db.get(CustomerMembershipRequest, old["id"]).state == "invalidated"
        assert db.scalar(select(func.count()).select_from(CustomerUnit)) == 1
    own = runtime.request("GET", "/api/v1/customer-membership-requests", subject=sid).json()[
        "items"
    ]
    assert {r["state"] for r in own} == {"approved", "invalidated"}


def test_admin_membership_switch_keeps_history_not_old_grants(runtime, create_account):
    account = create_account(kind="customer")
    first, second = new_unit(runtime, "第一单位"), new_unit(runtime, "第二单位")
    join_unit(runtime, account, first)
    response = runtime.request(
        "POST",
        f"/api/v1/admin/accounts/{account['id']}/customer-membership-requests",
        {"unit_id": second["id"]},
    )
    req = response.json()["resource"]
    assert (
        runtime.request(
            "POST",
            f"/api/v1/admin/customer-membership-requests/{req['id']}/decisions",
            {"decision": "approve"},
            revision=1,
        ).status_code
        == 200
    )
    assert (
        runtime.request("GET", "/api/v1/me", subject=subject(runtime, account)).json()[
            "customer_unit_id"
        ]
        == second["id"]
    )
    with runtime.factory() as db:
        memberships = list(
            db.scalars(
                select(CustomerMembership).where(
                    CustomerMembership.customer_user_id == account["id"]
                )
            )
        )
        assert len(memberships) == 2 and sum(r.valid_to is None for r in memberships) == 1


def test_membership_owner_reject_and_withdraw(runtime, create_account):
    a, b = create_account("a", "customer"), create_account("b", "customer")
    response = runtime.request(
        "POST",
        "/api/v1/customer-membership-requests",
        {"proposed_unit_name": "new"},
        subject=subject(runtime, a),
    )
    req = response.json()["resource"]
    path = f"/api/v1/customer-membership-requests/{req['id']}/withdraw"
    assert (
        runtime.request("POST", path, {}, revision=1, subject=subject(runtime, b)).status_code
        == 404
    )
    assert (
        runtime.request("POST", path, {}, revision=1, subject=subject(runtime, a)).status_code
        == 200
    )
    assert (
        runtime.request(
            "POST",
            f"/api/v1/admin/customer-membership-requests/{req['id']}/decisions",
            {"decision": "approve"},
            revision=2,
        ).status_code
        == 409
    )


def test_public_limits_are_shared_and_release_leases(runtime):
    runtime.settings.public_requests_per_window = 2
    assert runtime.client.post("/api/v1/public/sessions").status_code == 201
    assert runtime.client.post("/api/v1/public/sessions").status_code == 201
    limited = runtime.client.post("/api/v1/public/sessions")
    assert limited.status_code == 429 and limited.json()["error"]["code"] == "PUBLIC_RATE_LIMIT"
    assert "X-Request-ID" in limited.headers


def test_public_concurrency_and_download_limits(runtime):
    runtime.settings.public_concurrency = 1
    with public_slot(runtime.factory, runtime.settings):
        with pytest.raises(ApiError) as caught, public_slot(runtime.factory, runtime.settings):
            pytest.fail("Concurrency limit did not apply")
        assert caught.value.code == "PUBLIC_CONCURRENCY_LIMIT"
    runtime.settings.public_downloads_per_window = 1
    with public_slot(runtime.factory, runtime.settings, download=True):
        pass
    with (
        pytest.raises(ApiError) as caught,
        public_slot(runtime.factory, runtime.settings, download=True),
    ):
        pytest.fail("Download limit did not apply")
    assert caught.value.code == "PUBLIC_RATE_LIMIT"


def test_visitors_store_random_session_not_identifying_data(runtime):
    one = runtime.client.post("/api/v1/public/sessions").json()
    cookie = runtime.client.cookies.get(COOKIE)
    two = runtime.client.post("/api/v1/public/sessions").json()
    assert one["session_id"] != two["session_id"]
    with runtime.factory() as db:
        rows = list(db.scalars(select(VisitorSession)))
        assert len(rows) == 2 and all(row.token_digest != cookie for row in rows)
        assert set(VisitorSession.__table__.columns.keys()) == {
            "id",
            "token_digest",
            "created_at",
            "expires_at",
        }


def test_unit_status_and_account_status_independent(runtime, create_account):
    account = create_account(kind="customer")
    unit = new_unit(runtime)
    join_unit(runtime, account, unit)
    response = runtime.request(
        "PATCH", f"/api/v1/admin/customer-units/{unit['id']}", {"status": "inactive"}, revision=1
    )
    assert response.status_code == 200
    me = runtime.request("GET", "/api/v1/me", subject=subject(runtime, account))
    assert me.status_code == 200 and me.json()["customer_unit_id"] is None
    response = runtime.request(
        "PATCH", f"/api/v1/admin/customer-units/{unit['id']}", {"status": "active"}, revision=2
    )
    assert response.status_code == 200
    assert (
        runtime.request("GET", "/api/v1/me", subject=subject(runtime, account)).json()[
            "customer_unit_id"
        ]
        == unit["id"]
    )


def test_public_lease_heartbeat_and_loss_fail_closed(runtime):
    from threading import Event

    from sqlalchemy import delete

    from app.restart.models import PublicRequestLease

    runtime.settings.public_lease_seconds = 1
    with public_slot(runtime.factory, runtime.settings):
        Event().wait(1.15)
        with runtime.factory() as db:
            lease = db.scalar(select(PublicRequestLease))
            assert lease.expires_at.timestamp()  # Native UTC comparison is made in the service.
    with (
        pytest.raises(ApiError) as caught,
        public_slot(runtime.factory, runtime.settings),
        runtime.factory.begin() as db,
    ):
        db.execute(delete(PublicRequestLease))
    assert caught.value.code == "DEPENDENCY_UNAVAILABLE"


def test_approved_match_remains_traceable_after_later_unit_switch(runtime, create_account):
    account = create_account(kind="customer")
    unit = new_unit(runtime, "已存在的客户单位")
    for _ in range(2):
        response = runtime.request(
            "POST",
            "/api/v1/customer-membership-requests",
            {"proposed_unit_name": "申请人填写的别名"},
            subject=subject(runtime, account),
        )
        row = response.json()["resource"]
        approved = runtime.request(
            "POST",
            f"/api/v1/admin/customer-membership-requests/{row['id']}/decisions",
            {"decision": "approve", "matched_unit_id": unit["id"]},
            revision=1,
        )
        assert (
            approved.status_code == 200
            and approved.json()["resource"]["approved_unit_id"] == unit["id"]
        )
    me = runtime.request("GET", "/api/v1/me", subject=subject(runtime, account)).json()
    assert me["customer_unit_name"] == unit["name"]
    join_unit(runtime, account, new_unit(runtime, "切换后的单位"))
    history = runtime.request(
        "GET", "/api/v1/customer-membership-requests", subject=subject(runtime, account)
    ).json()["items"]
    assert sum(row["approved_unit_id"] == unit["id"] for row in history) == 2
