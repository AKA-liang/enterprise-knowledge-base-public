import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { RestartClient } from "./api";
import { AgentWorkbench } from "./AgentWorkbench";

const task = { id: "task-a", caller_ref: "own-agent:mcp", status: "active", web_enabled: false, created_at: "2026-10-20T10:00:00Z", expires_at: "2026-10-20T10:30:00Z", ended_at: null, cleanup_complete: false,
  caches: [{ id: "cache", status: "active", cleanup_reason: null, safe_error: null, cleanup_attempts: 0, cleaned_at: null }] };
const connection = { protocol_version: "2025-11-25", http_endpoint: "/api/v1/agent/calls", mcp_endpoint: "/api/v1/agent/mcp", authentication: "oidc", task_ttl_seconds: 1800, download_ttl_seconds: 300, calls_per_minute: 60, active_tasks: 3, tools: [{ name: "search_documents" }] };

it("shows current connection limits and distinguishes failed cleanup from completed cleanup", async () => {
  let ends = 0;
  const fetcher = vi.fn(async (path: RequestInfo) => {
    if (String(path).endsWith("connection")) return Response.json(connection);
    if (String(path).includes("/end")) { ends++; return Response.json({ ...task, status: "ended", cleanup_complete: ends > 1, caches: [{ ...task.caches[0], status: ends > 1 ? "cleaned" : "cleanup_failed", safe_error: ends > 1 ? null : "AGENT_CACHE_CLEANUP_FAILED" }] }); }
    return Response.json({ items: [task], has_more: false, next_cursor: null });
  });
  render(<AgentWorkbench client={new RestartClient(fetcher)} />);
  const user = userEvent.setup(); await user.click(screen.getByRole("button", { name: "读取接入信息与本人任务" }));
  await screen.findByText(/任务最长 30 分钟/);
  await user.click(screen.getByRole("button", { name: "结束任务并清理" }));
  await screen.findByText(/副本清理尚未完成/);
  await user.click(screen.getByRole("button", { name: "重试副本清理" }));
  await screen.findByText("任务已结束，受管任务副本已核验清理。");
});

it("preserves the original request key after an uncertain task ending", async () => {
  const calls: RequestInit[] = [];
  const fetcher = vi.fn(async (path: RequestInfo, init?: RequestInit) => {
    if (String(path).endsWith("connection")) return Response.json(connection);
    if (String(path).includes("/end")) { calls.push(init!); if (calls.length === 1) throw new TypeError("lost response"); return Response.json({ ...task, status: "ended", cleanup_complete: true, caches: [] }); }
    return Response.json({ items: [task], has_more: false, next_cursor: null });
  });
  render(<AgentWorkbench client={new RestartClient(fetcher)} />);
  const user = userEvent.setup(); await user.click(screen.getByRole("button", { name: "读取接入信息与本人任务" }));
  await user.click(await screen.findByRole("button", { name: "结束任务并清理" }));
  await user.click(await screen.findByRole("button", { name: "重试原结束请求" }));
  await screen.findByText("任务已结束，受管任务副本已核验清理。");
  expect(calls[0].body).toBe(calls[1].body);
  expect(new Headers(calls[0].headers).get("Idempotency-Key")).toBe(new Headers(calls[1].headers).get("Idempotency-Key"));
});
