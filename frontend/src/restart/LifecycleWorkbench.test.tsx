import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { PublicationWorkbench } from "./PublicationWorkbench";
import { RestartClient } from "./api";
import type { Approval, DocumentInfo, Me, ScopeBatch } from "./api";

vi.mock("../api/auth", () => ({ authorizedFetch: vi.fn() }));
const a = "11111111-1111-4111-8111-111111111111";
const b = "22222222-2222-4222-8222-222222222222";
const me: Me = { user_id: "maintainer", username: "maintainer", display_name: "维护人", account_kind: "employee", status: "active", access_revision: 1, context_revision: 1, department_ids: [], role_assignments: [], capabilities: ["approvals.read"] };
const doc: DocumentInfo = { id: "doc", title: "已有资料", current_version_id: "v1", lifecycle: "available", revision: 8, authorization_revision: 3, source_governance_restore: false, first_shared_at: "2026-10-19T00:00:00Z", allowed_actions: ["unlist", "revoke_scope"], scope_states: [{ kind: "department", id: a, state: "active", target_active: true }] };
const request: Approval = { id: "review", document_id: "doc", version_id: "v1", title: "已有资料", action: "unlist", submitted_by: "maintainer", state: "pending", revision: 2, basis_revision: 8, ready: true, content_available: true, allowed_actions: ["withdraw"], created_at: "2026-10-19T00:00:00Z", targets: [{ id: "item-a", target: { kind: "document", id: "doc" }, review_route: "company", state: "pending", revision: 1, decision: null, allowed_actions: ["approve", "reject"] }] };
const page = (items: unknown[] = []) => Response.json({ items, next_cursor: null, has_more: false });
const result = (resource: Approval | ScopeBatch | null) => Response.json({ state: "applied", resource });
const props = (document: DocumentInfo = doc) => ({ me, document, documents: [document], onChanged: vi.fn(async () => undefined), permissionFailure: vi.fn() });

it("binds whole unlisting to the current version and continues the original uncertain command", async () => {
  const commands: RequestInit[] = [];
  const fetcher = vi.fn(async (_path: RequestInfo, init?: RequestInit) => {
    if (init?.method) { commands.push(init); if (commands.length === 1) throw new TypeError("network"); return result(request); }
    return page();
  });
  const user = userEvent.setup();
  render(<PublicationWorkbench {...props()} client={new RestartClient(fetcher)} />);
  await user.click(screen.getByRole("button", { name: "提交整份下架申请" }));
  await screen.findByRole("button", { name: "继续原审核请求" });
  expect(screen.getByRole("button", { name: "提交整份下架申请" })).toBeDisabled();
  expect(JSON.parse(String(commands[0].body))).toEqual({ action: "unlist", version_id: "v1" });
  expect(commands[0].headers).toMatchObject({ "If-Match": '"v8"' });
  await user.click(screen.getByRole("button", { name: "继续原审核请求" }));
  await screen.findByLabelText("整份资料（公司审核） · 待审核");
  expect(commands[1].body).toBe(commands[0].body);
  expect(commands[1].headers).toEqual(commands[0].headers);
});

it("submits only selected retained scopes for revocation", async () => {
  const commands: RequestInit[] = [];
  const fetcher = vi.fn(async (_path: RequestInfo, init?: RequestInit) => { if (init?.method) { commands.push(init); return result({ ...request, action: "revoke_scope" }); } return page(); });
  const user = userEvent.setup();
  render(<PublicationWorkbench {...props()} client={new RestartClient(fetcher)} />);
  await user.selectOptions(screen.getByLabelText("待撤回范围"), `department:${a}`);
  await user.click(screen.getByRole("button", { name: "提交范围撤回申请" }));
  await waitFor(() => expect(commands).toHaveLength(1));
  expect(JSON.parse(String(commands[0].body))).toEqual({ action: "revoke_scope", version_id: "v1", targets: [{ kind: "department", id: a }] });
});

