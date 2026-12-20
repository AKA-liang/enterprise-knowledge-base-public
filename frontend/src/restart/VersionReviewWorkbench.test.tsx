import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { PublicationWorkbench } from "./PublicationWorkbench";
import { RestartClient } from "./api";
import type { Approval, Candidate, DocumentInfo, Me, VersionInfo } from "./api";

vi.mock("../api/auth", () => ({ authorizedFetch: vi.fn() }));
const me: Me = { user_id: "maintainer", username: "maintainer", display_name: "维护人", account_kind: "employee", status: "active", access_revision: 1, context_revision: 1, department_ids: [], role_assignments: [], capabilities: ["approvals.read"] };
const doc: DocumentInfo = { id: "doc", title: "当前旧版", current_version_id: "v1", lifecycle: "available", revision: 5, authorization_revision: 2, source_governance_restore: false, first_shared_at: "2026-10-19T00:00:00Z", allowed_actions: ["version_review", "upload"] };
const c: Candidate = { id: "candidate", document_id: "doc", version_id: "v2", generation_id: "g2", upload_id: "upload", title: "驳回原稿", state: "rejected", revision: 4, scan_state: "passed", scan_evidence_kind: "test", processing_state: "ready", processing_evidence_kind: "test", safe_error: null, cleanup_state: "not_needed", allowed_actions: [] };
const v: VersionInfo = { id: "v1", version_number: 1, display_title: "隔离原件", original_filename: "original.txt", media_type: "text/plain", created_at: "2026-10-19T00:00:00Z", safety_state: "isolated", effective: true, restoration_receipt_id: "receipt-new", allowed_actions: ["restore_version_safety"] };
const request: Approval = { id: "review", document_id: "doc", version_id: "v2", candidate_id: "candidate", generation_id: "g2", title: "驳回原稿", action: "activate_version", submitted_by: "maintainer", state: "pending", revision: 3, basis_revision: 5, ready: true, content_available: true, allowed_actions: ["withdraw"], created_at: "2026-10-19T00:00:00Z", targets: [{ id: "item", target: { kind: "document", id: "doc" }, review_route: "company", state: "pending", revision: 1, decision: null, allowed_actions: ["approve", "reject"] }] };
const page = (items: unknown[] = []) => Response.json({ items, next_cursor: null, has_more: false });
const result = (resource: Approval | null) => Response.json({ state: "applied", resource });
const base = () => ({ me, documents: [doc], document: doc, permissionFailure: vi.fn(), onChanged: vi.fn(async () => undefined) });

it("resubmits the original rejected version and candidate without scope activation parameters", async () => {
  const commands: RequestInit[] = [];
  const fetcher = vi.fn(async (path: RequestInfo, init?: RequestInit) => { if (init?.method) { commands.push(init); return result(request); } return page(String(path).includes("/candidates") ? [c] : []); });
  const user = userEvent.setup();
  render(<PublicationWorkbench {...base()} client={new RestartClient(fetcher)} />);
  await user.click(screen.getByRole("button", { name: "读取候选与安全状态" }));
  await user.selectOptions(await screen.findByLabelText("新版候选"), "candidate");
  await user.click(screen.getByRole("button", { name: "提交新版审核或原稿重提" }));
  await screen.findByRole("article", { name: "申请详情" });
  expect(JSON.parse(String(commands[0].body))).toEqual({ action: "activate_version", version_id: "v2", candidate_id: "candidate" });
  expect(commands[0].headers).toMatchObject({ "If-Match": '"v5"' });
  expect(screen.getByLabelText("整份版本（公司审核） · 待审核")).toBeInTheDocument();
});

