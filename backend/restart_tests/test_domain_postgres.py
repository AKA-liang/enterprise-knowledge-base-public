import pytest
import test_customers_visitors as customer_cases
import test_document_permissions as document_cases
from domain_fixtures import subject
from sqlalchemy import select
from test_postgres import parallel

from app.restart.models import CustomerMembership, CustomerMembershipRequest


def creator(r):
    def create(username="employee", kind="employee", **contacts):
        response = r.request(
            "POST",
            "/api/v1/admin/accounts",
            {
                "username": username,
                "account_kind": kind,
                "temporary_password": "native-test-only",
                **contacts,
            },
        )
        assert response.status_code == 201, response.text
        return response.json()["resource"]

    return create


@pytest.mark.acceptance("AUTH05", "AUTH06", "INV01", "INV03", "WF11", "RD03")
@pytest.mark.parametrize(
    "scenario",
    [
        customer_cases.test_customer_pending_new_unit_approval_and_stale_requests,
        customer_cases.test_admin_membership_switch_keeps_history_not_old_grants,
        customer_cases.test_unit_status_and_account_status_independent,
        document_cases.test_customer_account_unit_union_uses_current_conditions,
        document_cases.test_candidate_title_isolated_and_maintainer_not_all_history,
        document_cases.test_effective_version_must_belong_to_document,
        document_cases.test_immutable_originals_and_shared_fact_guard,
        document_cases.test_maintenance_assignment_preserves_uploader_and_grants,
        document_cases.test_redacted_notice_only_effective_events_no_source_right,
    ],
)
def test_native_domain_scenarios(postgres_runtime, scenario):
    scenario(postgres_runtime, creator(postgres_runtime))


@pytest.mark.acceptance("AUTH06", "API01")
def test_native_competing_membership_decisions_have_one_current_unit(postgres_runtime):
    r = postgres_runtime
    customer = creator(r)(kind="customer")
    requests = []
    for name in ("第一客户单位", "第二客户单位"):
        result = r.request(
            "POST",
            "/api/v1/customer-membership-requests",
            {"proposed_unit_name": name},
            subject=subject(r, customer),
        )
        requests.append(result.json()["resource"])
    results = parallel(
        r,
        lambda index: r.request(
            "POST",
            f"/api/v1/admin/customer-membership-requests/{requests[index]['id']}/decisions",
            {"decision": "approve"},
            revision=1,
        ),
    )
    assert sorted(response.status_code for response in results) == [200, 409]
    with r.factory() as db:
        assert (
            len(
                list(
                    db.scalars(
                        select(CustomerMembership).where(CustomerMembership.valid_to.is_(None))
                    )
                )
            )
            == 1
        )
        assert {x.state for x in db.scalars(select(CustomerMembershipRequest))} == {
            "approved",
            "invalidated",
        }
