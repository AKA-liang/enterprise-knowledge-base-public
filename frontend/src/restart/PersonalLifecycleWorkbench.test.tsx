import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { PersonalLifecycleWorkbench } from "./PersonalLifecycleWorkbench";
import { RestartClient } from "./api";
import type { DocumentInfo, Me, PurgeResult } from "./api";

vi.mock("../api/auth", () => ({ authorizedFetch: vi.fn() }));
const me: Me = { user_id: "owner", username: "owner", display_name: "本人", account_kind: "employee", status: "active", access_revision: 1, context_revision: 1, department_ids: [], role_assignments: [], capabilities: ["personal_purge.results"] };
const doc: DocumentInfo = { id: "doc-a", title: "个人资料", current_version_id: "v1", lifecycle: "available", revision: 7, authorization_revision: 2, source_governance_restore: false, allowed_actions: ["private_purge"] };
const receipt: PurgeResult = { id: "purge-1", document_id: "doc-a", trigger_kind: "owner_request", trigger_event_id: null, effective_at: "2026-10-19T00:00:00Z", backup_deadline_at: "2026-11-18T00:00:00Z", runtime_state: "complete", backup_state: "isolated_dirty", complete: false, overdue: false, retryable: true, revision: 2, attempt: 1, safe_error: null, completed_at: null, steps: [] };
const page = (items: unknown[]) => Response.json({ items, has_more: false, next_cursor: null });
const result = () => Response.json({ operation_id: "op", state: "pending", phase: "backup_cleanup", purge: receipt });

it("requires explicit irreversible confirmation and sends the selected revision", async () => {
  const fetcher = vi.fn(async () => result()); const changed = vi.fn(async () => {}); const user = userEvent.setup();
  render(<PersonalLifecycleWorkbench me={me} document={doc} client={new RestartClient(fetcher)} onChanged={changed} openDocument={vi.fn()} />);
  expect(screen.getByRole("button", { name: "确认个人特殊清除" })).toBeDisabled();
  await user.click(screen.getByRole("checkbox"));
  await user.click(screen.getByRole("button", { name: "确认个人特殊清除" }));
  await screen.findByText(/仍有未完成项/);
  expect(fetcher).toHaveBeenCalledWith("/api/v1/documents/doc-a/private-purge", expect.objectContaining({ method: "POST", body: '{"confirmed":true}', headers: expect.objectContaining({ "If-Match": '"v7"' }) }));
  expect(changed).toHaveBeenCalledOnce();
  expect(screen.queryByText("全部核验完成")).not.toBeInTheDocument();
});

it("keeps an uncertain command frozen across document changes", async () => {
  const writes: RequestInit[] = []; const user = userEvent.setup();
  const fetcher = vi.fn(async (_url: RequestInfo, init?: RequestInit) => { writes.push(init!); if (writes.length === 1) throw new TypeError("network"); return result(); });
  const client = new RestartClient(fetcher); const props = { me, client, onChanged: vi.fn(async () => {}), openDocument: vi.fn() };
  const view = render(<PersonalLifecycleWorkbench {...props} document={doc} />);
  await user.click(screen.getByRole("checkbox")); await user.click(screen.getByRole("button", { name: "确认个人特殊清除" }));
  await screen.findByRole("button", { name: "核对原清除请求" });
  view.rerender(<PersonalLifecycleWorkbench {...props} document={{ ...doc, id: "doc-b", revision: 9 }} />);
  expect(screen.getByRole("button", { name: "确认个人特殊清除" })).toBeDisabled();
  await user.click(screen.getByRole("button", { name: "核对原清除请求" }));
  await screen.findByText(/仍有未完成项/);
  expect(writes[1]).toEqual(writes[0]);
  expect(fetcher.mock.calls.map(call => call[0])).toEqual(["/api/v1/documents/doc-a/private-purge", "/api/v1/documents/doc-a/private-purge"]);
});

