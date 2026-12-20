import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { PublicationWorkbench } from "./PublicationWorkbench";
import { RestartClient } from "./api";
import type { Approval, DocumentInfo, Me, ScopeBatch } from "./api";

vi.mock("../api/auth", () => ({ authorizedFetch: vi.fn() }));
const a = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", b = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
const me: Me = { user_id: "reviewer", username: "reviewer", display_name: "审核人", account_kind: "employee", status: "active", access_revision: 1, context_revision: 1, department_ids: [], role_assignments: [], capabilities: ["approvals.read"] };
const doc: DocumentInfo = { id: "doc", title: "本次有效资料", current_version_id: "v1", lifecycle: "available", revision: 3, authorization_revision: 1, source_governance_restore: false, allowed_actions: ["open_scope"] };
const approval: Approval = { id: "request", document_id: "doc", version_id: "v1", title: "审核私有资料", action: "open_scope", submitted_by: "owner", state: "pending", revision: 2, basis_revision: 3, ready: true, content_available: true, allowed_actions: [], created_at: "2026-10-19T00:00:00Z", targets: [{ id: "ta", target: { kind: "department", id: a }, state: "pending", review_route: "department", revision: 1, allowed_actions: ["approve", "reject"], decision: null }, { id: "tb", target: { kind: "department", id: b }, state: "pending", review_route: "department", revision: 1, allowed_actions: [], decision: null }] };
const page = (items: unknown[] = []) => Response.json({ items, next_cursor: null, has_more: false });
const result = (resource: Approval | ScopeBatch) => Response.json({ operation_id: "op", state: "applied", phase: "committed", safe_error: null, revision: 1, retryable: false, status_url: "/api/v1/operations/op", result_ref: null, resource });
const base = () => ({ me, documents: [doc], document: doc, permissionFailure: vi.fn(), onChanged: vi.fn(async () => undefined) });

it("submits source recovery without grants only when the current company governance action is offered", async () => {
  const commands: RequestInit[] = [];
  const source: DocumentInfo = { ...doc, lifecycle: "unlisted", origin_kind: "project", scope_states: [], allowed_actions: ["restore"], source_restoration_version_id: "v2", source_governance_restore: true };
  const fetcher = vi.fn(async (_path: RequestInfo, init?: RequestInit) => { if (init?.method) { commands.push(init); return result({ ...approval, action: "restore" }); } return page(); });
  render(<PublicationWorkbench {...base()} document={source} client={new RestartClient(fetcher)} />);
  expect(screen.queryByLabelText("待恢复开放范围")).not.toBeInTheDocument();
  await userEvent.setup().click(screen.getByRole("button", { name: "提交仅管理员查阅恢复审核" }));
  await waitFor(() => expect(commands).toHaveLength(1));
  expect(JSON.parse(String(commands[0].body))).toEqual({ action: "restore", version_id: "v2", targets: [] });
  expect(commands[0].headers).toMatchObject({ "If-Match": '"v3"' });
});

it("reads the current terminal decision after a competing review rejects the old revision", async () => {
  let decided = false; const commands: RequestInit[] = [];
  const latest: Approval = { ...approval, revision: 3, state: "rejected", targets: approval.targets.map(target => ({ ...target, state: "rejected", allowed_actions: [], decision: { decision: "reject", actor_id: "other-reviewer", reason: "其他审核人已驳回", public_content_checked: false, decided_at: "2026-10-19T01:00:00Z" } })) };
  const fetcher = vi.fn(async (path: RequestInfo, init?: RequestInit) => {
    if (init?.method) { commands.push(init); decided = true; return Response.json({ error: { code: "REQUEST_NOT_PENDING" } }, { status: 409 }); }
    if (String(path).includes("mode=")) return page(decided ? [] : [approval]);
    return Response.json(decided ? latest : approval);
  });
  const user = userEvent.setup(); render(<PublicationWorkbench {...base()} client={new RestartClient(fetcher)} />);
  await user.click((await screen.findAllByRole("button", { name: "审核私有资料 · 待审核" }))[0]);
  const detail = await screen.findByRole("article", { name: "申请详情" });
  await user.click(within(detail).getByLabelText(`部门 ${a} · 待审核`));
  await user.click(within(detail).getByRole("button", { name: "提交所选目标决定" }));
  await screen.findByText("目标已处理或已取消，请刷新。");
  await waitFor(() => expect(within(screen.getByRole("article", { name: "申请详情" })).getAllByText(/其他审核人已驳回/)).toHaveLength(2));
  expect(commands).toHaveLength(1);
  expect(screen.queryByRole("button", { name: "继续原审核请求" })).not.toBeInTheDocument();
});

