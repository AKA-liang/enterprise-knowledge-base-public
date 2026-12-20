import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { RestartClient } from "./api";
import { WebWorkbench } from "./WebWorkbench";

const result = { id: "web-result", source_kind: "web" as const, title: "合成网络资料", url: "https://example.org/page", snippet: "这是搜索摘要", retrieved_at: "2026-10-20T10:00:00Z" };
const search = { id: "search", operation_id: "op", status: "completed", safe_error: null, query: "主动词", results: [result] };
const capture = { id: "capture", operation_id: "save-op", status: "intake_pending", safe_error: null, document_id: "doc", candidate_id: "candidate", source_url: result.url, saved_at: "2026-10-20T10:01:00Z" };

it("keeps search explicit and requires retention confirmation before saving the full body", async () => {
  const calls: { path: string; body: unknown }[] = [];
  const fetcher = vi.fn(async (path: RequestInfo, init?: RequestInit) => {
    calls.push({ path: String(path), body: init?.body ? JSON.parse(String(init.body)) : null });
    return Response.json(String(path).endsWith("web-searches") ? search : capture, { status: 201 });
  });
  render(<WebWorkbench client={new RestartClient(fetcher)} />);
  expect(fetcher).not.toHaveBeenCalled();
  const user = userEvent.setup(); await user.type(screen.getByLabelText("本次联网检索词"), "主动词");
  await user.click(screen.getByRole("button", { name: "检索网络" }));
  const save = await screen.findByRole("button", { name: "保存完整正文到个人库" });
  expect(save).toBeDisabled(); expect(screen.getByText("这是搜索摘要")).toBeInTheDocument();
  await user.click(screen.getByLabelText("我有权获取并获准留存所选网页正文"));
  await user.click(save);
  await screen.findByText("完整正文已提交安全扫描和解析，处理就绪后才可搜索使用。");
  expect(calls).toEqual([{ path: "/api/v1/knowledge/web-searches", body: { question: "主动词" } },
    { path: "/api/v1/knowledge/web-results/web-result/captures", body: { retention_confirmed: true, initial_processing_policy: false } }]);
});

it("retries the exact lost search request and keeps its inputs frozen", async () => {
  const requests: RequestInit[] = [];
  const fetcher = vi.fn(async (_path: RequestInfo, init?: RequestInit) => { requests.push(init!); if (requests.length === 1) throw new TypeError("lost response"); return Response.json(search); });
  render(<WebWorkbench client={new RestartClient(fetcher)} />);
  const user = userEvent.setup(); await user.type(screen.getByLabelText("本次联网检索词"), "主动词");
  await user.click(screen.getByRole("button", { name: "检索网络" }));
  await screen.findByRole("button", { name: "重试原联网请求" });
  expect(screen.getByLabelText("本次联网检索词")).toBeDisabled();
  await user.click(screen.getByRole("button", { name: "重试原联网请求" }));
  await screen.findByText("网络来源 · 合成网络资料");
  expect(requests[0].body).toEqual(requests[1].body);
  expect(new Headers(requests[0].headers).get("Idempotency-Key")).toBe(new Headers(requests[1].headers).get("Idempotency-Key"));
});

it("does not present an incomplete or disallowed body as a saved document", async () => {
  const fetcher = vi.fn(async () => Response.json({ ...capture, status: "failed", document_id: null, candidate_id: null, safe_error: "WEB_BODY_UNVERIFIED" }));
  render(<WebWorkbench client={new RestartClient(fetcher)} extraResults={[result]} />);
  const user = userEvent.setup(); await user.click(screen.getByLabelText("我有权获取并获准留存所选网页正文"));
  await user.click(screen.getByRole("button", { name: "保存完整正文到个人库" }));
  await screen.findByText("无法核验完整正文，未保存搜索摘要。");
  expect(screen.queryByRole("button", { name: "读取保存处理状态" })).not.toBeInTheDocument();
});

it("withdraws old web results when the current identity fails", async () => {
  const fetcher = vi.fn(async () => Response.json({ error: { code: "AUTHENTICATION_REQUIRED", message: "expired", details: {} } }, { status: 401 }));
  const failed = vi.fn(); render(<WebWorkbench client={new RestartClient(fetcher)} permissionFailure={failed} />);
  const user = userEvent.setup(); await user.type(screen.getByLabelText("本次联网检索词"), "主动词");
  await user.click(screen.getByRole("button", { name: "检索网络" }));
  await waitFor(() => expect(failed).toHaveBeenCalled());
  expect(screen.queryByText("网络来源 · 合成网络资料")).not.toBeInTheDocument();
});
