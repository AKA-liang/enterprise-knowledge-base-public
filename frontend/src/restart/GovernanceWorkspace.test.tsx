import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { IdentityWorkbench } from "./IdentityWorkbench";
import { RestartClient } from "./api";
import type { Me } from "./api";

vi.mock("../api/auth", () => ({ authorizedFetch: vi.fn(), ensureSession: () => Promise.resolve(), reauthenticate: vi.fn(), signOut: vi.fn() }));
const session = () => Promise.resolve();
const page = (items: unknown[] = []) => Response.json({ items, has_more: false, next_cursor: null });
const me: Me = {
  user_id: "manager", username: "manager", display_name: "治理人员", account_kind: "employee", status: "active",
  access_revision: 1, context_revision: 1, department_ids: [],
  role_assignments: [{ role: "company_knowledge_admin", scope_kind: "company", scope_id: null }, { role: "department_knowledge_admin", scope_kind: "department", scope_id: "dept-a" }],
  capabilities: ["identity.read", "documents.read", "documents.worklist", "files.upload", "approvals.read", "maintenance.handovers", "audit.governance"],
  work_scopes: [
    { key: "all", kind: "all", label: "全部有权工作" },
    { key: "company", kind: "company", label: "公司知识治理" },
    { key: "department:dept-a", kind: "department", department_id: "dept-a", label: "部门 A 治理" },
  ],
};
const doc = { id: "doc", title: "当前有权标题", lifecycle: "available", revision: 1, authorization_revision: 1, source_governance_restore: false, current_version_id: null, allowed_actions: ["view"] };

it("switches company and department work without losing the combined role option", async () => {
  const fetcher = vi.fn(async (path: RequestInfo) => String(path) === "/api/v1/me" ? Response.json(me) : page([doc]));
  const user = userEvent.setup(); render(<IdentityWorkbench client={new RestartClient(fetcher)} session={session} />);
  await screen.findByRole("button", { name: "当前有权标题" });
  await user.selectOptions(screen.getByLabelText("资料与审核工作范围", { exact: false }), "company");
  await waitFor(() => expect(fetcher.mock.calls.some(([path]) => String(path).includes("documents?work_scope=company"))).toBe(true));
  await user.selectOptions(screen.getByRole("combobox"), "department:dept-a");
  await waitFor(() => expect(fetcher.mock.calls.some(([path]) => String(path).includes("work_scope=department&department_id=dept-a"))).toBe(true));
  expect(screen.getByRole("option", { name: "公司知识治理" })).toBeInTheDocument();
  await user.selectOptions(screen.getByRole("combobox"), "all");
  await screen.findByRole("button", { name: "当前有权标题" });
  expect(fetcher.mock.calls.every(([path]) => !String(path).includes("/admin/"))).toBe(true);
});

it("keeps a customer in read and membership entry points", async () => {
  const customer: Me = { ...me, account_kind: "customer", role_assignments: [], work_scopes: [], capabilities: ["documents.read", "customer.membership.read", "customer.membership.request"] };
  const fetcher = vi.fn(async (path: RequestInfo) => String(path) === "/api/v1/me" ? Response.json(customer) : page());
  const user = userEvent.setup(); render(<IdentityWorkbench client={new RestartClient(fetcher)} session={session} />);
  await screen.findByRole("button", { name: "客户资料" });
  expect(screen.queryByRole("button", { name: "发布与审核" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "上传与候选" })).not.toBeInTheDocument();
  expect(screen.queryByRole("combobox")).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "客户单位归属" }));
  await screen.findByLabelText("申请单位名称");
  expect(fetcher.mock.calls.every(([path]) => !String(path).includes("/admin/") && !String(path).includes("approval-requests"))).toBe(true);
});

it("locks scope and outer navigation until the original uncertain upload is resolved", async () => {
  const mutations: RequestInit[] = []; const locked = vi.fn();
  const fetcher = vi.fn(async (path: RequestInfo, init?: RequestInit) => {
    if (String(path) === "/api/v1/me") return Response.json(me);
    if (init?.method) {
      mutations.push(init);
      if (mutations.length === 1) throw new TypeError("controlled lost response");
      return Response.json({ error: { code: "VALIDATION_ERROR" } }, { status: 400 });
    }
    return page();
  });
  const user = userEvent.setup(); render(<IdentityWorkbench client={new RestartClient(fetcher)} session={session} onLockedChange={locked} />);
  await user.click(await screen.findByRole("button", { name: "上传与候选" }));
  await user.upload(screen.getByLabelText("上传文件"), new File(["body"], "draft.txt", { type: "text/plain" }));
  fireEvent.submit(screen.getByRole("button", { name: "提交文件" }).closest("form")!);
  await screen.findByText("结果尚未确认，请继续原上传或重试原请求。");
  expect(screen.getByRole("button", { name: "资料工作台" })).toBeDisabled();
  expect(screen.getByRole("combobox")).toBeDisabled();
  expect(screen.getByLabelText("资料引用标识")).toBeDisabled();
  expect(locked).toHaveBeenLastCalledWith(true);
  await user.click(screen.getByRole("button", { name: "继续原上传" }));
  await waitFor(() => expect(screen.getByRole("button", { name: "资料工作台" })).toBeEnabled());
  expect(mutations[1]).toEqual(mutations[0]);
  expect(locked).toHaveBeenLastCalledWith(false);
});

