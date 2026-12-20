import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { AuditWorkbench } from "./AuditWorkbench";
import { RestartClient } from "./api";
import type { DocumentInfo, Me } from "./api";

vi.mock("../api/auth", () => ({ authorizedFetch: vi.fn() }));
const me: Me = { user_id: "admin", username: "admin", display_name: "管理员", account_kind: "employee", status: "active", access_revision: 1, context_revision: 1, department_ids: [], role_assignments: [], capabilities: ["audit.operations", "security.retention.manage", "security.grants.manage"] };
const doc: DocumentInfo = { id: "doc-a", title: "资料", current_version_id: "v1", lifecycle: "available", revision: 1, authorization_revision: 1, source_governance_restore: false, allowed_actions: ["events"] };
const policy = { days: 30, revision: 1, updated_at: "2026-10-19T00:00:00Z", last_cleanup: null };
const page = (items: unknown[] = [], extra = {}) => Response.json({ items, total: items.length, has_more: false, next_cursor: null, ...extra });
const entry = { event_id: "event", occurred_at: "2026-10-19T00:00:00Z", action: "document.changed", result: "applied", summary_only: true, scopes: [], details: {}, version_id: "v1" };

it("does not present a queued cleanup receipt as completed", async () => {
  const fetcher = vi.fn(async (_path: RequestInfo, init?: RequestInit) => Response.json(init?.method
    ? { operation_id: "op", state: "applied", cleanup: { id: "queued", state: "queued", deleted_count: 0, attempt: 0 }, policy }
    : policy));
  const user = userEvent.setup(); render(<AuditWorkbench me={me} document={null} client={new RestartClient(fetcher)} />);
  await user.click(screen.getByRole("button", { name: "读取保留策略" }));
  await user.click(await screen.findByRole("button", { name: "执行当前到期清理" }));
  await screen.findByText("清理请求已受理，尚未核验完成，请刷新保留策略查看回执。");
  expect(screen.queryByText(/清理完成，共删除/)).not.toBeInTheDocument();
});

it("keeps retention management separate from security viewing", async () => {
  const fetcher = vi.fn(async () => Response.json(policy));
  const user = userEvent.setup();
  render(<AuditWorkbench me={me} document={null} client={new RestartClient(fetcher)} />);
  expect(screen.queryByRole("button", { name: "访客安全日志" })).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "读取保留策略" }));
  await screen.findByLabelText("保留天数");
  expect(fetcher).toHaveBeenCalledWith("/api/v1/admin/retention-policies/visitor-security", undefined);
});

it("queries the authorized document history and pages once per user action", async () => {
  const fetcher = vi.fn(async () => page([entry], { total: 2, has_more: true, next_cursor: "bound-cursor" }));
  const user = userEvent.setup();
  render(<AuditWorkbench me={{ ...me, capabilities: [] }} document={doc} client={new RestartClient(fetcher)} />);
  await user.click(screen.getByRole("button", { name: "查询日志" }));
  await screen.findByText(/跨范围摘要/);
  expect(fetcher).toHaveBeenCalledTimes(1);
  expect(fetcher).toHaveBeenNthCalledWith(1, "/api/v1/documents/doc-a/events?limit=20", undefined);
  await user.click(screen.getByRole("button", { name: "下一页日志" }));
  await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(2));
  expect(fetcher).toHaveBeenNthCalledWith(2, expect.stringContaining("cursor=bound-cursor"), undefined);
});

it("clears sensitive results when a query is denied", async () => {
  let reads = 0;
  const fetcher = vi.fn(async () => ++reads === 1 ? page([{ event_id: "ip-event", occurred_at: "2026-10-19T00:00:00Z", action: "http.get", result: "success", ip_address: "198.51.100.7", request_id: "request" }], { retention_days: 30, policy_revision: 1 }) : Response.json({ error: { code: "SECURITY_LOG_VIEW_REQUIRED" } }, { status: 403 }));
  const user = userEvent.setup(); const fail = vi.fn();
  render(<AuditWorkbench me={{ ...me, capabilities: ["security.events.read"] }} document={null} client={new RestartClient(fetcher)} permissionFailure={fail} />);
  await user.type(screen.getByLabelText("IP 地址"), "198.51.100.7");
  await user.click(screen.getByRole("button", { name: "查询日志" }));
  await screen.findByText(/198.51.100.7 · 请求/);
  await user.click(screen.getByRole("button", { name: "查询日志" }));
  await screen.findByText("尚未获得安全日志查看授权。");
  expect(screen.queryByText(/198.51.100.7 · 请求/)).not.toBeInTheDocument();
  expect(fail).toHaveBeenCalledOnce();
});

