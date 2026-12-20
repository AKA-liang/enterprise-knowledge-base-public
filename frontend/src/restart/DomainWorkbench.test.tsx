import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { DomainWorkbench } from "./DomainWorkbench";
import { RestartClient } from "./api";
import type { Me } from "./api";

vi.mock("../api/auth", () => ({ authorizedFetch: vi.fn() }));
const me: Me = { user_id: "customer", username: "customer", display_name: "客户", account_kind: "customer", status: "active", access_revision: 1, context_revision: 1, department_ids: [], role_assignments: [], customer_unit_id: null, capabilities: ["identity.read", "documents.read", "customer.membership.request"] };
const page = (items: unknown[] = []) => Response.json({ items, has_more: false, next_cursor: null });

it("labels only the current employee's never-shared documents as personal-library files", async () => {
  const employee: Me = { ...me, user_id: "owner", account_kind: "employee", capabilities: ["documents.read", "documents.worklist"] };
  const common = { current_version_id: "v1", lifecycle: "available", revision: 1, authorization_revision: 1, allowed_actions: [], scope_states: [] };
  const fetcher = vi.fn(async () => page([
    { ...common, id: "personal", title: "我的开发文档", original_uploader_id: "owner", first_shared_at: null },
    { ...common, id: "shared", title: "曾共享资料", original_uploader_id: "owner", first_shared_at: "2026-10-21T00:00:00Z" },
    { ...common, id: "other", title: "其他职责元数据", original_uploader_id: "other", first_shared_at: null },
  ]));
  render(<DomainWorkbench me={employee} client={new RestartClient(fetcher)} pane="documents" />);
  await screen.findByRole("button", { name: "我的开发文档" });
  expect(screen.getAllByText("个人库 · 仅本人可见")).toHaveLength(1);
  expect(screen.getByRole("button", { name: "我的开发文档" }).closest("li")).toHaveTextContent("个人库 · 仅本人可见");
  expect(screen.getByRole("button", { name: "曾共享资料" }).closest("li")).not.toHaveTextContent("个人库");
});

it("shows only own customer membership workflow and no upload or administration", async () => {
  const calls: string[] = [];
  const fetcher = vi.fn(async (path: RequestInfo) => { calls.push(String(path)); return page(); });
  render(<DomainWorkbench me={me} client={new RestartClient(fetcher)} />);
  await screen.findByRole("heading", { name: "客户单位归属" });
  await waitFor(() => expect(calls).toContain("/api/v1/customer-membership-requests?limit=100"));
  expect(calls.some(p => p.includes("/admin/") || p.startsWith("/api/v1/documents?"))).toBe(false);
  expect(screen.queryByRole("button", { name: "指定维护人" })).not.toBeInTheDocument();
  expect(screen.queryByText("上传")).not.toBeInTheDocument();
});

it("retains original membership command after uncertain response", async () => {
  const commands: RequestInit[] = [];
  const fetcher = vi.fn(async (_path: RequestInfo, init?: RequestInit) => {
    if (!init?.method) return page();
    commands.push(init);
    if (commands.length === 1) throw new TypeError("response lost");
    return Response.json({ operation_id: "original", state: "applied" });
  });
  const user = userEvent.setup();
  render(<DomainWorkbench me={me} client={new RestartClient(fetcher)} />);
  await user.type(screen.getByLabelText("申请单位名称"), "新客户单位");
  await user.click(screen.getByRole("button", { name: "提交归属申请" }));
  await screen.findByRole("button", { name: "重试原请求" });
  expect(screen.getByLabelText("申请单位名称")).toBeDisabled();
  await user.click(screen.getByRole("button", { name: "重试原请求" }));
  await screen.findByText("操作已生效");
  expect(commands[1].body).toBe(commands[0].body);
  expect(commands[1].headers).toEqual(commands[0].headers);
});