it("submits known target IDs and the current version/revision without reading a directory", async () => {
  const calls: { path: string; init?: RequestInit }[] = [];
  const fetcher = vi.fn(async (path: RequestInfo, init?: RequestInit) => { calls.push({ path: String(path), init }); return init?.method ? result(approval) : page(); });
  const user = userEvent.setup();
  render(<PublicationWorkbench {...base()} client={new RestartClient(fetcher)} />);
  await user.type(screen.getByLabelText("本次开放目标"), `department:${a}\ndepartment:${b}`);
  await user.click(screen.getByRole("button", { name: "提交开放申请" }));
  await screen.findByRole("article", { name: "申请详情" });
  const command = calls.find(c => c.init?.method === "POST")!;
  expect(command.path).toBe("/api/v1/documents/doc/approval-requests");
  expect(JSON.parse(String(command.init?.body))).toEqual({ action: "open_scope", version_id: "v1", targets: [{ kind: "department", id: a }, { kind: "department", id: b }] });
  expect(command.init?.headers).toMatchObject({ "If-Match": '"v3"' });
  expect(calls.every(c => !/admin|directory/.test(c.path))).toBe(true);
});

it("selects only permitted targets and requires a rejection reason", async () => {
  const commands: RequestInit[] = [];
  const fetcher = vi.fn(async (path: RequestInfo, init?: RequestInit) => {
    if (init?.method) { commands.push(init); return result({ ...approval, targets: [{ ...approval.targets[0], state: "rejected", allowed_actions: [] }, approval.targets[1]] }); }
    return String(path).includes("mode=") ? page(String(path).includes("actionable") ? [approval] : []) : Response.json(approval);
  });
  const user = userEvent.setup();
  render(<PublicationWorkbench {...base()} client={new RestartClient(fetcher)} />);
  await user.click(await screen.findByRole("button", { name: "审核私有资料 · 待审核" }));
  const panel = await screen.findByRole("article", { name: "申请详情" });
  expect(within(panel).getByLabelText(`部门 ${b} · 待审核`)).toBeDisabled();
  await user.click(within(panel).getByLabelText(`部门 ${a} · 待审核`));
  await user.selectOptions(within(panel).getByLabelText("审核决定"), "reject");
  await user.click(within(panel).getByRole("button", { name: "提交所选目标决定" }));
  expect(await screen.findByText("驳回理由不能为空。")).toBeInTheDocument();
  expect(commands).toHaveLength(0);
  await user.type(within(panel).getByLabelText("审核理由"), "不适合本范围");
  await user.click(within(panel).getByRole("button", { name: "提交所选目标决定" }));
  await waitFor(() => expect(commands).toHaveLength(1));
  expect(JSON.parse(String(commands[0].body))).toMatchObject({ target_item_ids: ["ta"], decision: "reject", reason: "不适合本范围" });
});

