import pytest
from domain_fixtures import subject
from run_main_demo import demo_database_url, demo_directory, seed

pytestmark = pytest.mark.acceptance("BOOT01", "SRC01", "AUTH05", "EXT04")


@pytest.mark.parametrize(
    "value",
    [
        "postgresql+psycopg://test@127.0.0.1/rag_restart",
        "postgresql+psycopg://test@external.example/rag_restart_test",
        "postgresql+psycopg://test@localhost/rag_restart_test",
        "postgresql+psycopg://test@127.0.0.1/rag_restart_test?options=-csearch_path=public",
        "sqlite+pysqlite:///test.db",
    ],
)
def test_demo_refuses_main_remote_and_custom_search_path(value):
    with pytest.raises(ValueError):
        demo_database_url(value)


def test_demo_accepts_only_explicit_loopback_test_database():
    assert (
        demo_database_url("postgresql+psycopg://test@127.0.0.1/rag_restart_test").host
        == "127.0.0.1"
    )


def test_demo_refuses_existing_or_outside_directory(tmp_path):
    with pytest.raises(ValueError):
        demo_directory(tmp_path)


@pytest.fixture(params=["runtime", "postgres_runtime"])
def kruntime(request):
    # Keep the runtime visible to the shared HTTP/database evidence collector.
    return request.getfixturevalue(request.param)


def test_seed_goes_through_current_intake_approval_and_customer_field_rules(kruntime):
    r = kruntime
    samples = seed(r)
    employee = r.request(
        "POST", "/api/v1/business/record-queries", {}, subject=samples["subjects"]["employee"]
    )
    assert (
        employee.status_code == 200
        and employee.json()["items"][0]["allowed_fields"]["progress"] == 42
    )
    customer = r.request(
        "POST", "/api/v1/business/record-queries", {}, subject=samples["subjects"]["customer"]
    )
    assert customer.status_code == 200
    assert "private_note" not in customer.json()["items"][0]["allowed_fields"]
    public = r.client.post("/api/v1/public/sessions")
    assert public.status_code == 201
    doc = r.client.get(f"/api/v1/public/documents/{samples['document_id']}")
    assert doc.status_code == 200 and doc.json()["current_version_id"] == samples["version_id"]
    connection = r.request(
        "GET", "/api/v1/agent/connection", subject=samples["subjects"]["customer"]
    )
    assert connection.status_code == 200
    assert "start_upload" not in {tool["name"] for tool in connection.json()["tools"]}
    assert samples["subjects"]["admin"] == subject(r, {"id": r.admin_id})