it("allows explicit self-grant using the read revision", async () => {
  const writes: RequestInit[] = [];
  const fetcher = vi.fn(async (_url: RequestInfo, init?: RequestInit) => {
    if (init?.method) { writes.push(init); return Response.json({ state: "applied", operation_id: "op", phase: "view_grant_committed", grant: { user_id: "admin", enabled: true, effective: true, revision: 1 } }); }
    return Response.json({ user_id: "admin", enabled: false, effective: false, revision: 0 });
  });
  const user = userEvent.setup();
  render(<AuditWorkbench me={me} document={null} client={new RestartClient(fetcher)} />);
  await user.click(screen.getByRole("button", { name: "读取查看授权" }));
  await user.click(await screen.findByRole("button", { name: "显式授予查看权" }));
  await screen.findByRole("button", { name: "撤销查看授权" });
  expect(writes[0].headers).toMatchObject({ "If-Match": '"v0"' });
  expect(JSON.parse(String(writes[0].body))).toEqual({ enabled: true });
});

it("retains the original uncertain policy command when document selection changes", async () => {
  const writes: RequestInit[] = [];
  const fetcher = vi.fn(async (_url: RequestInfo, init?: RequestInit) => {
    if (init?.method) { writes.push(init); if (writes.length === 1) throw new TypeError("network"); return Response.json({ state: "applied", operation_id: "op", policy: { ...policy, days: 7, revision: 2 }, cleanup: { id: "cleanup", state: "complete", deleted_count: 1 }, phase: "policy_committed" }); }
    return Response.json(policy);
  });
  const client = new RestartClient(fetcher); const user = userEvent.setup();
  const view = render(<AuditWorkbench me={me} document={doc} client={client} />);
  await user.click(screen.getByRole("button", { name: "读取保留策略" }));
  const input = await screen.findByLabelText("保留天数"); await user.clear(input); await user.type(input, "7");
  await user.click(screen.getByRole("button", { name: "保存并执行到期清理" }));
  await screen.findByRole("button", { name: "重试原请求" });
  view.rerender(<AuditWorkbench me={me} document={{ ...doc, id: "doc-b" }} client={client} />);
  expect(screen.getByRole("button", { name: "保存并执行到期清理" })).toBeDisabled();
  await user.click(screen.getByRole("button", { name: "重试原请求" }));
  await screen.findByText(/清理完成，共删除 1 条/);
  expect(writes[1]).toEqual(writes[0]);
});

it("shows failed cleanup and retries the same receipt without changing policy", async () => {
  const cleanup = { id: "cleanup-1", state: "retry", deleted_count: 0, attempt: 1, safe_error: "SECURITY_CLEANUP_FAILED" };
  const paths: string[] = [];
  const fetcher = vi.fn(async (url: RequestInfo, init?: RequestInit) => {
    paths.push(String(url)); return Response.json(init?.method ? { state: "applied", operation_id: "op", phase: "cleanup_requested", policy: { ...policy, last_cleanup: { ...cleanup, state: "complete" } }, cleanup: { ...cleanup, state: "complete" } } : { ...policy, last_cleanup: cleanup });
  });
  const user = userEvent.setup();
  render(<AuditWorkbench me={me} document={null} client={new RestartClient(fetcher)} />);
  await user.click(screen.getByRole("button", { name: "读取保留策略" }));
  await user.click(await screen.findByRole("button", { name: "重试清理回执" }));
  await screen.findByText(/清理完成/);
  expect(paths.at(-1)).toBe("/api/v1/admin/security-cleanups/cleanup-1/retry");
});

it("discards late results after account context changes", async () => {
  let resolve!: (value: Response) => void;
  const fetcher = vi.fn(() => new Promise<Response>(done => { resolve = done; }));
  const client = new RestartClient(fetcher); const user = userEvent.setup();
  const view = render(<AuditWorkbench me={me} document={doc} client={client} />);
  await user.click(screen.getByRole("button", { name: "查询日志" }));
  view.rerender(<AuditWorkbench me={{ ...me, user_id: "other", context_revision: 2, capabilities: [] }} document={null} client={client} />);
  resolve(page([entry]));
  await waitFor(() => expect(screen.queryByText(/document.changed/)).not.toBeInTheDocument());
  expect(screen.queryByRole("region", { name: "日志与安全管理" })).not.toBeInTheDocument();
});

it("keeps a server-recorded uncertain operation bound to its original command", async () => {
  const writes: RequestInit[] = [];
  const fetcher = vi.fn(async (_url: RequestInfo, init?: RequestInit) => {
    if (!init?.method) return Response.json(policy);
    writes.push(init);
    return writes.length === 1 ? Response.json({ error: { code: "DEPENDENCY_UNAVAILABLE", details: { operation_id: "recorded-operation" } } }, { status: 503 })
      : Response.json({ operation_id: "recorded-operation", state: "applied", phase: "cleanup_requested", policy, cleanup: { state: "complete", deleted_count: 0 } });
  });
  const user = userEvent.setup();
  render(<AuditWorkbench me={me} document={null} client={new RestartClient(fetcher)} />);
  await user.click(screen.getByRole("button", { name: "读取保留策略" }));
  await user.click(await screen.findByRole("button", { name: "执行当前到期清理" }));
  await screen.findByText(/recorded-operation.*请重试原请求/);
  await user.click(screen.getByRole("button", { name: "重试原请求" }));
  await screen.findByText(/清理完成，共删除 0 条/);
  expect(writes[1]).toEqual(writes[0]);
});