it("keeps the original command and frozen inputs after an unknown write result", async () => {
  const commands: RequestInit[] = [];
  const fetcher = vi.fn(async (_path: RequestInfo, init?: RequestInit) => { if (init?.method) { commands.push(init); if (commands.length === 1) throw new TypeError("network"); return result(approval); } return page(); });
  const user = userEvent.setup();
  render(<PublicationWorkbench {...base()} client={new RestartClient(fetcher)} />);
  await user.type(screen.getByLabelText("本次开放目标"), `department:${a}`);
  await user.click(screen.getByRole("button", { name: "提交开放申请" }));
  const retry = await screen.findByRole("button", { name: "继续原审核请求" });
  expect(screen.getByLabelText("本次开放目标")).toBeDisabled();
  await user.click(retry);
  await screen.findByRole("article", { name: "申请详情" });
  expect(commands[1].body).toBe(commands[0].body);
  expect(commands[1].headers).toEqual(commands[0].headers);
});

it("ignores a late private detail after the current permission context changes", async () => {
  let finish: (response: Response) => void = () => undefined;
  let changed = false;
  const fetcher = vi.fn(async (path: RequestInfo) => String(path).includes("mode=") ? page(changed ? [] : [approval]) : new Promise<Response>(resolve => { finish = resolve; }));
  const user = userEvent.setup(); const props = base(); const client = new RestartClient(fetcher);
  const view = render(<PublicationWorkbench {...props} client={client} />);
  await user.click((await screen.findAllByRole("button", { name: /审核私有资料|申请 request/ }))[0]);
  changed = true;
  view.rerender(<PublicationWorkbench {...props} me={{ ...me, access_revision: 2 }} client={client} />);
  await act(async () => { finish(Response.json(approval)); });
  expect(screen.queryByRole("article", { name: "申请详情" })).not.toBeInTheDocument();
  expect(screen.queryByText("审核私有资料")).not.toBeInTheDocument();
});

it("clears cached request content on current permission denial", async () => {
  let denied = false;
  const fetcher = vi.fn(async (path: RequestInfo) => denied ? Response.json({ error: { code: "ACTION_FORBIDDEN" } }, { status: 403 }) : String(path).includes("mode=") ? page([approval]) : Response.json(approval));
  const user = userEvent.setup(); const props = base();
  render(<PublicationWorkbench {...props} client={new RestartClient(fetcher)} />);
  await user.click((await screen.findAllByRole("button", { name: /审核私有资料|申请 request/ }))[0]);
  await screen.findByRole("article", { name: "申请详情" });
  denied = true; await user.click(screen.getByRole("button", { name: "刷新审核队列" }));
  await waitFor(() => expect(props.permissionFailure).toHaveBeenCalled());
  expect(screen.queryByText("审核私有资料")).not.toBeInTheDocument();
});

it("shows batch partial failures and submits the selected item's own revision", async () => {
  const batch: ScopeBatch = { id: "batch", state: "partial", revision: 1, counts: { pending: 1, failed: 1 }, item_results: {}, items: [{ id: "one", document_id: "doc", version_id: "v1", action: "open_scope", target: { kind: "department", id: a }, state: "pending", safe_error: null, approval_request_id: "request", approval_target_id: "ta", expected_revision: 7, allowed_actions: ["approve", "reject"] }, { id: "two", document_id: "missing", version_id: "v1", action: "open_scope", target: { kind: "department", id: a }, state: "failed", safe_error: "RESOURCE_NOT_FOUND", approval_request_id: null, approval_target_id: null, expected_revision: null, allowed_actions: [] }] };
  const commands: { path: string; body: unknown }[] = [];
  const fetcher = vi.fn(async (path: RequestInfo, init?: RequestInit) => {
    if (init?.method) { commands.push({ path: String(path), body: JSON.parse(String(init.body)) }); return result(commands.length === 1 ? batch : { ...batch, counts: { applied: 1, failed: 1 }, items: [{ ...batch.items[0], state: "applied", allowed_actions: [] }, batch.items[1]], item_results: { one: "applied" } }); }
    return page();
  });
  const user = userEvent.setup();
  render(<PublicationWorkbench {...base()} client={new RestartClient(fetcher)} />);
  await user.click(screen.getByLabelText("批量资料：本次有效资料"));
  await user.type(screen.getByLabelText("批次开放目标"), `department:${a}`);
  await user.click(screen.getByRole("button", { name: "提交开放批次" }));
  const panel = await screen.findByRole("article", { name: "批次反馈" });
  expect(within(panel).getByText("待审核 1 · 失败 1")).toBeInTheDocument();
  expect(within(panel).getByLabelText(`资料 missing → 部门 ${a} · 失败`)).toBeDisabled();
  await user.click(within(panel).getByLabelText(`资料 doc → 部门 ${a} · 待审核`));
  await user.click(within(panel).getByRole("button", { name: "提交批次所选决定" }));
  await within(panel).findByText("已生效 1 · 失败 1");
  expect(commands[1]).toMatchObject({ path: "/api/v1/scope-change-batches/batch/decisions", body: { items: [{ item_id: "one", expected_revision: 7 }], decision: "approve" } });
});

