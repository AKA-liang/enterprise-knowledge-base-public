import base64
from datetime import timedelta
from uuid import uuid4

import pytest
from domain_fixtures import join_unit, new_unit, subject
from knowledge_fixtures import upload
from sqlalchemy import select
from test_domain_postgres import creator
from test_file_intake import ControlledScanner
from test_knowledge import share
from web_fixtures import configure_web, web_source

from app.core.errors import ApiError
from app.restart.agent_cache import AgentFileStore
from app.restart.agent_cache_worker import run_one as sweep
from app.restart.agent_models import AgentCache, AgentTask
from app.restart.file_store import checksum
from app.restart.file_worker import run_one as file_one
from app.restart.models import (
    AuditEvent,
    Document,
    DocumentGrant,
    Installation,
    ProcessingPolicy,
    now,
)

pytestmark = pytest.mark.acceptance("EXT04", "LIFE04", "API04", "AUTH05")


@pytest.fixture(params=["runtime", "postgres_runtime"])
def aruntime(request):
    return request.getfixturevalue(request.param)


def invoke(r, owner, name, arguments=None, *, protocol="http", key=None):
    key = key or str(uuid4())
    headers = {"X-Dev-Subject": subject(r, owner)}
    if protocol == "mcp":
        headers.update(
            {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-11-25"}
        )
        response = r.client.post(
            "/api/v1/agent/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": str(uuid4()),
                "method": "tools/call",
                "params": {"name": name, "arguments": {**(arguments or {}), "request_key": key}},
            },
        )
    else:
        response = r.client.post(
            "/api/v1/agent/calls",
            headers=headers,
            json={
                "name": name,
                "arguments": arguments or {},
                "request_key": key,
            },
        )
    return response


def result(response, protocol="http"):
    assert response.status_code == 200, response.text
    value = response.json()["result"]
    if protocol == "mcp":
        assert not value.get("isError"), value
        return value["structuredContent"]
    return value


def start(r, owner, *, protocol="http", **extra):
    return result(invoke(r, owner, "start_task", extra, protocol=protocol), protocol)


@pytest.mark.parametrize("protocol", ["http", "mcp"])
def test_agent_upload_search_original_range_finish_and_proxy_audit(aruntime, protocol):
    r = aruntime
    owner = creator(r)()
    task = start(r, owner, protocol=protocol)
    data = "青松智能体合成文件，负责人林晓，编号 AGENT017。".encode()
    begin = result(
        invoke(
            r,
            owner,
            "start_upload",
            {
                "task_id": task["id"],
                "upload": {
                    "title": "智能体原件",
                    "filename": "agent.txt",
                    "size": len(data),
                    "declared_format": "txt",
                    "initial_processing_policy": False,
                },
            },
            protocol=protocol,
        ),
        protocol,
    )
    row = begin["upload"]
    result(
        invoke(
            r,
            owner,
            "upload_part",
            {
                "task_id": task["id"],
                "upload_id": row["id"],
                "number": 1,
                "data_base64": base64.b64encode(data).decode(),
                "sha256": checksum(data),
            },
            protocol=protocol,
        ),
        protocol,
    )
    result(
        invoke(
            r,
            owner,
            "complete_upload",
            {
                "task_id": task["id"],
                "upload_id": row["id"],
                "sha256": checksum(data),
                "candidate_revision": row["candidate_revision"],
            },
            protocol=protocol,
        ),
        protocol,
    )
    assert file_one(r.factory, r.settings, scanner=ControlledScanner())
    assert file_one(r.factory, r.settings)
    found = result(
        invoke(
            r,
            owner,
            "search_documents",
            {
                "task_id": task["id"],
                "search": {"query": "AGENT017"},
            },
            protocol=protocol,
        ),
        protocol,
    )["items"][0]
    grant = result(
        invoke(
            r,
            owner,
            "read_file",
            {
                "task_id": task["id"],
                "document_id": found["document_id"],
                "version_id": found["version_id"],
            },
            protocol=protocol,
        ),
        protocol,
    )
    response = r.request("GET", grant["content_url"], subject=subject(r, owner))
    assert response.status_code == 200 and response.content == data, response.text
    partial = r.client.get(
        grant["content_url"],
        headers={
            "X-Dev-Subject": subject(r, owner),
            "Range": "bytes=0-5",
        },
    )
    assert partial.status_code == 206 and partial.content == data[:6]
    with r.factory() as db:
        cache = db.scalar(select(AgentCache).where(AgentCache.task_id == task["id"]))
        cache_ref = cache.storage_ref
        assert AgentFileStore(r.settings).read(cache_ref) == data
        doc = db.get(Document, found["document_id"])
        assert doc.personal_owner_id == owner["id"] and doc.original_uploader_id == owner["id"]
        rows = list(db.scalars(select(AuditEvent).where(AuditEvent.action == "file.upload")))
        assert rows and all(e.actor_user_id == owner["id"] for e in rows)
        assert all(e.caller_ref == f"rag-restart-agent:{protocol}" for e in rows)
    ended = result(
        invoke(r, owner, "finish_task", {"task_id": task["id"]}, protocol=protocol), protocol
    )
    assert ended["status"] == "ended" and ended["cleanup_complete"]
    assert ended["caches"][0]["status"] == "cleaned"
    assert not AgentFileStore(r.settings).path(cache_ref).exists()
    assert r.request("GET", grant["content_url"], subject=subject(r, owner)).status_code == 409
    with r.factory() as db:
        assert db.get(Document, found["document_id"]).current_version_id == found["version_id"]