it("clears cached document metadata on current permission failure", async () => {
  let denied = false;
  const fetcher = vi.fn(async (path: RequestInfo) => {
    if (denied) return Response.json({ error: { code: "AUTHENTICATION_REQUIRED" } }, { status: 401 });
    if (String(path).startsWith("/api/v1/documents?")) return page([{ id: "private", title: "个人文件标题" }]);
    return page();
  });
  const user = userEvent.setup();
  render(<DomainWorkbench me={{ ...me, account_kind: "employee", capabilities: ["documents.worklist"] }} client={new RestartClient(fetcher)} />);
  await screen.findByRole("button", { name: "个人文件标题" });
  denied = true;
  await user.click(screen.getByRole("button", { name: "刷新客户与资料" }));
  await screen.findByText("登录已失效，请重新登录。");
  expect(screen.queryByText("个人文件标题")).not.toBeInTheDocument();
});

it("does not offer policy or maintenance changes to a read-only customer", async () => {
  const fetcher = vi.fn(async (path: RequestInfo) => String(path).includes("/documents/doc") ? Response.json({ id: "doc", title: "客户资料", lifecycle: "available", revision: 1, allowed_actions: ["view"] }) : page());
  const user = userEvent.setup();
  render(<DomainWorkbench me={me} client={new RestartClient(fetcher)} />);
  await user.type(screen.getByLabelText("资料引用标识"), "doc");
  await user.click(screen.getByRole("button", { name: "打开资料" }));
  await screen.findByRole("heading", { name: "客户资料" });
  expect(screen.queryByRole("button", { name: "禁止外部处理" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "查看有权历史" })).not.toBeInTheDocument();
});

it("discards late history and review notices after selecting another document", async () => {
  const delayed = new Map<string, (response: Response) => void>();
  const docs = ["one", "two"].map(id => ({ id, title: `资料 ${id}`, lifecycle: "available", revision: 1, allowed_actions: ["view", "history", "notices"] }));
  const fetcher = vi.fn(async (path: RequestInfo) => {
    const url = String(path);
    if (url.includes("/one/versions") || url.includes("/one/review-notices")) {
      return new Promise<Response>(resolve => { delayed.set(url.includes("/versions") ? "versions" : "notices", resolve); });
    }
    if (url.startsWith("/api/v1/documents?")) return page(docs);
    return Response.json(docs.find(doc => url.endsWith(`/${doc.id}`)));
  });
  const user = userEvent.setup();
  render(<DomainWorkbench me={{ ...me, account_kind: "employee", capabilities: ["documents.worklist"] }} client={new RestartClient(fetcher)} />);
  await user.click(await screen.findByRole("button", { name: "资料 one" }));
  await screen.findByRole("heading", { name: "资料 one" });
  await user.click(screen.getByRole("button", { name: "查看有权历史" }));
  await user.click(screen.getByRole("button", { name: "查看复核提醒" }));
  await user.click(screen.getByRole("button", { name: "资料 two" }));
  await screen.findByRole("heading", { name: "资料 two" });
  await act(async () => {
    delayed.get("versions")!(page([{ id: "old", display_title: "上一份资料的历史", version_number: 1 }]));
    delayed.get("notices")!(page([{ id: "old-notice" }]));
  });
  expect(screen.queryByText(/上一份资料的历史/)).not.toBeInTheDocument();
  expect(screen.queryByText("关联原资料已有变更，请核对本资料内容。")).not.toBeInTheDocument();
});

it("clears selected metadata when current context changes and the refreshed list succeeds", async () => {
  let current = true;
  const doc = { id: "private", title: "原权限可见资料", lifecycle: "available", revision: 1, allowed_actions: ["view"] };
  const fetcher = vi.fn(async (path: RequestInfo) => String(path).startsWith("/api/v1/documents?") ? page(current ? [doc] : []) : Response.json(doc));
  const client = new RestartClient(fetcher);
  const employee: Me = { ...me, account_kind: "employee", capabilities: ["documents.worklist"] };
  const user = userEvent.setup();
  const { rerender } = render(<DomainWorkbench me={employee} client={client} />);
  await user.click(await screen.findByRole("button", { name: doc.title }));
  await screen.findByRole("heading", { name: doc.title });
  current = false;
  rerender(<DomainWorkbench me={{ ...employee, context_revision: 2 }} client={client} />);
  await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(3));
  expect(screen.queryByText(doc.title)).not.toBeInTheDocument();
});
