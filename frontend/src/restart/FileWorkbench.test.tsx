import { act, fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { FileWorkbench } from "./FileWorkbench";
import { RestartClient } from "./api";
import type { Candidate, Me } from "./api";

vi.mock("../api/auth", () => ({ authorizedFetch: vi.fn() }));
vi.mock("hash-wasm", () => ({ sha256: async () => "f".repeat(64) }));
const me: Me = { user_id: "employee", username: "employee", display_name: "员工", account_kind: "employee", status: "active", access_revision: 1, context_revision: 1, department_ids: [], role_assignments: [], capabilities: ["files.upload"] };
const candidate: Candidate = { id: "candidate", document_id: "doc", upload_id: "upload", version_id: null, title: "测试候选", state: "uploading", revision: 1, scan_state: "unknown", scan_evidence_kind: null, processing_state: null, processing_evidence_kind: null, safe_error: null, cleanup_state: "not_needed", allowed_actions: ["withdraw"] };
const result = (state = "uploading") => ({ operation_id: "op", state: "pending", candidate: { ...candidate, state }, upload: { id: "upload", candidate_id: "candidate", document_id: "doc", state, part_bytes: 100, size: 3, received_parts: [], candidate_revision: 1 } });
afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); });
function file() {
  return Object.assign(new File(["abc"], "test.txt", { type: "text/plain" }), { arrayBuffer: async () => new TextEncoder().encode("abc").buffer });
}

it("opens the current authorized candidate after a creation conflict and separates its stages", async () => {
  let conflict = false;
  const current: Candidate = { ...candidate, title: "当前在途候选", state: "pending_review", scan_state: "passed", processing_state: "ready" };
  const fetcher = vi.fn(async (path: RequestInfo, init?: RequestInit) => {
    if (init?.method) { conflict = true; return Response.json({ error: { code: "CANDIDATE_IN_PROGRESS" } }, { status: 409 }); }
    if (String(path).includes("/documents/doc/candidates")) return Response.json({ items: conflict ? [current] : [], has_more: false, next_cursor: null });
    return Response.json(current);
  });
  const user = userEvent.setup();
  render(<FileWorkbench me={me} client={new RestartClient(fetcher)} document={{ id: "doc", title: "资料", current_version_id: "version", lifecycle: "available", revision: 2, authorization_revision: 1, source_governance_restore: false, allowed_actions: ["upload"] }} permissionFailure={vi.fn()} />);
  await user.upload(screen.getByLabelText("上传文件"), file());
  await user.click(screen.getByLabelText("作为当前资料的新版本"));
  fireEvent.submit(screen.getByRole("button", { name: "提交文件" }).closest("form")!);
  await screen.findByText("该资料已有在途候选，请先处理原候选。");
  await user.click(screen.getByRole("button", { name: "查看当前资料候选" }));
  await user.click(await screen.findByRole("button", { name: "当前在途候选 · 待审核" }));
  await screen.findByText("安全状态：扫描通过");
  expect(screen.getByText(/处理状态：处理就绪；版本审核：待审核/)).toBeInTheDocument();
});

it("retries the original part and completes without creating a second upload", async () => {
  const calls: { path: string; init?: RequestInit }[] = [];
  const fetcher = vi.fn(async (path: RequestInfo, init?: RequestInit) => {
    calls.push({ path: String(path), init });
    if (String(path).includes("/parts/") && calls.filter(c => c.path.includes("/parts/")).length === 1) throw new TypeError("reply lost");
    return Response.json(result(String(path).includes("/complete") ? "scanning" : "uploading"));
  });
  const user = userEvent.setup();
  render(<FileWorkbench me={me} client={new RestartClient(fetcher)} document={null} permissionFailure={vi.fn()} />);
  await user.upload(screen.getByLabelText("上传文件"), file());
  expect((screen.getByLabelText("上传文件") as HTMLInputElement).files).toHaveLength(1);
  fireEvent.submit(screen.getByRole("button", { name: "提交文件" }).closest("form")!);
  await screen.findByText("结果尚未确认，请继续原上传或重试原请求。");
  expect(screen.getByLabelText("上传文件")).toBeDisabled();
  await user.click(screen.getByRole("button", { name: "继续原上传" }));
  await screen.findByText("文件已提交，等待安全扫描；接纳与版本生效状态请分别核对。");
  const parts = calls.filter(c => c.path.includes("/parts/"));
  expect(parts).toHaveLength(2);
  expect(parts[1].init?.headers).toEqual(parts[0].init?.headers);
  expect(calls.filter(c => c.path === "/api/v1/uploads")).toHaveLength(1);
  expect(screen.queryByRole("button", { name: "读取候选原件" })).not.toBeInTheDocument();
});