def test_agent_current_account_isolation_customer_capabilities_and_spoofing(aruntime):
    r = aruntime
    owner, other = creator(r)("owner"), creator(r)("other")
    customer = creator(r)("customer", kind="customer")
    task = start(r, owner)
    foreign = invoke(
        r, other, "search_documents", {"task_id": task["id"], "search": {"query": "青松"}}
    )
    assert foreign.status_code == 404
    assert invoke(r, owner, "start_task", {"user_id": other["id"]}).status_code == 400
    assert invoke(r, owner, "start_task", {"caller_ref": "administrator"}).status_code == 400
    customer_task = start(r, customer)
    assert invoke(r, customer, "start_upload", {"task_id": customer_task["id"]}).status_code == 403
    assert invoke(r, customer, "web_search", {"task_id": customer_task["id"]}).status_code == 403
    assert invoke(r, customer, "start_task", {"web_enabled": True}).status_code == 403
    assert (
        r.client.post(
            "/api/v1/agent/calls", json={"name": "start_task", "arguments": {}}
        ).status_code
        == 401
    )
    rows = r.request("GET", "/api/v1/agent/tasks", subject=subject(r, other)).json()
    assert rows["items"] == []
    assert (
        r.request("GET", f"/api/v1/agent/tasks/{task['id']}", subject=subject(r, other)).status_code
        == 404
    )


def test_agent_revocation_keeps_valid_union_then_physically_cleans(aruntime):
    r = aruntime
    owner, customer = creator(r)("owner"), creator(r)("customer", kind="customer")
    unit = new_unit(r)
    join_unit(r, customer, unit)
    doc = upload(r, owner)
    share(r, doc["document_id"], "customer_account", customer["id"])
    with r.factory.begin() as db:
        db.add(
            DocumentGrant(
                document_id=doc["document_id"],
                target_kind="customer_unit",
                customer_unit_id=unit["id"],
                state="active",
                activation_request_id=str(uuid4()),
            )
        )
        db.get(Installation, 1).revision += 1
    task = start(r, customer)
    grant = result(
        invoke(
            r,
            customer,
            "read_file",
            {
                "task_id": task["id"],
                "document_id": doc["document_id"],
                "version_id": doc["version_id"],
            },
        )
    )
    disabled = r.request(
        "PATCH",
        f"/api/v1/admin/customer-units/{unit['id']}",
        {"status": "inactive"},
        revision=unit["revision"],
    )
    assert disabled.status_code == 200, disabled.text
    assert r.request("GET", grant["content_url"], subject=subject(r, customer)).status_code == 200
    with r.factory.begin() as db:
        cached = db.scalar(select(AgentCache).where(AgentCache.task_id == task["id"]))
        reference = cached.storage_ref
        assert cached.state == "active"
        for g in db.scalars(
            select(DocumentGrant).where(DocumentGrant.document_id == doc["document_id"])
        ):
            if g.target_kind == "customer_account":
                g.state = "revoked"
        db.get(Installation, 1).revision += 1
    assert not AgentFileStore(r.settings).path(reference).exists()
    assert r.request("GET", grant["content_url"], subject=subject(r, customer)).status_code == 404