it("binds safety recovery to the selected receipt and keeps the unsafe original unreadable", async () => {
  const commands: RequestInit[] = [];
  const restore: Approval = { ...request, action: "restore_version_safety", version_id: "v1", candidate_id: null, generation_id: null, scan_receipt_id: "receipt-new" };
  const fetcher = vi.fn(async (path: RequestInfo, init?: RequestInit) => { if (init?.method) { commands.push(init); return result(restore); } return page(String(path).includes("/versions") ? [v] : []); });
  const user = userEvent.setup();
  render(<PublicationWorkbench {...base()} client={new RestartClient(fetcher)} />);
  await user.click(screen.getByRole("button", { name: "读取候选与安全状态" }));
  await user.selectOptions(await screen.findByLabelText("待恢复版本"), "v1");
  await user.click(screen.getByRole("button", { name: "提交安全恢复" }));
  await screen.findByText("绑定扫描回执 receipt-new；批准前原件保持隔离。");
  expect(JSON.parse(String(commands[0].body))).toEqual({ action: "restore_version_safety", version_id: "v1", scan_receipt_id: "receipt-new" });
  expect(screen.queryByRole("button", { name: "读取审核原件" })).not.toBeInTheDocument();
});

it("freezes an unknown activation and retries the exact candidate/version command", async () => {
  const commands: RequestInit[] = [];
  const fetcher = vi.fn(async (path: RequestInfo, init?: RequestInit) => { if (init?.method) { commands.push(init); if (commands.length === 1) throw new TypeError("connection"); return result(request); } return page(String(path).includes("/candidates") ? [c] : []); });
  const user = userEvent.setup();
  render(<PublicationWorkbench {...base()} client={new RestartClient(fetcher)} />);
  await user.click(screen.getByRole("button", { name: "读取候选与安全状态" }));
  await user.selectOptions(await screen.findByLabelText("新版候选"), "candidate");
  await user.click(screen.getByRole("button", { name: "提交新版审核或原稿重提" }));
  await screen.findByRole("button", { name: "继续原审核请求" });
  expect(screen.getByLabelText("新版候选")).toBeDisabled();
  await user.click(screen.getByRole("button", { name: "继续原审核请求" }));
  await screen.findByRole("article", { name: "申请详情" });
  expect(commands[1].body).toBe(commands[0].body);
  expect(commands[1].headers).toEqual(commands[0].headers);
});

it("discards late candidate and safety metadata after choosing another document", async () => {
  const pending: ((response: Response) => void)[] = [];
  const fetcher = vi.fn(async (path: RequestInfo) => /\/(candidates|versions)/.test(String(path)) ? new Promise<Response>(resolve => { pending.push(resolve); }) : page());
  const user = userEvent.setup(); const props = base(); const client = new RestartClient(fetcher);
  const view = render(<PublicationWorkbench {...props} client={client} />);
  await user.click(screen.getByRole("button", { name: "读取候选与安全状态" }));
  view.rerender(<PublicationWorkbench {...props} document={{ ...doc, id: "another" }} client={client} />);
  await act(async () => { pending[0](page([c])); pending[1](page([v])); });
  expect(screen.queryByRole("option", { name: /驳回原稿/ })).not.toBeInTheDocument();
  expect(screen.queryByRole("option", { name: /隔离原件/ })).not.toBeInTheDocument();
});

it("explains missing recovery evidence and the private direct-recovery rule", async () => {
  let writes = 0;
  const fetcher = vi.fn(async (path: RequestInfo, init?: RequestInit) => { if (init?.method) writes += 1; return page(String(path).includes("/versions") ? [{ ...v, restoration_receipt_id: null, allowed_actions: [] }] : []); });
  const user = userEvent.setup();
  render(<PublicationWorkbench {...base()} document={{ ...doc, first_shared_at: null }} client={new RestartClient(fetcher)} />);
  await user.click(screen.getByRole("button", { name: "读取候选与安全状态" }));
  await screen.findByText("隔离版本尚无可用于恢复的新有效扫描回执，请先完成复扫。");
  expect(screen.getByText("本人从未共享的私有版本满足条件后直接恢复并留痕。")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "提交新版审核或原稿重提" })).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "提交安全恢复" }));
  await waitFor(() => expect(writes).toBe(0));
});