it("retries upload creation using its original key when the response is unknown", async () => {
  const creations: RequestInit[] = [];
  const fetcher = vi.fn(async (path: RequestInfo, init?: RequestInit) => {
    if (String(path) === "/api/v1/uploads") {
      creations.push(init!);
      if (creations.length === 1) return Response.json({ error: { code: "DEPENDENCY_UNAVAILABLE" } }, { status: 503 });
    }
    return Response.json(result(String(path).includes("/complete") ? "scanning" : "uploading"));
  });
  const user = userEvent.setup();
  render(<FileWorkbench me={me} client={new RestartClient(fetcher)} document={null} permissionFailure={vi.fn()} />);
  await user.upload(screen.getByLabelText("上传文件"), file());
  fireEvent.submit(screen.getByRole("button", { name: "提交文件" }).closest("form")!);
  await screen.findByText("结果尚未确认，请继续原上传或重试原请求。");
  await user.click(screen.getByRole("button", { name: "继续原上传" }));
  await screen.findByText("文件已提交，等待安全扫描；接纳与版本生效状态请分别核对。");
  expect(creations[1].headers).toEqual(creations[0].headers);
  expect(creations[1].body).toBe(creations[0].body);
});

it("discards a candidate response from an earlier permission context", async () => {
  let complete!: (response: Response) => void;
  const fetcher = vi.fn(() => new Promise<Response>(resolve => { complete = resolve; }));
  const client = new RestartClient(fetcher);
  const user = userEvent.setup();
  const props = { me, client, document: null, permissionFailure: vi.fn() };
  const { rerender } = render(<FileWorkbench {...props} />);
  await user.type(screen.getByLabelText("候选引用标识"), "candidate");
  await user.click(screen.getByRole("button", { name: "查询候选状态" }));
  rerender(<FileWorkbench {...props} me={{ ...me, access_revision: 2, context_revision: 2 }} />);
  await act(async () => { complete(Response.json(candidate)); });
  expect(screen.queryByRole("heading", { name: candidate.title! })).not.toBeInTheDocument();
});

it("shows test evidence and failed cleanup separately from file acceptance", async () => {
  const fetcher = vi.fn(async () => Response.json({ ...candidate, state: "blocked", scan_evidence_kind: "test", processing_evidence_kind: "test", cleanup_state: "retry_wait", safe_error: "CLEANUP_INCOMPLETE", allowed_actions: ["retry", "withdraw"] }));
  const user = userEvent.setup();
  render(<FileWorkbench me={me} client={new RestartClient(fetcher)} document={null} permissionFailure={vi.fn()} />);
  await user.type(screen.getByLabelText("候选引用标识"), "candidate");
  await user.click(screen.getByRole("button", { name: "查询候选状态" }));
  await screen.findByText("测试扫描回执，仅用于流程验证。");
  expect(screen.getByText("测试处理结果，不代表真实解析或 OCR。")).toBeInTheDocument();
  expect(screen.getByText("暂存清理尚未完成。")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "重试临时清理" })).toBeInTheDocument();
});