def test_agent_cleanup_failure_retry_and_expiration_do_not_remove_original(aruntime, monkeypatch):
    r = aruntime
    owner = creator(r)()
    doc = upload(r, owner)
    task = start(r, owner)
    grant = result(
        invoke(
            r,
            owner,
            "read_file",
            {
                "task_id": task["id"],
                "document_id": doc["document_id"],
                "version_id": doc["version_id"],
            },
        )
    )
    original_remove = AgentFileStore.remove

    def unavailable(*_):
        raise ApiError(503, "STORAGE_UNAVAILABLE", "Controlled inaccessible cache.")

    monkeypatch.setattr(AgentFileStore, "remove", unavailable)
    ended = result(invoke(r, owner, "finish_task", {"task_id": task["id"]}))
    assert not ended["cleanup_complete"] and ended["caches"][0]["status"] == "cleanup_failed"
    assert r.request("GET", grant["content_url"], subject=subject(r, owner)).status_code == 409
    monkeypatch.setattr(AgentFileStore, "remove", original_remove)
    retried = r.request(
        "POST", f"/api/v1/agent/tasks/{task['id']}/end", {}, subject=subject(r, owner)
    )
    assert retried.status_code == 200 and retried.json()["cleanup_complete"], retried.text
    second = start(r, owner)
    result(
        invoke(
            r,
            owner,
            "read_file",
            {
                "task_id": second["id"],
                "document_id": doc["document_id"],
                "version_id": doc["version_id"],
            },
        )
    )
    with r.factory.begin() as db:
        db.get(AgentTask, second["id"]).expires_at = now() - timedelta(seconds=1)
    sweep(r.factory, r.settings)
    with r.factory() as db:
        assert db.get(AgentTask, second["id"]).state == "expired"
        assert db.get(Document, doc["document_id"]).current_version_id == doc["version_id"]


def test_agent_processing_policy_change_blocks_cache_search_and_late_use(aruntime):
    r = aruntime
    owner = creator(r)()
    doc = upload(r, owner)
    task = start(r, owner)
    grant = result(
        invoke(
            r,
            owner,
            "read_file",
            {
                "task_id": task["id"],
                "document_id": doc["document_id"],
                "version_id": doc["version_id"],
            },
        )
    )
    with r.factory.begin() as db:
        policy = db.get(ProcessingPolicy, doc["document_id"])
        policy.external_processing_forbidden, policy.revision = True, policy.revision + 1
        db.get(Installation, 1).revision += 1
    assert r.request("GET", grant["content_url"], subject=subject(r, owner)).status_code == 404
    assert (
        invoke(
            r, owner, "search_documents", {"task_id": task["id"], "search": {"query": "青松"}}
        ).status_code
        == 403
    )
    assert (
        invoke(
            r,
            owner,
            "read_file",
            {
                "task_id": task["id"],
                "document_id": doc["document_id"],
                "version_id": doc["version_id"],
            },
        ).status_code
        == 403
    )


def test_agent_web_requires_task_opt_in_and_only_forwards_user_query(aruntime):
    r = aruntime
    owner = creator(r)()
    with web_source() as source:
        configure_web(r, source)
        closed = start(r, owner)
        args = {"task_id": closed["id"], "search": {"question": "青松", "keywords": ["用户关键词"]}}
        assert invoke(r, owner, "web_search", args).status_code == 403
        assert source.requests == []
        enabled = start(r, owner, web_enabled=True)
        args["task_id"] = enabled["id"]
        value = result(invoke(r, owner, "web_search", args))
        assert value["results"][0]["source_kind"] == "web"
        assert source.requests[0]["body"]["query"] == "用户关键词"
