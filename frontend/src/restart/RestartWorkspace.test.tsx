import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";
import { RestartWorkspace } from "./RestartWorkspace";

vi.mock("./IdentityWorkbench", () => ({ IdentityWorkbench: () => <p>登录页面</p> }));

beforeEach(() => { window.history.replaceState({}, "", "/"); });

it("completes a real OIDC return through the account workbench", () => {
  window.history.replaceState({}, "", "/?code=local-test-code&state=local-test-state");
  render(<RestartWorkspace />);
  expect(screen.getByText("登录页面")).toBeInTheDocument();
  expect(screen.queryByRole("heading", { name: /让每一份知识/ })).not.toBeInTheDocument();
});

it("restores the account entrance after login and a full reload", () => {
  window.history.replaceState({}, "", "/?view=account");
  render(<RestartWorkspace />);
  expect(screen.getByText("登录页面")).toBeInTheDocument();
});

it("remembers account entry for OIDC return without making the public page require login", async () => {
  const user = userEvent.setup(); render(<RestartWorkspace />);
  await user.click(screen.getByRole("button", { name: "登录工作台" }));
  expect(window.location.search).toBe("?view=account");
  await user.click(screen.getByRole("button", { name: "公开资料" }));
  expect(window.location.search).toBe("");
  expect(screen.queryByText("登录页面")).not.toBeInTheDocument();
});

it("labels the explicit local demo and hides its notice from production builds", () => {
  vi.stubEnv("VITE_RESTART_DEMO", "true");
  vi.stubEnv("DEV", true);
  const view = render(<RestartWorkspace />);
  expect(screen.getByLabelText("本地测试说明")).toHaveTextContent("受控测试组件");
  view.unmount();
  vi.stubEnv("DEV", false);
  const production = render(<RestartWorkspace />);
  expect(screen.queryByLabelText("本地测试说明")).not.toBeInTheDocument();
  production.unmount();
  vi.unstubAllEnvs();
});

it("removes public metadata when an old content grant is denied after unlisting", async () => {
  const fetcher = vi.fn(async (path: RequestInfo | URL) => {
    if (String(path).endsWith("/sessions")) return Response.json({ session_id: "visitor" });
    if (String(path).endsWith("document-content-grants")) return Response.json({ content_url: "/api/v1/content/old", grant_id: "old", expires_at: "2026-10-19" });
    if (String(path).includes("/content/")) return Response.json({ error: { code: "RESOURCE_NOT_FOUND" } }, { status: 404 });
    return Response.json({ id: "doc", current_version_id: "version", title: "原公开标题", maintainer_id: "不可呈现的内部字段" });
  });
  const user = userEvent.setup(); render(<RestartWorkspace publicFetch={fetcher} />);
  await user.type(screen.getByLabelText("公开资料引用标识"), "doc");
  await user.click(screen.getByRole("button", { name: "读取公开资料信息" }));
  await screen.findByRole("heading", { name: "原公开标题" });
  expect(screen.queryByText("不可呈现的内部字段")).not.toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "下载公开原件" }));
  await screen.findByText("下载未完成，旧资料信息已撤下，请重新核对当前公开状态。");
  expect(screen.queryByRole("heading", { name: "原公开标题" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "下载公开原件" })).not.toBeInTheDocument();
});

it("freezes an uncertain public content request and retries its original target and key", async () => {
  const commands: RequestInit[] = [];
  const fetcher = vi.fn(async (path: RequestInfo | URL, init?: RequestInit) => {
    if (String(path).endsWith("/sessions")) return Response.json({ session_id: "visitor" });
    if (String(path).endsWith("document-content-grants")) {
      commands.push(init!);
      if (commands.length === 1) throw new TypeError("controlled lost grant response");
      return Response.json({ error: { code: "RESOURCE_NOT_FOUND" } }, { status: 404 });
    }
    return Response.json({ id: "doc", current_version_id: "original-version", title: "公开标题" });
  });
  const user = userEvent.setup(); render(<RestartWorkspace publicFetch={fetcher} />);
  await user.type(screen.getByLabelText("公开资料引用标识"), "doc");
  await user.click(screen.getByRole("button", { name: "读取公开资料信息" }));
  await user.click(await screen.findByRole("button", { name: "下载公开原件" }));
  await screen.findByText("读取授权结果尚未确认，请重试原请求。");
  expect(screen.getByRole("button", { name: "客户注册" })).toBeDisabled();
  expect(screen.getByLabelText("公开资料引用标识")).toBeDisabled();
  expect(screen.getByRole("button", { name: "读取公开资料信息" })).toBeDisabled();
  await user.click(screen.getByRole("button", { name: "重试原请求" }));
  await screen.findByText("下载未完成，旧资料信息已撤下，请重新核对当前公开状态。");
  expect(commands[1]).toEqual(commands[0]);
});

