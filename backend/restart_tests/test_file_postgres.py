import pytest
import test_file_intake as cases
from domain_fixtures import seed_document, subject
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from test_domain_postgres import creator
from test_postgres import parallel

from app.restart.file_worker import claim
from app.restart.models import VersionCandidate

pytestmark = pytest.mark.acceptance(
    "WF02", "WF03", "INV01", "SC01", "SC02", "SC06", "FMT06", "API01"
)


@pytest.mark.parametrize(
    "scenario",
    [
        cases.test_unavailable_is_quarantined_retry_keeps_single_version,
        cases.test_infected_before_acceptance_clears_only_own_managed_copies,
        cases.test_withdraw_during_scan_discards_late_result_and_releases_candidate,
        cases.test_accepted_rescan_infection_retains_bytes_and_pass_does_not_clear_isolation,
        cases.test_policy_is_checked_before_outbound_and_again_after_result,
        cases.test_lease_reclaim_fences_old_attempt,
    ],
)
def test_native_file_flow(postgres_runtime, scenario):
    scenario(postgres_runtime, creator(postgres_runtime))


def test_native_start_competition_and_blocked_candidate_constraint(postgres_runtime):
    r = postgres_runtime
    owner = creator(r)()
    doc = seed_document(r, owner["id"])
    body = {
        "document_id": doc["id"],
        "filename": "next.txt",
        "title": "next",
        "size": 3,
        "declared_format": "txt",
    }
    responses = parallel(
        r,
        lambda _: r.request("POST", "/api/v1/uploads", body, revision=1, subject=subject(r, owner)),
    )
    assert sorted(p.status_code for p in responses) == [201, 409]
    conflict = next(p for p in responses if p.status_code == 409)
    assert conflict.json()["error"]["code"] == "CANDIDATE_IN_PROGRESS"
    with r.factory.begin() as db:
        c = db.scalar(select(VersionCandidate))
        c.state = "blocked"
    with r.factory() as db, pytest.raises(IntegrityError):
        db.add(
            VersionCandidate(
                document_id=doc["id"], origin="manual", state="uploading", submitted_by=owner["id"]
            )
        )
        db.commit()


def test_native_workers_claim_one_task(postgres_runtime):
    r = postgres_runtime
    owner = creator(r)()
    cases.send_parts(r, owner, cases.begin_upload(r, owner))
    results = parallel(r, lambda _: claim(r.factory, r.settings))
    assert sum(row is not None for row in results) == 1
