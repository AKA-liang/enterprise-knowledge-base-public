import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { IdentityWorkbench } from "./IdentityWorkbench";
import { RestartClient } from "./api";
import type { Account, Department, Me } from "./api";

vi.mock("../api/auth", () => ({
  authorizedFetch: vi.fn(), ensureSession: () => Promise.resolve(),
  reauthenticate: vi.fn(), signOut: vi.fn(),
}));
const session = () => Promise.resolve();
const department: Department = { id: "d-a", name: "部门 A", status: "active", revision: 1, parent_id: null };
const employee: Account = {
  id: "employee", username: "employee", account_kind: "employee", display_name: "员工",
  status: "active", email: null, phone: null, access_revision: 1, revision: 4,
  identity_operation_id: null, department_ids: [department.id], role_assignments: [
    { role: "system_admin", scope_kind: "company", scope_id: null },
    { role: "company_knowledge_admin", scope_kind: "company", scope_id: null },
    { role: "department_knowledge_admin", scope_kind: "department", scope_id: department.id },
  ],
};
const me: Me = {
  user_id: "root", username: "admin", display_name: "管理员", account_kind: "employee",
  status: "active", access_revision: 1, context_revision: 1, department_ids: [], role_assignments: [],
  capabilities: ["identity.read", "identity.admin"],
};

it("opens only the agent task surface without a document workbench", async () => {
  const fetcher = vi.fn(async () => Response.json({ ...me, capabilities: ["agent.use"], work_scopes: [{ key: "all", label: "全部有权工作", kind: "all" }] }));
  render(<IdentityWorkbench client={new RestartClient(fetcher)} session={session} />);
  await screen.findByRole("heading", { name: "自有智能体接入" });
  expect(screen.queryByLabelText(/资料与审核工作范围/)).not.toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "客户与资料工作台" })).not.toBeInTheDocument();
});

function fixture({ readonly = false, loseFirst = false, stale = false, expireAfterWrite = false } = {}) {
  let mutations = 0;
  const commands: RequestInit[] = [];
  const fetcher = vi.fn(async (input: RequestInfo, init?: RequestInit) => {
    const path = String(input);
    if (!init?.method || init.method === "GET") {
      if (path === "/api/v1/me") {
        if (expireAfterWrite && mutations) return Response.json({ error: { code: "AUTHENTICATION_REQUIRED", details: {} } }, { status: 401 });
        return Response.json({ ...me, capabilities: readonly ? ["identity.read"] : me.capabilities });
      }
      if (path.startsWith("/api/v1/admin/accounts?")) return Response.json({ items: [employee], has_more: false, next_cursor: null });
      if (path.startsWith("/api/v1/admin/departments?")) return Response.json({ items: [department, { ...department, id: "d-b", name: "部门 B" }], has_more: false, next_cursor: null });
    }
    commands.push(init!); mutations += 1;
    if (loseFirst && mutations === 1) throw new TypeError("network lost after server commit");
    if (stale) return Response.json({ error: { code: "ETAG_MISMATCH", details: {} } }, { status: 409 });
    return Response.json({ operation_id: "original", state: "applied", phase: "committed", revision: 1,
      result_ref: { kind: "account", id: "employee" }, safe_error: null, retryable: false,
      status_url: "/api/v1/operations/original", resource: employee });
  });
  return { client: new RestartClient(fetcher), fetcher, commands };
}

it("creates an independent account with optional empty contacts", async () => {
  const server = fixture(); const user = userEvent.setup();
  render(<IdentityWorkbench client={server.client} session={session} />);
  await screen.findByRole("heading", { name: "建立账号" });
  await user.type(screen.getByLabelText("用户名"), "new-user");
  await user.type(screen.getByLabelText("初始密码"), "private-browser-password");
  await user.click(screen.getByRole("button", { name: "建立账号" }));
  await screen.findByText("操作已生效");
  expect(JSON.parse(server.commands[0].body as string)).toMatchObject({
    username: "new-user", account_kind: "employee", email: null, phone: null,
    temporary_password: "private-browser-password", force_password_reset: true,
  });
  expect(screen.getByLabelText("初始密码")).toHaveValue("");
});

it("recovers an unconfirmed command with exactly the original key and body", async () => {
  const server = fixture({ loseFirst: true }); const user = userEvent.setup();
  render(<IdentityWorkbench client={server.client} session={session} />);
  await screen.findByLabelText("用户名");
  await user.type(screen.getByLabelText("用户名"), "new-user");
  await user.type(screen.getByLabelText("初始密码"), "private-browser-password");
  await user.click(screen.getByRole("button", { name: "建立账号" }));
  await user.click(await screen.findByRole("button", { name: "重试原请求" }));
  await screen.findByText("操作已生效");
  expect(server.commands).toHaveLength(2);
  expect(server.commands[1]).toEqual(server.commands[0]);
});

it("keeps compatible company and department roles when adding another department role", async () => {
  const server = fixture(); const user = userEvent.setup();
  render(<IdentityWorkbench client={server.client} session={session} />);
  await user.click(await screen.findByRole("button", { name: "employee" }));
  expect(screen.getByLabelText("系统管理员")).toBeChecked();
  expect(screen.getByLabelText("公司知识管理员")).toBeChecked();
  expect(screen.getByLabelText("部门 A知识管理员")).toBeChecked();
  await user.click(screen.getByLabelText("部门 B知识管理员"));
  await user.click(screen.getByRole("button", { name: "保存管理角色" }));
  await waitFor(() => expect(server.commands).toHaveLength(1));
  expect(JSON.parse(server.commands[0].body as string).assignments).toHaveLength(4);
  expect(new Headers(server.commands[0].headers).get("If-Match")).toBe('"v4"');
});

it("does not request management lists for an account without the system role", async () => {
  const server = fixture({ readonly: true });
  render(<IdentityWorkbench client={server.client} session={session} />);
  await screen.findByRole("heading", { name: "当前账号" });
  expect(screen.queryByRole("button", { name: "建立账号" })).not.toBeInTheDocument();
  expect(server.fetcher.mock.calls.every(([url]) => url === "/api/v1/me")).toBe(true);
});

it("shows a stale-version conflict without silently resubmitting the edit", async () => {
  const server = fixture({ stale: true }); const user = userEvent.setup();
  render(<IdentityWorkbench client={server.client} session={session} />);
  await user.click(await screen.findByRole("button", { name: "employee" }));
  await user.click(screen.getByRole("button", { name: "保存账号信息" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("资料已被更新");
  expect(server.commands).toHaveLength(1);
  expect(screen.queryByRole("button", { name: "重试原请求" })).not.toBeInTheDocument();
});

it("removes the previous management view when the account becomes inactive", async () => {
  const server = fixture({ expireAfterWrite: true }); const user = userEvent.setup();
  render(<IdentityWorkbench client={server.client} session={session} />);
  await user.click(await screen.findByRole("button", { name: "employee" }));
  await user.click(screen.getByRole("button", { name: "保存账号信息" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("登录已失效或账号已停用");
  expect(screen.queryByRole("button", { name: "保存管理角色" })).not.toBeInTheDocument();
});
