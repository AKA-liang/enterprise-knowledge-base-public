"""Official MCP client smoke test for the explicitly local Docker deployment."""

import asyncio
import hashlib
import json
import sys
from importlib.metadata import version
from pathlib import Path
from uuid import uuid4

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

PRIVATE = Path(__file__).resolve().parents[1] / "data/restart-docker/local"
BASE = "http://127.0.0.1:18083"


async def verify(request):
    headers = {"Authorization": "Bearer " + request["token"]}
    report = {"sdk_version": version("mcp"), "steps": []}
    async with (
        streamablehttp_client(BASE + "/api/v1/agent/mcp", headers=headers) as (read, write, _),
        ClientSession(read, write) as session,
        httpx.AsyncClient(base_url=BASE, headers=headers, trust_env=False) as client,
    ):
        initialized = await session.initialize()
        report["protocol_version"] = initialized.protocolVersion
        report["tools"] = [t.name for t in (await session.list_tools()).tools]
        task = None

        async def call(name, args):
            response = await session.call_tool(name, {**args, "request_key": str(uuid4())})
            if response.isError:
                raise ValueError("Local MCP tool failed: " + name)
            report["steps"].append(name)
            return response.structuredContent

        try:
            task = await call("start_task", {"web_enabled": False})
            found = await call(
                "search_documents",
                {
                    "task_id": task["id"],
                    "search": {
                        "query": "7319",
                        "selection": {
                            "mode": "documents",
                            "document_ids": [request["document_id"]],
                        },
                    },
                },
            )
            assert found["items"]
            grant = await call(
                "read_file",
                {
                    "task_id": task["id"],
                    "document_id": request["document_id"],
                    "version_id": request["version_id"],
                },
            )
            assert grant["content_url"].startswith("/api/v1/agent/files/")
            original = await client.get(grant["content_url"])
            part = await client.get(grant["content_url"], headers={"Range": "bytes=0-15"})
            assert original.status_code == 200
            assert hashlib.sha256(original.content).hexdigest() == request["sha256"]
            assert part.status_code == 206 and part.content == original.content[:16]
            ended = await call("finish_task", {"task_id": task["id"]})
            assert ended["cleanup_complete"] and ended["status"] == "ended"
            assert (await client.get(grant["content_url"])).status_code == 409
            task = None
            report.update(original_and_range=True, ended_link_denied=True, cleanup_complete=True)
        finally:
            if task:
                await call("finish_task", {"task_id": task["id"]})
    report["passed"] = True
    (PRIVATE / "agent-integration.json").write_text(json.dumps(report, indent=2), encoding="utf-8")


if __name__ == "__main__":
    # Pass the short-lived token through stdin; never place it in process arguments or receipts.
    asyncio.run(verify(json.load(sys.stdin)))