it("offers opaque operations to system admins without a private purge form", async () => {
  const fetcher = vi.fn(async () => page([receipt])); const user = userEvent.setup();
  render(<PersonalLifecycleWorkbench me={{ ...me, capabilities: ["personal_purge.operations", "recovery.operations"] }} document={{ ...doc, allowed_actions: [] }} client={new RestartClient(fetcher)} onChanged={vi.fn()} openDocument={vi.fn()} />);
  expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "本人的清除回执" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "当前范围接管队列" })).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "清除运维回执" })); await screen.findByText("资料标识 doc-a");
  expect(screen.queryByText("个人资料")).not.toBeInTheDocument();
});

it("uses the existing scoped maintenance assignment flow", async () => {
  const user = userEvent.setup(); const open = vi.fn(async () => {});
  const fetcher = vi.fn(async () => page([{ id: "handover", document_id: "shared", title: "共享资料", former_maintainer_id: "former", state: "pending", assigned_to: null, document_revision: 3 }]));
  render(<PersonalLifecycleWorkbench me={{ ...me, capabilities: ["maintenance.handovers"] }} document={null} client={new RestartClient(fetcher)} onChanged={vi.fn()} openDocument={open} />);
  await user.click(screen.getByRole("button", { name: "当前范围接管队列" }));
  await user.click(await screen.findByRole("button", { name: "查看并分配维护人" }));
  expect(open).toHaveBeenCalledWith("shared");
  expect(screen.queryByRole("button", { name: "清除运维回执" })).not.toBeInTheDocument();
});

it("shows overdue receipts and retries the same purge without resetting time", async () => {
  const user = userEvent.setup();
  const fetcher = vi.fn(async (_url: RequestInfo, init?: RequestInit) => init?.method ? result() : page([{ ...receipt, backup_state: "overdue", overdue: true }]));
  render(<PersonalLifecycleWorkbench me={me} document={null} client={new RestartClient(fetcher)} onChanged={vi.fn(async () => {})} openDocument={vi.fn()} />);
  await user.click(screen.getByRole("button", { name: "本人的清除回执" }));
  await screen.findByText(/备份清除已逾期/);
  await user.click(screen.getByRole("button", { name: "重试此清除回执" }));
  await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(2));
  expect(fetcher.mock.calls[1][0]).toBe("/api/v1/purge-operations/purge-1/retry");
  expect(screen.getByText(/2026-11-18/)).toBeInTheDocument();
});

it("removes stale results on recovery isolation and on a changed permission context", async () => {
  let reads = 0; const user = userEvent.setup(); const failed = vi.fn();
  const fetcher = vi.fn(async () => ++reads === 1 ? page([receipt]) : Response.json({ error: { code: "RESTORE_ISOLATED" } }, { status: 503 }));
  const props = { client: new RestartClient(fetcher), document: null, onChanged: vi.fn(), openDocument: vi.fn(), permissionFailure: failed };
  const view = render(<PersonalLifecycleWorkbench {...props} me={me} />);
  await user.click(screen.getByRole("button", { name: "本人的清除回执" })); await screen.findByText("资料标识 doc-a");
  view.rerender(<PersonalLifecycleWorkbench {...props} me={{ ...me, context_revision: 2 }} />);
  expect(screen.queryByText("资料标识 doc-a")).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "本人的清除回执" }));
  await screen.findByText(/恢复验证尚未完成/); expect(failed).toHaveBeenCalledOnce();
});

it("does not display administrative controls to customer accounts", () => {
  const fetcher = vi.fn();
  render(<PersonalLifecycleWorkbench me={{ ...me, account_kind: "customer", capabilities: [] }} document={null} client={new RestartClient(fetcher)} onChanged={vi.fn()} openDocument={vi.fn()} />);
  expect(screen.queryByRole("region", { name: "离职接管与个人清除" })).not.toBeInTheDocument();
  expect(fetcher).not.toHaveBeenCalled();
});
