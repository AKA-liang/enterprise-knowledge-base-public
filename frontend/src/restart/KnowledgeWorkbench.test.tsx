import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { KnowledgeWorkbench } from "./KnowledgeWorkbench";
import { RestartClient } from "./api";

const hit = { document_id: "doc-a", version_id: "version-a", generation_id: "gen-a", chunk_id: "chunk-a",
  title: "原始台账", filename: "原始台账.xlsx", text: "青松 林晓 999", quality: "reliable",
  anchor: { schema_version: 1, kind: "spreadsheet", document_id: "doc-a", version_id: "version-a",
    sheet: "台账", row_start: 2, row_end: 2, column_start: 1, column_end: 3, cell_range: "A2:C2", rotation: 0, preview_scale: 1 },
  table_data: { cells: [{ address: "C2", saved_value: "999", display_text: "999", formula: "=B2*2", cached_result_state: "present" }] } };
const completed = { run_id: "run-a", message_id: "run-a", conversation_id: "conversation-a", status: "completed",
  safe_error: null, question: "青松负责人？", segments: [{ segment_id: "segment-a", kind: "excerpt", text: "青松由林晓负责。", source_refs: ["cite-a"], visibility: "visible", reason_code: null }],
  citations: [{ citation_id: "cite-a", source_kind: "document", visibility: "visible", document_id: "doc-a", version_id: "version-a", title: "原始台账", text: "原文记录林晓", anchor: hit.anchor, newer_version_available: false }] };

afterEach(() => { vi.restoreAllMocks(); });

it.each([
  ["ready", "语义检索和相关性重排已启用。"],
  ["unavailable", "语义服务暂不可用，本次使用关键词检索。"],
  ["restricted", "当前资料的处理限制要求使用本地关键词检索。"],
])("shows actual retrieval status: %s", async (status, message) => {
  const user = userEvent.setup();
  const fetcher = vi.fn(async () => Response.json({ items: [hit], retrieval_status: status }));
  render(<KnowledgeWorkbench client={new RestartClient(fetcher)} />);
  await user.type(screen.getByLabelText("搜索资料"), "青松");
  await user.click(screen.getByRole("button", { name: "搜索" }));
  expect(await screen.findByText(message)).toBeVisible();
  expect(screen.getByText(hit.text)).toBeVisible();
});

it("opens secondary web tools without enabling networking or making a request", async () => {
  const user = userEvent.setup(); const s = server();
  render(<KnowledgeWorkbench client={s.client} allowWeb />);
  const disclosure = screen.getByText("联网检索与网页保存").closest("details")!;
  expect(disclosure).not.toHaveAttribute("open");
  await user.click(screen.getByText("联网检索与网页保存"));
  expect(disclosure).toHaveAttribute("open");
  expect(screen.getByRole("button", { name: "检索网络" })).toBeVisible();
  expect(screen.getByLabelText("本次主动联网检索")).not.toBeChecked();
  expect(s.fetcher).not.toHaveBeenCalled();
});

it("keeps an unconfirmed web request visible and frozen until its original retry completes", async () => {
  const user = userEvent.setup(); const locked = vi.fn(); let attempts = 0;
  const fetcher = vi.fn(async () => {
    if (++attempts === 1) throw new TypeError("unknown result");
    return Response.json({ id: "search-a", status: "completed", results: [], safe_error: null });
  });
  render(<KnowledgeWorkbench client={new RestartClient(fetcher)} allowWeb onLockedChange={locked} />);
  const summary = screen.getByText("联网检索与网页保存");
  const disclosure = summary.closest("details")!;
  await user.click(summary);
  await user.type(screen.getByLabelText("本次联网检索词"), "测试关键词");
  await user.click(screen.getByRole("button", { name: "检索网络" }));
  await screen.findByText("提交结果未确认，请重试原请求；输入已冻结。");
  expect(locked).toHaveBeenLastCalledWith(true);
  expect(screen.getByLabelText("向资料提问")).toBeDisabled();
  await user.click(summary);
  expect(disclosure).toHaveAttribute("open");
  await user.click(screen.getByRole("button", { name: "重试原联网请求" }));
  await screen.findByText("本次没有网络检索结果。");
  expect(fetcher.mock.calls[0]).toEqual(fetcher.mock.calls[1]);
  await waitFor(() => expect(locked).toHaveBeenLastCalledWith(false));
  expect(screen.getByLabelText("向资料提问")).toBeEnabled();
  await user.click(summary);
  expect(disclosure).not.toHaveAttribute("open");
});

it("keeps networking off by default and sends only the user's explicit keywords when enabled", async () => {
  const user = userEvent.setup(); const s = server();
  render(<KnowledgeWorkbench client={s.client} allowWeb />);
  expect(screen.getByLabelText("本次主动联网检索")).not.toBeChecked();
  await user.click(screen.getByLabelText("本次主动联网检索"));
  await user.type(screen.getByLabelText(/主动提供联网关键词/), "员工主动词");
  await user.type(screen.getByLabelText("向资料提问"), "本次问题");
  await user.click(screen.getByRole("button", { name: "提交问题" }));
  await screen.findByText("回答完成");
  expect(JSON.parse(String(s.submitted[0].body))).toMatchObject({ question: "本次问题", web: { enabled: true, keywords: ["员工主动词"] } });
});