it("restores explicit paused active targets and excludes revoked and invalid scopes", async () => {
  const closed: DocumentInfo = { ...doc, lifecycle: "unlisted", allowed_actions: ["restore"], scope_states: [{ kind: "department", id: a, state: "suspended_unlisted", target_active: true }, { kind: "department", id: b, state: "suspended_unlisted", target_active: false }, { kind: "company", state: "revoked", target_active: true }, { kind: "public", state: "suspended_unlisted", target_active: true }] };
  const commands: RequestInit[] = [];
  const fetcher = vi.fn(async (_path: RequestInfo, init?: RequestInit) => { if (init?.method) { commands.push(init); return result({ ...request, action: "restore" }); } return page(); });
  const user = userEvent.setup();
  render(<PublicationWorkbench {...props(closed)} client={new RestartClient(fetcher)} />);
  const choices = screen.getByLabelText("待恢复开放范围");
  expect(within(choices).getAllByRole("option")).toHaveLength(2);
  await user.selectOptions(choices, [`department:${a}`, "public:"]);
  await user.click(screen.getByRole("button", { name: "提交范围恢复申请" }));
  await waitFor(() => expect(commands).toHaveLength(1));
  expect(JSON.parse(String(commands[0].body))).toEqual({ action: "restore", version_id: "v1", targets: [{ kind: "department", id: a }, { kind: "public", id: null }] });
  expect(screen.queryByRole("button", { name: "提交整份下架申请" })).not.toBeInTheDocument();
  expect(screen.getByText(/原跨范围恢复仍由公司审核/)).toBeInTheDocument();
});

it("allows a remaining company-reviewed recovery target after partial application", async () => {
  const partial: Approval = { ...request, action: "restore", state: "partial", targets: [{ ...request.targets[0], target: { kind: "department", id: a }, state: "applied", allowed_actions: [] }, { ...request.targets[0], id: "item-b", target: { kind: "department", id: b } }] };
  const commands: RequestInit[] = [];
  const fetcher = vi.fn(async (path: RequestInfo, init?: RequestInit) => { if (init?.method) { commands.push(init); return result(null); } return String(path).includes("mode=") ? page(String(path).includes("actionable") ? [partial] : []) : Response.json(partial); });
  const user = userEvent.setup();
  render(<PublicationWorkbench {...props()} client={new RestartClient(fetcher)} />);
  await user.click(await screen.findByRole("button", { name: "恢复开放范围 · 已有资料 · 部分完成" }));
  const panel = await screen.findByRole("article", { name: "申请详情" });
  expect(within(panel).getByLabelText(`部门 ${a} · 已生效`)).toBeDisabled();
  expect(within(panel).getAllByText("恢复审核责任：公司知识管理员")).toHaveLength(2);
  await user.click(within(panel).getByLabelText(`部门 ${b} · 待审核`));
  await user.click(within(panel).getByRole("button", { name: "提交所选目标决定" }));
  await waitFor(() => expect(commands).toHaveLength(1));
  expect(JSON.parse(String(commands[0].body))).toMatchObject({ target_item_ids: ["item-b"], decision: "approve" });
  expect(commands[0].headers).toMatchObject({ "If-Match": '"v2"' });
});

it("separates restrictive review readiness from access to an isolated original", async () => {
  const isolated = { ...request, content_available: false };
  const fetcher = vi.fn(async (path: RequestInfo) => String(path).includes("mode=") ? page(String(path).includes("actionable") ? [isolated] : []) : Response.json(isolated));
  const user = userEvent.setup();
  render(<PublicationWorkbench {...props()} client={new RestartClient(fetcher)} />);
  await user.click(await screen.findByRole("button", { name: "整份下架 · 已有资料 · 待审核" }));
  expect(await screen.findByLabelText("整份资料（公司审核） · 待审核")).toBeEnabled();
  expect(screen.queryByRole("button", { name: "读取审核原件" })).not.toBeInTheDocument();
});

it("keeps the selected scope action in each batch item", async () => {
  const commands: RequestInit[] = [];
  const fetcher = vi.fn(async (_path: RequestInfo, init?: RequestInit) => { if (init?.method) { commands.push(init); return result(null); } return page(); });
  const user = userEvent.setup();
  render(<PublicationWorkbench {...props()} client={new RestartClient(fetcher)} />);
  await user.selectOptions(screen.getByLabelText("批次范围动作"), "revoke_scope");
  await user.click(screen.getByLabelText("批量资料：已有资料"));
  await user.type(screen.getByLabelText("批次撤回目标"), `department:${a}`);
  await user.click(screen.getByRole("button", { name: "提交撤回批次" }));
  await waitFor(() => expect(commands).toHaveLength(1));
  expect(JSON.parse(String(commands[0].body))).toEqual({ items: [{ document_id: "doc", action: "revoke_scope", target: { kind: "department", id: a }, version_id: "v1", expected_revision: 8 }] });
});