it("clears every governance view when another request detects lost access", async () => {
  const fetcher = vi.fn(async (path: RequestInfo) => String(path) === "/api/v1/me" ? Response.json(me) : String(path) === "/denied" ? Response.json({ error: { code: "ACTION_FORBIDDEN" } }, { status: 403 }) : page([doc]));
  const client = new RestartClient(fetcher); render(<IdentityWorkbench client={client} session={session} />);
  await screen.findByRole("button", { name: "当前有权标题" });
  await act(async () => { await client.request("/denied").catch(() => undefined); });
  expect(screen.queryByText("当前有权标题")).not.toBeInTheDocument();
  expect(screen.queryByRole("option", { name: "公司知识治理" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "发布与审核" })).not.toBeInTheDocument();
  expect(screen.getByRole("alert")).toHaveTextContent("当前账号没有此操作权限");
});

it("retains the recovery blocker when a manual identity refresh is rejected", async () => {
  let blocked = false;
  const fetcher = vi.fn(async (path: RequestInfo) => blocked
    ? Response.json({ error: { code: "CONTROL_REPLAY_REQUIRED" } }, { status: 503 })
    : String(path) === "/api/v1/me" ? Response.json(me) : page([doc]));
  const user = userEvent.setup(); render(<IdentityWorkbench client={new RestartClient(fetcher)} session={session} />);
  await screen.findByRole("button", { name: "当前有权标题" }); blocked = true;
  await user.click(screen.getByRole("button", { name: "刷新" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("当前事实尚未追平，业务访问已封锁");
  expect(screen.queryByText("当前有权标题")).not.toBeInTheDocument();
  expect(screen.getByText("当前工作内容已撤下，请刷新核对账号与权限。")).toBeInTheDocument();
});

it("does not restore old admin lists or clear the new identity when a late list returns", async () => {
  let finish!: (value: Response) => void; let current = { ...me, capabilities: ["identity.admin", "identity.read", "documents.read"] };
  const fetcher = vi.fn(async (path: RequestInfo) => {
    if (String(path) === "/api/v1/me") return Response.json(current);
    if (String(path).includes("/admin/accounts?")) return new Promise<Response>(resolve => { finish = resolve; });
    if (String(path) === "/denied") return Response.json({ error: { code: "ACTION_FORBIDDEN" } }, { status: 403 });
    return page();
  });
  const client = new RestartClient(fetcher); const user = userEvent.setup();
  render(<IdentityWorkbench client={client} session={session} />);
  await waitFor(() => expect(finish).toBeTypeOf("function"));
  await act(async () => { await client.request("/denied").catch(() => undefined); });
  current = { ...me, capabilities: ["identity.read", "documents.read"], work_scopes: [] };
  await user.click(screen.getByRole("button", { name: "刷新" }));
  await screen.findByRole("button", { name: "资料工作台" });
  await act(async () => { finish(page([{ id: "old", username: "迟到的管理员列表" }])); });
  expect(screen.queryByText("迟到的管理员列表")).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "资料工作台" })).toBeInTheDocument();
});

it("ignores a late admin write after access was revoked and a fresh identity was loaded", async () => {
  let finish!: (value: Response) => void;
  let current = { ...me, capabilities: ["identity.admin", "identity.read", "documents.read"] };
  const fetcher = vi.fn(async (path: RequestInfo, init?: RequestInit) => {
    if (String(path) === "/api/v1/me") return Response.json(current);
    if (String(path) === "/denied") return Response.json({ error: { code: "ACTION_FORBIDDEN" } }, { status: 403 });
    if (init?.method) return new Promise<Response>(resolve => { finish = resolve; });
    return page();
  });
  const client = new RestartClient(fetcher); const user = userEvent.setup();
  render(<IdentityWorkbench client={client} session={session} />);
  await user.type(await screen.findByLabelText("用户名"), "original-user");
  await user.type(screen.getByLabelText("初始密码"), "test-only-password");
  await user.click(screen.getByRole("button", { name: "建立账号" }));
  await waitFor(() => expect(finish).toBeTypeOf("function"));
  await act(async () => { await client.request("/denied").catch(() => undefined); });
  current = { ...me, capabilities: ["identity.read", "documents.read"], work_scopes: [] };
  await user.click(screen.getByRole("button", { name: "刷新" }));
  await screen.findByRole("button", { name: "资料工作台" });
  await act(async () => { finish(Response.json({ operation_id: "old-op", state: "applied" })); });
  expect(screen.getByRole("button", { name: "资料工作台" })).toBeInTheDocument();
  expect(screen.queryByText("操作已生效")).not.toBeInTheDocument();
  expect(screen.queryByLabelText("用户名")).not.toBeInTheDocument();
});