it("prevents networking for a fixed document selection", async () => {
  const user = userEvent.setup(); const s = server();
  render(<KnowledgeWorkbench client={s.client} allowWeb />);
  await user.click(screen.getByLabelText("本次主动联网检索"));
  await user.click(screen.getByLabelText("仅所选资料"));
  expect(screen.getByLabelText("本次主动联网检索")).toBeDisabled();
  expect(screen.getByLabelText("本次主动联网检索")).not.toBeChecked();
  expect(screen.queryByLabelText(/主动提供联网关键词/)).not.toBeInTheDocument();
});

it("distinguishes a newly synchronized source from the approved effective version", async () => {
  const fetcher = vi.fn(async () => Response.json({ items: [{ ...hit, source_sync: { last_success_at: "2026-10-20T09:00:00+08:00", last_effective_at: "2026-10-20T08:00:00+08:00", latest_ready_pending_review: true, safe_error: null } }], next_cursor: null }));
  render(<KnowledgeWorkbench client={new RestartClient(fetcher)} />);
  const user = userEvent.setup();
  await user.type(screen.getByLabelText("搜索资料"), "青松项目");
  await user.click(screen.getByRole("button", { name: "搜索" }));
  await screen.findByText(/来源新版已就绪待审核，当前继续已审核版本/);
  expect(screen.getByText(/当前版本生效：2026-10-20T08:00:00/)).toBeInTheDocument();
});

it("defaults to automatic source choice and lets the user request only business records", async () => {
  const user = userEvent.setup(); const s = server();
  render(<KnowledgeWorkbench client={s.client} />);
  expect(screen.getByLabelText("问答来源")).toHaveValue("auto");
  await user.selectOptions(screen.getByLabelText("问答来源"), "business");
  await user.type(screen.getByLabelText("向资料提问"), "青松项目状态");
  await user.click(screen.getByRole("button", { name: "提交问题" }));
  await screen.findByText("回答完成");
  expect(JSON.parse(String(s.submitted[0].body))).toMatchObject({ scope: "business", selection: { mode: "authorized", document_ids: [] } });
});

it("uses the fixed public-audience paths for the visitor workbench", async () => {
  const user = userEvent.setup();
  const fetcher = vi.fn(async (input: RequestInfo) => {
    expect(String(input)).toBe("/api/v1/public/knowledge/search");
    return Response.json({ items: [], next_cursor: null });
  });
  render(<KnowledgeWorkbench publicMode client={new RestartClient(fetcher)} />);
  await user.type(screen.getByLabelText("搜索资料"), "公开资料");
  await user.click(screen.getByRole("button", { name: "搜索" }));
  await screen.findByText("当前范围内没有命中。");
  expect(fetcher.mock.calls[0][0]).toBe("/api/v1/public/knowledge/search");
});

function server({ loseFirst = false, revoke = false, uncertain = false } = {}) {
  const submitted: RequestInit[] = [];
  const fetcher = vi.fn(async (input: RequestInfo, init?: RequestInit) => {
    const path = String(input);
    if (path === "/api/v1/knowledge/search") return Response.json({ items: [{ ...hit, quality: uncertain ? "uncertain" : "reliable" }], next_cursor: null });
    if (path === "/api/v1/knowledge/chat-runs" && init?.method === "POST") {
      submitted.push(init);
      if (loseFirst && submitted.length === 1) throw new TypeError("unknown result");
      return Response.json(completed, { status: 202 });
    }
    if (path === "/api/v1/knowledge/chat-runs/run-a") return Response.json(revoke ? { ...completed,
      segments: [{ ...completed.segments[0], visibility: "hidden", text: null }],
      citations: [{ citation_id: "cite-a", source_kind: "document", visibility: "restricted" }] } : completed);
    if (path.endsWith("/source") || path === "/api/v1/knowledge/chunks/chunk-a") return revoke
      ? Response.json({ error: { code: "RESOURCE_NOT_FOUND" } }, { status: 404 })
      : Response.json({ source: hit, image_url: null });
    if (path.startsWith("/api/v1/knowledge/conversations?")) return Response.json({ items: [{ id: "conversation-a" }], has_more: false, next_cursor: null });
    if (path === "/api/v1/knowledge/conversations/conversation-a") return Response.json({ id: "conversation-a", messages: [completed] });
    throw new Error("Unexpected test path: " + path);
  });
  return { client: new RestartClient(fetcher), fetcher, submitted };
}

it("searches original saved values, preserves uncertainty and shows version-bound source positions", async () => {
  const user = userEvent.setup(); const s = server({ uncertain: true });
  render(<KnowledgeWorkbench client={s.client} />);
  await user.type(screen.getByLabelText("搜索资料"), "青松负责人");
  await user.click(screen.getByRole("button", { name: "搜索" }));
  await screen.findByText("识别不确定：可搜索、可定位原图，不用于问答。");
  expect(screen.getByText("工作表 台账 · A2:C2", { exact: false })).toBeInTheDocument();
  expect(screen.getByText("公式：=B2*2 · 只读文件保存值")).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "定位原文" }));
  await screen.findByText("版本：version-a");
  expect(JSON.parse(String(s.fetcher.mock.calls[0][1]?.body))).toMatchObject({ match_mode: "natural", selection: { mode: "authorized", document_ids: [] } });
});

