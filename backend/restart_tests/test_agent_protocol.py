import json
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from domain_fixtures import subject
from test_agents import aruntime as aruntime
from test_agents import invoke, result, start
from test_domain_postgres import creator

from app.restart.agent_schemas import AgentInvocation
from app.restart.models import User

pytestmark = pytest.mark.acceptance("EXT04", "API04", "AUTH01", "AUTH05", "OPS04")


def rpc(r, owner, method, params=None, **headers):
    return r.client.post(
        "/api/v1/agent/mcp",
        headers={
            "X-Dev-Subject": subject(r, owner),
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-11-25",
            **headers,
        },
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
    )


def test_mcp_handshake_tools_origin_protocol_notifications_and_metadata(aruntime):
    r = aruntime
    owner, customer = creator(r)(), creator(r)("customer", kind="customer")
    response = rpc(
        r,
        owner,
        "initialize",
        {
            "protocolVersion": "2025-11-25",
            "capabilities": {},
            "clientInfo": {"name": "synthetic-own-agent", "version": "1"},
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["result"]["protocolVersion"] == "2025-11-25"
    assert "Mcp-Session-Id" not in response.headers
    tools = rpc(r, owner, "tools/list").json()["result"]["tools"]
    assert {t["name"] for t in tools} >= {"start_task", "read_file", "start_upload", "web_search"}
    customer_tools = rpc(r, customer, "tools/list").json()["result"]["tools"]
    assert "start_upload" not in {t["name"] for t in customer_tools}
    assert "web_search" not in {t["name"] for t in customer_tools}
    assert rpc(r, owner, "ping").json()["result"] == {}
    assert rpc(r, owner, "unknown-method").json()["error"]["code"] == -32601
    assert rpc(r, owner, "tools/list", Origin="https://untrusted.example.org").status_code == 403
    assert rpc(r, owner, "tools/list", **{"MCP-Protocol-Version": "unknown"}).status_code == 400
    assert rpc(r, owner, "tools/list", Accept="application/json").status_code == 406
    accepted = r.client.post(
        "/api/v1/agent/mcp",
        headers={
            "X-Dev-Subject": subject(r, owner),
            "Accept": "application/json, text/event-stream",
        },
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    assert accepted.status_code == 202 and accepted.content == b""
    assert r.request("GET", "/api/v1/agent/mcp", subject=subject(r, owner)).status_code == 405
    assert (
        r.request("GET", "/api/v1/agent/connection", subject=subject(r, owner)).status_code == 200
    )
    metadata = r.client.get("/.well-known/oauth-protected-resource/api/v1/agent/mcp")
    assert metadata.status_code == 200 and metadata.json()["bearer_methods_supported"] == ["header"]
    assert (
        r.client.post(
            "/api/v1/agent/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}
        ).status_code
        == 401
    )
    denied = invoke(r, customer, "start_upload", {}, protocol="mcp").json()["result"]
    assert denied["isError"] and denied["structuredContent"]["error"]["code"] == "ACTION_FORBIDDEN"
    assert "data_base64" not in json.dumps(denied)
    for body in ("{", '{"jsonrpc":"2.0","id":null,"method":"ping"}'):
        malformed = r.client.post(
            "/api/v1/agent/mcp",
            headers={
                "X-Dev-Subject": subject(r, owner),
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
            content=body,
        )
        assert malformed.status_code == 400
        assert malformed.json()["jsonrpc"] == "2.0"
        assert malformed.json()["error"]["code"] in {-32700, -32600}


def test_agent_idempotency_limits_and_stale_task_keys(aruntime):
    r = aruntime
    owner = creator(r)()
    r.settings.agent_active_tasks = 1
    key = str(uuid4())
    first = result(invoke(r, owner, "start_task", key=key))
    replay = result(invoke(r, owner, "start_task", key=key))
    assert first == replay
    assert invoke(r, owner, "start_task").status_code == 429
    assert invoke(r, owner, "start_task", {"web_enabled": True}, key=key).status_code == 409
    task = r.request("GET", f"/api/v1/agent/tasks/{first['id']}", subject=subject(r, owner))
    assert task.status_code == 200
    result(invoke(r, owner, "finish_task", {"task_id": first["id"]}))
    assert (
        invoke(
            r, owner, "search_documents", {"task_id": first["id"], "search": {"query": "青松"}}
        ).status_code
        == 409
    )
    other = creator(r)("rate-owner")
    r.settings.agent_calls_per_minute = 1
    start(r, other)
    assert invoke(r, other, "start_task").status_code == 429
    # Typed public bodies reject caller identities rather than treating them as credentials.
    with pytest.raises(ValueError):
        AgentInvocation.model_validate(
            {"name": "start_task", "arguments": {}, "user_id": owner["id"]}
        )


def test_agent_signed_oidc_user_audience_and_registered_client(aruntime):
    r = aruntime
    owner = creator(r)()
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update({"kid": "synthetic-local-key", "use": "sig", "alg": "RS256"})

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            data = json.dumps({"keys": [jwk]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        r.settings.auth_mode = "oidc"
        r.settings.oidc_jwks_url = f"http://127.0.0.1:{server.server_port}/jwks"
        r.settings.oidc_issuer = f"http://127.0.0.1:{server.server_port}/realms/synthetic"
        with r.factory() as db:
            subject_id = db.get(User, owner["id"]).idp_subject
        current = datetime.now(UTC)
        claims = {
            "sub": subject_id,
            "iss": r.settings.oidc_issuer,
            "aud": r.settings.oidc_audience,
            "azp": "rag-restart-agent",
            "iat": current,
            "exp": current + timedelta(minutes=5),
        }

        def call(changes=None, signing_key=key):
            token = jwt.encode(
                {**claims, **(changes or {})},
                signing_key,
                algorithm="RS256",
                headers={"kid": jwk["kid"]},
            )
            return r.client.post(
                "/api/v1/agent/calls",
                headers={"Authorization": "Bearer " + token},
                json={"name": "start_task", "arguments": {}, "request_key": str(uuid4())},
            )

        response = call()
        assert response.status_code == 200, response.text
        assert response.json()["result"]["caller_ref"] == "rag-restart-agent:http"
        assert call({"azp": "unregistered-client"}).status_code == 403
        wrong = call({"aud": "some-other-resource"})
        assert (
            wrong.status_code == 401 and "resource_metadata=" in wrong.headers["WWW-Authenticate"]
        )
        assert call({"azp": "rag-restart-agent", "client_id": "forged"}).status_code == 403
        assert (
            call(
                signing_key=rsa.generate_private_key(public_exponent=65537, key_size=2048)
            ).status_code
            == 401
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
