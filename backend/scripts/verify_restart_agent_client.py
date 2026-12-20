"""Official MCP client against an explicitly local synthetic restart test instance."""

import argparse
import asyncio
import base64
import hashlib
import json
import os
from importlib.metadata import version
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client


async def verify(base, subject, output):
    parsed = urlsplit(base)
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("Only an explicitly local synthetic test target is allowed.")
    headers = {"X-Dev-Subject": subject}
    token = os.environ.get("RESTART_AGENT_TEST_BEARER")
    if token:
        headers = {"Authorization": "Bearer " + token}
    data = "青松智能体测试原件，负责人林晓，登记编号 AGENT017。".encode()
    report = {"sdk": "mcp", "sdk_version": version("mcp"), "steps": []}
    async with (
        streamablehttp_client(base + "/api/v1/agent/mcp", headers=headers) as (
            read,
            write,
            _,
        ),
        ClientSession(read, write) as session,
    ):
        initialized = await session.initialize()
        report["protocol_version"] = initialized.protocolVersion
        tools = await session.list_tools()
        report["tools"] = [t.name for t in tools.tools]
        task = None

        async def call(name, args):
            response = await session.call_tool(name, {**args, "request_key": str(uuid4())})
            if response.isError:
                raise ValueError("A synthetic MCP tool failed: " + name)
            report["steps"].append(name)
            return response.structuredContent

        try:
            task = await call("start_task", {"web_enabled": True})
            begin = await call(
                "start_upload",
                {
                    "task_id": task["id"],
                    "upload": {
                        "title": "智能体合成原件",
                        "filename": "sdk-synthetic.txt",
                        "size": len(data),
                        "declared_format": "txt",
                        "initial_processing_policy": False,
                    },
                },
            )
            upload = begin["upload"]
            await call(
                "upload_part",
                {
                    "task_id": task["id"],
                    "upload_id": upload["id"],
                    "number": 1,
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "data_base64": base64.b64encode(data).decode(),
                },
            )
            await call(
                "complete_upload",
                {
                    "task_id": task["id"],
                    "upload_id": upload["id"],
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "candidate_revision": upload["candidate_revision"],
                },
            )
            async with httpx.AsyncClient(headers=headers, timeout=30, trust_env=False) as client:
                for _ in range(200):
                    response = await client.get(
                        base + f"/api/v1/candidates/{upload['candidate_id']}"
                    )
                    response.raise_for_status()
                    if response.json()["state"] == "activated":
                        break
                    if response.json()["safe_error"]:
                        raise ValueError("Synthetic native intake failed.")
                    await asyncio.sleep(0.1)
                else:
                    raise ValueError("Synthetic native intake did not become effective.")
                found = await call(
                    "search_documents", {"task_id": task["id"], "search": {"query": "AGENT017"}}
                )
                hit = found["items"][0]
                grant = await call(
                    "read_file",
                    {
                        "task_id": task["id"],
                        "document_id": hit["document_id"],
                        "version_id": hit["version_id"],
                    },
                )
                if not grant["content_url"].startswith("/api/v1/agent/files/"):
                    raise ValueError("Unexpected original-file origin.")
                original = await client.get(base + grant["content_url"])
                partial = await client.get(
                    base + grant["content_url"], headers={"Range": "bytes=0-5"}
                )
                assert original.status_code == 200 and original.content == data
                assert partial.status_code == 206 and partial.content == data[:6]
                report["original_sha256"] = hashlib.sha256(original.content).hexdigest()
                report["original_status"], report["range_status"] = (
                    original.status_code,
                    partial.status_code,
                )
                report["source_version"] = hit["version_id"]
                web = await call(
                    "web_search",
                    {
                        "task_id": task["id"],
                        "search": {
                            "question": "青松网络指引",
                            "keywords": ["员工主动关键词 WEB017"],
                        },
                    },
                )
                assert web["status"] == "completed" and web["results"]
                ended = await call("finish_task", {"task_id": task["id"]})
                assert ended["cleanup_complete"] and ended["status"] == "ended"
                denied = await client.get(base + grant["content_url"])
                assert denied.status_code == 409
                report["ended_download_status"] = denied.status_code
                report["cleanup_complete"] = ended["cleanup_complete"]
                task = None
        finally:
            if task:
                await call("finish_task", {"task_id": task["id"]})
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        json.dumps(
            {"passed": True, "sdk_version": report["sdk_version"], "steps": len(report["steps"])}
        )
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api-url", required=True)
    parser.add_argument("--subject", required=True)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    asyncio.run(verify(args.api_url.rstrip("/"), args.subject, args.report))


if __name__ == "__main__":
    main()