it("rejects an empty explicit document selection without falling back to all documents", async () => {
  const user = userEvent.setup(); const s = server();
  render(<KnowledgeWorkbench client={s.client} />);
  await user.click(screen.getByLabelText("仅所选资料"));
  await user.type(screen.getByLabelText("向资料提问"), "谁负责？");
  await user.click(screen.getByRole("button", { name: "提交问题" }));
  expect(await screen.findByText("请先选择资料；限定为空时不会扩大到全部资料。")).toBeInTheDocument();
  expect(s.fetcher).not.toHaveBeenCalled();
});

it("sends selected documents only and retries an unconfirmed submission with identical key and body", async () => {
  const user = userEvent.setup(); const s = server({ loseFirst: true });
  render(<KnowledgeWorkbench client={s.client} />);
  await user.type(screen.getByLabelText("搜索资料"), "青松");
  await user.click(screen.getByRole("button", { name: "搜索" }));
  await user.click(await screen.findByLabelText("选择 原始台账"));
  await user.click(screen.getByLabelText("仅所选资料"));
  await user.type(screen.getByLabelText("向资料提问"), "青松负责人？");
  await user.click(screen.getByRole("button", { name: "提交问题" }));
  await screen.findByRole("button", { name: "重试原问答请求" });
  expect(screen.getByLabelText("向资料提问")).toBeDisabled();
  await user.click(screen.getByRole("button", { name: "重试原问答请求" }));
  await screen.findByText("回答完成");
  expect(s.submitted[0].headers).toEqual(s.submitted[1].headers);
  expect(s.submitted[0].body).toBe(s.submitted[1].body);
  expect(JSON.parse(String(s.submitted[0].body)).selection).toEqual({ mode: "documents", document_ids: ["doc-a"] });
});

it("clears results and answers when opening a revoked source fails", async () => {
  const user = userEvent.setup(); const s = server({ revoke: true }); const fail = vi.fn();
  render(<KnowledgeWorkbench client={s.client} permissionFailure={fail} />);
  await user.type(screen.getByLabelText("向资料提问"), "青松负责人？");
  await user.click(screen.getByRole("button", { name: "提交问题" }));
  await screen.findByText("原文记录林晓");
  await user.click(screen.getByRole("button", { name: "定位引用原文" }));
  await screen.findByText("资料已不可访问，旧结果已撤下。");
  expect(screen.queryByText("原文记录林晓")).not.toBeInTheDocument();
  expect(screen.queryByText("青松由林晓负责。")).not.toBeInTheDocument();
  expect(fail).toHaveBeenCalled();
});

it("revalidates the answer before copying and excludes revoked excerpts", async () => {
  const user = userEvent.setup(); const s = server({ revoke: true });
  const copy = vi.spyOn(navigator.clipboard, "writeText");
  render(<KnowledgeWorkbench client={s.client} />);
  await user.type(screen.getByLabelText("向资料提问"), "青松负责人？");
  await user.click(screen.getByRole("button", { name: "提交问题" }));
  await user.click(await screen.findByRole("button", { name: "核验并复制回答" }));
  await screen.findByText("已按当前权限复制可见回答。");
  expect(copy).toHaveBeenCalledWith("");
  expect(screen.queryByText("原文记录林晓")).not.toBeInTheDocument();
  expect(screen.getByText("来源已失权，直接原文已隐藏。")).toBeInTheDocument();
});

it("loads history through current projected reads", async () => {
  const user = userEvent.setup(); const s = server();
  render(<KnowledgeWorkbench client={s.client} />);
  await user.click(screen.getByRole("button", { name: "查看历史会话" }));
  await user.click(await screen.findByRole("button", { name: "打开会话 1" }));
  await screen.findByText("原文记录林晓");
  expect(s.fetcher).toHaveBeenCalledWith("/api/v1/knowledge/conversations/conversation-a", undefined);
});

it("discards late search content after the current access context fails", async () => {
  const user = userEvent.setup();
  let release!: (r: Response) => void;
  const client = new RestartClient(vi.fn(async (input: RequestInfo) => {
    if (String(input).endsWith("search")) return new Promise<Response>(resolve => { release = resolve; });
    return Response.json({ error: { code: "AUTHENTICATION_REQUIRED" } }, { status: 401 });
  }));
  render(<KnowledgeWorkbench client={client} />);
  await user.type(screen.getByLabelText("搜索资料"), "青松");
  await user.click(screen.getByRole("button", { name: "搜索" }));
  await act(async () => { await client.request("/api/v1/me").catch(() => {}); });
  await act(async () => { release(Response.json({ items: [hit], next_cursor: null })); });
  await waitFor(() => expect(screen.queryByText("青松 林晓 999")).not.toBeInTheDocument());
});