it("reads only the request-bound version through a controlled original grant", async () => {
  const commands: unknown[] = []; const originalPaths: string[] = [];
  const fetcher = vi.fn(async (path: RequestInfo, init?: RequestInit) => {
    if (init?.method) { commands.push(JSON.parse(String(init.body))); return Response.json({ content_url: "/api/v1/document-content-grants/grant/content" }); }
    if (String(path).includes("/grant/content")) { originalPaths.push(String(path)); return new Response("controlled bytes", { headers: { "Content-Disposition": "attachment; filename*=UTF-8''%E5%AE%A1%E6%A0%B8.txt" } }); }
    return String(path).includes("mode=") ? page([approval]) : Response.json(approval);
  });
  vi.stubGlobal("URL", Object.assign(URL, { createObjectURL: vi.fn(() => "blob:controlled"), revokeObjectURL: vi.fn() }));
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => undefined);
  const user = userEvent.setup();
  render(<PublicationWorkbench {...base()} document={{ ...doc, current_version_id: "another" }} client={new RestartClient(fetcher)} />);
  await user.click((await screen.findAllByRole("button", { name: /审核私有资料|申请 request/ }))[0]);
  await user.click(await screen.findByRole("button", { name: "读取审核原件" }));
  await screen.findByText("已按当前审核资格读取指定版本原件。");
  expect(commands[0]).toEqual({ document_id: "doc", version_id: "v1", purpose: "download" });
  expect(originalPaths).toEqual(["/api/v1/document-content-grants/grant/content"]);
  click.mockRestore(); vi.unstubAllGlobals();
});

it("clears the private detail when deciding removes temporary reviewer access", async () => {
  let decided = false;
  const fetcher = vi.fn(async (path: RequestInfo, init?: RequestInit) => {
    if (init?.method) { decided = true; return Response.json({ state: "applied", resource: null }); }
    return String(path).includes("mode=") ? page(decided ? [] : [approval]) : Response.json(approval);
  });
  const user = userEvent.setup();
  render(<PublicationWorkbench {...base()} client={new RestartClient(fetcher)} />);
  await user.click((await screen.findAllByRole("button", { name: /审核私有资料|申请 request/ }))[0]);
  const panel = await screen.findByRole("article", { name: "申请详情" });
  await user.click(within(panel).getByLabelText(`部门 ${a} · 待审核`));
  await user.selectOptions(within(panel).getByLabelText("审核决定"), "reject");
  await user.type(within(panel).getByLabelText("审核理由"), "不予发布");
  await user.click(within(panel).getByRole("button", { name: "提交所选目标决定" }));
  await waitFor(() => expect(screen.queryByRole("article", { name: "申请详情" })).not.toBeInTheDocument());
  await waitFor(() => expect(screen.queryByText(/审核私有资料/)).not.toBeInTheDocument());
});
