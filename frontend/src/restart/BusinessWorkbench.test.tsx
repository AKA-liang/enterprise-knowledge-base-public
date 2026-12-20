import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { BusinessWorkbench } from "./BusinessWorkbench";
import { RestartClient } from "./api";
import type { Me } from "./api";

const record = { object_ref: "object-a", record_ref: "record-a", allowed_fields: { name: "青松项目", owner: "林晓", progress: 42 }, allowed_provenance: { source_name: "测试项目来源" }, document_links: [], newer_version_available: false, sync_error: null };
const me: Me = { user_id: "actor-a", username: "customer-a", display_name: "客户", account_kind: "customer", status: "active", access_revision: 1, context_revision: 1, department_ids: [], role_assignments: [], capabilities: ["business.read"] };

it("queries authorized original fields and removes stale values after a field denial", async () => {
  const user = userEvent.setup(); let revoked = false;
  const fetcher = vi.fn(async (input: RequestInfo) => {
    expect(String(input)).toBe("/api/v1/business/record-queries");
    return revoked ? Response.json({ error: { code: "CUSTOMER_FIELDS_UNAVAILABLE" } }, { status: 403 }) : Response.json({ items: [record], has_more: false, next_cursor: null });
  });
  render(<BusinessWorkbench me={me} client={new RestartClient(fetcher)} permissionFailure={vi.fn()} />);
  expect(screen.queryByText("业务对象与来源管理")).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "查询原始记录" }));
  await screen.findByText("林晓"); expect(screen.getByText("42")).toBeInTheDocument();
  revoked = true; await user.click(screen.getByRole("button", { name: "查询原始记录" }));
  await screen.findByText("该业务类型暂无客户可用字段，暂不可查询。");
  expect(screen.queryByText("林晓")).not.toBeInTheDocument();
});

it("revalidates opaque record references and clears the old projection on access loss", async () => {
  const user = userEvent.setup(); const lost = vi.fn();
  const client = new RestartClient(async input => String(input).endsWith("/resolve")
    ? Response.json({ error: { code: "RESOURCE_NOT_FOUND" } }, { status: 404 })
    : Response.json({ items: [record], has_more: false, next_cursor: null }));
  render(<BusinessWorkbench me={me} client={client} permissionFailure={lost} />);
  await user.click(screen.getByRole("button", { name: "查询原始记录" }));
  await user.click(await screen.findByRole("button", { name: "核验记录来源" }));
  await waitFor(() => expect(lost).toHaveBeenCalled());
  expect(screen.queryByText("林晓")).not.toBeInTheDocument();
});

it("freezes unconfirmed governance commands and retries the original key and body", async () => {
  const user = userEvent.setup(); const locked = vi.fn(); const submitted: RequestInit[] = [];
  const obj = { id: "object-a", type_id: "type-a", revision: 1, source_identity_ref: "source-a", query_state: "available", grants: [], external_processing_forbidden: false, sync_error: null };
  const fetcher = vi.fn(async (input: RequestInfo, init?: RequestInit) => {
    const path = String(input);
    if (path.endsWith("/grants")) { submitted.push(init!); if (submitted.length === 1) throw new TypeError("unconfirmed"); return Response.json({ operation: {}, resource: obj }); }
    const items = path.startsWith("/api/v1/business/objects?") ? [obj] : path.startsWith("/api/v1/business/object-types?") ? [{ id: "type-a", code: "project", field_registry: { name: { type: "text" } }, revision: 1 }] : [];
    return Response.json({ items, has_more: false, next_cursor: null });
  });
  render(<BusinessWorkbench me={{ ...me, account_kind: "employee", capabilities: ["business.read", "business.manage"] }} client={new RestartClient(fetcher)} permissionFailure={vi.fn()} onLockedChange={locked} />);
  await user.selectOptions(await screen.findByLabelText("业务对象"), "object-a");
  await user.click(screen.getByRole("button", { name: "加入授权清单" }));
  await user.click(screen.getByRole("button", { name: "保存完整授权" }));
  await screen.findByText("提交结果未确认，设置已冻结，请重试原请求核对。");
  expect(screen.getByLabelText("完整授权清单（清空后保存即撤销全部）")).toBeDisabled();
  expect(locked).toHaveBeenLastCalledWith(true);
  await user.click(screen.getByRole("button", { name: "重试原业务请求" }));
  await screen.findByText("操作已生效，记录内容请按当前权限重新查询。");
  expect(submitted[1].body).toBe(submitted[0].body);
  expect(submitted[1].headers).toEqual(submitted[0].headers);
});

it("separates received, ready and effective source states", async () => {
  const fetcher = vi.fn(async (input: RequestInfo) => {
    const path = String(input);
    const items = path.startsWith("/api/v1/source-sync-runs?") ? [{ id: "sync-a", source_version_key: "v2", state: "pending_review", received_at: "接收时刻", source_updated_at: "源更新时间", ready_at: "就绪时刻", effective_at: null, last_success_at: "同步成功时刻", safe_error: null, document_id: null }] : [];
    return Response.json({ items, has_more: false, next_cursor: null });
  });
  render(<BusinessWorkbench me={{ ...me, capabilities: ["business.read", "business.manage"] }} client={new RestartClient(fetcher)} permissionFailure={vi.fn()} />);
  await screen.findByText("v2 · 就绪待审核");
  expect(screen.getByText(/生效：未生效/)).toBeInTheDocument();
  expect(screen.getByText(/就绪：就绪时刻/)).toBeInTheDocument();
});