it("opens public metadata without logging in and uses visitor cookie credentials", async () => {
  const calls: { path: string; init?: RequestInit }[] = [];
  const fetcher = vi.fn(async (path: RequestInfo | URL, init?: RequestInit) => {
    calls.push({ path: String(path), init });
    return Response.json(String(path).endsWith("/sessions") ? { session_id: "random" } : { title: "访客资料" });
  });
  const user = userEvent.setup();
  render(<RestartWorkspace publicFetch={fetcher} />);
  await user.type(screen.getByLabelText("公开资料引用标识"), "public");
  await user.click(screen.getByRole("button", { name: "读取公开资料信息" }));
  await screen.findByRole("heading", { name: "访客资料" });
  expect(calls.map(c => c.path)).toEqual(["/api/v1/public/sessions", "/api/v1/public/documents/public"]);
  expect(calls.every(c => c.init?.credentials === "include")).toBe(true);
  expect(screen.queryByText("登录页面")).not.toBeInTheDocument();
});

it("registration retries same credentials and key after a server result is unknown", async () => {
  const mutations: RequestInit[] = [];
  const fetcher = vi.fn(async (path: RequestInfo | URL, init?: RequestInit) => {
    if (String(path).endsWith("/sessions")) return Response.json({ session_id: "random" });
    mutations.push(init!);
    if (mutations.length === 1) return Response.json({ error: { code: "INTERNAL_ERROR" } }, { status: 500 });
    return Response.json({ state: "applied", status_url: "/api/v1/customer-registrations/original" });
  });
  const user = userEvent.setup();
  render(<RestartWorkspace publicFetch={fetcher} />);
  await user.click(screen.getByRole("button", { name: "客户注册" }));
  await user.type(screen.getByLabelText("注册用户名"), "customer");
  await user.type(screen.getByLabelText("注册密码"), "test-only-value");
  await user.click(screen.getByRole("button", { name: "注册客户账号" }));
  await screen.findByRole("button", { name: "重试原请求" });
  expect(screen.getByLabelText("注册用户名")).toBeDisabled();
  await user.click(screen.getByRole("button", { name: "重试原请求" }));
  await screen.findByText("注册完成，请使用独立用户名登录；单位归属须另行申请审核。");
  expect(mutations[1].body).toBe(mutations[0].body);
  expect(mutations[1].headers).toEqual(mutations[0].headers);
  expect(screen.queryByText("test-only-value")).not.toBeInTheDocument();
});

it("renews an expired visitor session for public metadata reads", async () => {
  let sessions = 0;
  let reads = 0;
  const fetcher = vi.fn(async (path: RequestInfo | URL) => {
    if (String(path).endsWith("/sessions")) { sessions += 1; return Response.json({ session_id: `session-${sessions}` }); }
    reads += 1;
    return reads === 1 ? Response.json({ error: { code: "VISITOR_SESSION_REQUIRED" } }, { status: 401 }) : Response.json({ title: "恢复后的公开资料" });
  });
  const user = userEvent.setup();
  render(<RestartWorkspace publicFetch={fetcher} />);
  await user.type(screen.getByLabelText("公开资料引用标识"), "public");
  await user.click(screen.getByRole("button", { name: "读取公开资料信息" }));
  await screen.findByRole("heading", { name: "恢复后的公开资料" });
  expect(sessions).toBe(2);
  expect(reads).toBe(2);
});

it("keeps an unconfirmed registration locked when its original visitor session expires", async () => {
  let sessions = 0;
  const mutations: RequestInit[] = [];
  const fetcher = vi.fn(async (path: RequestInfo | URL, init?: RequestInit) => {
    if (String(path).endsWith("/sessions")) { sessions += 1; return Response.json({ session_id: "original" }); }
    mutations.push(init!);
    if (mutations.length === 1) throw new TypeError("response lost");
    return Response.json({ error: { code: "VISITOR_SESSION_REQUIRED" } }, { status: 401 });
  });
  const user = userEvent.setup();
  render(<RestartWorkspace publicFetch={fetcher} />);
  await user.click(screen.getByRole("button", { name: "客户注册" }));
  await user.type(screen.getByLabelText("注册用户名"), "customer");
  await user.type(screen.getByLabelText("注册密码"), "test-only-value");
  await user.click(screen.getByRole("button", { name: "注册客户账号" }));
  await user.click(await screen.findByRole("button", { name: "重试原请求" }));
  await screen.findByText("原访客会话已失效，注册结果仍未确认，请联系系统管理员核对原注册操作。");
  expect(screen.getByLabelText("注册用户名")).toBeDisabled();
  expect(screen.getByRole("button", { name: "客户注册" })).toBeDisabled();
  expect(mutations[1].headers).toEqual(mutations[0].headers);
  expect(sessions).toBe(1);
});