it("automatically follows processing through activation and stops polling at the terminal state", async () => {
  const states = ["scanning", "processing", "activated"];
  const fetcher = vi.fn(async () => Response.json({ ...candidate, state: states.shift() ?? "activated", scan_state: "passed", processing_state: "complete" }));
  vi.useFakeTimers();
  vi.spyOn(window.document, "visibilityState", "get").mockReturnValue("visible");
  render(<FileWorkbench me={me} client={new RestartClient(fetcher)} document={null} permissionFailure={vi.fn()} />);
  await act(async () => {
    fireEvent.change(screen.getByLabelText("候选引用标识"), { target: { value: "candidate" } });
    fireEvent.submit(screen.getByRole("button", { name: "查询候选状态" }).closest("form")!);
  });
  expect(screen.getByText(/处理状态自动更新/)).toBeInTheDocument();
  await act(async () => { await vi.advanceTimersByTimeAsync(2100); });
  expect(screen.getByText("状态：等待或正在处理")).toBeInTheDocument();
  await act(async () => { await vi.advanceTimersByTimeAsync(2100); });
  expect(screen.getByText("状态：本人资料已生效")).toBeInTheDocument();
  await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
  expect(fetcher).toHaveBeenCalledTimes(3);
});

it("pauses failed status reads without resubmitting the file or automatically retrying processing", async () => {
  let reads = 0;
  const fetcher = vi.fn(async () => {
    if (++reads === 1) return Response.json({ ...candidate, state: "processing" });
    throw new TypeError("connection lost");
  });
  vi.useFakeTimers();
  vi.spyOn(window.document, "visibilityState", "get").mockReturnValue("visible");
  render(<FileWorkbench me={me} client={new RestartClient(fetcher)} document={null} permissionFailure={vi.fn()} />);
  await act(async () => {
    fireEvent.change(screen.getByLabelText("候选引用标识"), { target: { value: "candidate" } });
    fireEvent.submit(screen.getByRole("button", { name: "查询候选状态" }).closest("form")!);
  });
  expect(screen.getByText(/处理状态自动更新/)).toBeInTheDocument();
  await act(async () => { await vi.advanceTimersByTimeAsync(2100); });
  expect(screen.getByText(/状态更新已暂停/)).toBeInTheDocument();
  await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
  expect(fetcher).toHaveBeenCalledTimes(2);
});

it("discards a late automatic status response after permissions change", async () => {
  let reads = 0;
  let finish!: (value: Response) => void;
  const fetcher = vi.fn(async () => ++reads === 1 ? Response.json({ ...candidate, state: "scanning" }) : new Promise<Response>(resolve => { finish = resolve; }));
  const props = { me, client: new RestartClient(fetcher), document: null, permissionFailure: vi.fn() };
  vi.useFakeTimers();
  vi.spyOn(window.document, "visibilityState", "get").mockReturnValue("visible");
  const { rerender } = render(<FileWorkbench {...props} />);
  await act(async () => {
    fireEvent.change(screen.getByLabelText("候选引用标识"), { target: { value: "candidate" } });
    fireEvent.submit(screen.getByRole("button", { name: "查询候选状态" }).closest("form")!);
  });
  expect(screen.getByText(/处理状态自动更新/)).toBeInTheDocument();
  await act(async () => { await vi.advanceTimersByTimeAsync(2100); });
  rerender(<FileWorkbench {...props} me={{ ...me, access_revision: 2 }} />);
  await act(async () => { finish(Response.json({ ...candidate, state: "activated" })); });
  expect(screen.queryByRole("heading", { name: "测试候选" })).not.toBeInTheDocument();
});

it("does not mark an incomplete withdrawn upload as received", async () => {
  const fetcher = vi.fn(async () => Response.json({ ...candidate, state: "withdrawn", allowed_actions: [] }));
  const user = userEvent.setup();
  render(<FileWorkbench me={me} client={new RestartClient(fetcher)} document={null} permissionFailure={vi.fn()} />);
  await user.type(screen.getByLabelText("候选引用标识"), "candidate");
  await user.click(screen.getByRole("button", { name: "查询候选状态" }));
  await screen.findByText("状态：已撤回");
  expect(screen.getByRole("list", { name: "文件处理进度" }).querySelector("li")).toHaveAttribute("data-complete", "false");
});
