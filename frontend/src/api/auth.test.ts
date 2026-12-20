import { beforeEach, describe, expect, it, vi } from "vitest";

const oidc = vi.hoisted(() => ({
  settings: undefined as Record<string, unknown> | undefined,
  getUser: vi.fn(),
  signinRedirect: vi.fn(),
  signinSilent: vi.fn(),
  signinSilentCallback: vi.fn(),
  signinRedirectCallback: vi.fn(),
  signoutRedirectCallback: vi.fn(),
  signoutRedirect: vi.fn(),
  removeUser: vi.fn(),
  clearStaleState: vi.fn(),
  startSilentRenew: vi.fn(),
  stopSilentRenew: vi.fn(),
  silentRenewErrorHandler: undefined as ((error: Error) => void) | undefined,
}));

vi.mock("oidc-client-ts", () => ({
  UserManager: class {
    constructor(settings: Record<string, unknown>) {
      oidc.settings = settings;
    }
    getUser = oidc.getUser;
    signinRedirect = oidc.signinRedirect;
    signinSilent = oidc.signinSilent;
    signinSilentCallback = oidc.signinSilentCallback;
    signinRedirectCallback = oidc.signinRedirectCallback;
    signoutRedirectCallback = oidc.signoutRedirectCallback;
    signoutRedirect = oidc.signoutRedirect;
    removeUser = oidc.removeUser;
    clearStaleState = oidc.clearStaleState;
    startSilentRenew = oidc.startSilentRenew;
    stopSilentRenew = oidc.stopSilentRenew;
    events = {
      addSilentRenewError: (handler: (error: Error) => void) => {
        oidc.silentRenewErrorHandler = handler;
      },
    };
  },
  WebStorageStateStore: class {},
}));

import {
  authorizedFetch,
  completeLogout,
  ensureSession,
  isLogoutCallbackPath,
  isSilentRenewCallbackPath,
  reauthenticate,
  safeReturnPath,
  shouldEnableAutomaticSilentRenew,
  signOut,
} from "./auth";

beforeEach(() => {
  vi.clearAllMocks();
  window.history.replaceState({}, "", "/");
  window.sessionStorage.clear();
});

describe("T-AUTH-001 OIDC 会话", () => {
  it("使用授权码加 PKCE 和静默续期配置", () => {
    expect(oidc.settings).toMatchObject({
      response_type: "code",
      automaticSilentRenew: true,
      validateSubOnSilentRenew: true,
      accessTokenExpiringNotificationTimeInSeconds: 60,
      silent_redirect_uri: `${window.location.origin}/silent-renew.html`,
      post_logout_redirect_uri: `${window.location.origin}/logout-callback.html`,
    });
  });

  it("未显式传入 OIDC 构建变量时不回落到历史 localhost 身份地址", () => {
    expect(oidc.settings?.authority).not.toBe("http://localhost:8080/realms/rag");
  });

  it("静默续期回调页不应启动第二个自动续期器", () => {
    expect(isSilentRenewCallbackPath("/silent-renew.html")).toBe(true);
    expect(isSilentRenewCallbackPath("/")).toBe(false);
    expect(isLogoutCallbackPath("/logout-callback.html")).toBe(true);
    expect(isLogoutCallbackPath("/")).toBe(false);
    expect(shouldEnableAutomaticSilentRenew("/silent-renew.html")).toBe(false);
    expect(shouldEnableAutomaticSilentRenew("/logout-callback.html")).toBe(false);
    expect(shouldEnableAutomaticSilentRenew("/")).toBe(true);
  });

  it("没有有效会话时跳转到身份提供方登录", async () => {
    oidc.getUser.mockResolvedValue(null);

    await ensureSession();

    expect(oidc.signinRedirect).toHaveBeenCalledTimes(1);
    expect(oidc.signinRedirect).toHaveBeenCalledWith({ redirectMethod: "replace" });
  });

  it("接收授权回调后恢复有效会话", async () => {
    window.history.replaceState({}, "", "/?code=authorization-code&state=state-value");
    oidc.signinRedirectCallback.mockResolvedValue(undefined);
    oidc.getUser.mockResolvedValue({ expired: false, access_token: "access-token" });
    const replaceState = vi.spyOn(window.history, "replaceState");

    await ensureSession();

    expect(oidc.signinRedirectCallback).toHaveBeenCalledTimes(1);
    expect(oidc.signinRedirectCallback).toHaveBeenCalledWith(
      `${window.location.origin}/?code=authorization-code&state=state-value`,
    );
    expect(replaceState).toHaveBeenCalledWith({}, document.title, "/");
    expect(oidc.signinRedirect).not.toHaveBeenCalled();
  });

  it("交换令牌前先从浏览器历史清除一次性回调参数", async () => {
    window.history.replaceState({}, "", "/?code=one-time&state=state&session_state=session&iss=issuer");
    oidc.signinRedirectCallback.mockImplementation(async () => {
      expect(window.location.search).toBe("");
    });
    oidc.getUser.mockResolvedValue({ expired: false, access_token: "access-token" });

    await ensureSession();

    expect(window.location.search).toBe("");
  });

  it("登录往返只恢复同源根路径上的合法视图", async () => {
    expect(safeReturnPath(`${window.location.origin}/?view=knowledge`)).toBe("/?view=knowledge");
    expect(safeReturnPath("https://example.com/?view=knowledge")).toBe("/");
    expect(safeReturnPath(`${window.location.origin}/admin?view=knowledge`)).toBe("/");
    expect(safeReturnPath(`${window.location.origin}/?view=knowledge&next=evil`)).toBe("/");

    window.history.replaceState({}, "", "/?view=knowledge");
    oidc.getUser.mockResolvedValueOnce(null);
    await ensureSession();

    window.history.replaceState({}, "", "/?code=authorization-code&state=state-value");
    oidc.signinRedirectCallback.mockResolvedValue(undefined);
    oidc.getUser.mockResolvedValue({ expired: false, access_token: "access-token" });
    await ensureSession();

    expect(`${window.location.pathname}${window.location.search}`).toBe("/?view=knowledge");
  });

  it("回退到已消费回调时有效会话继续使用且不重新登录", async () => {
    window.history.replaceState({}, "", "/?code=used&state=used-state");
    oidc.signinRedirectCallback.mockRejectedValue(new Error("No matching state"));
    oidc.getUser.mockResolvedValue({ expired: false, access_token: "access-token" });

    await ensureSession();

    expect(oidc.signinRedirect).not.toHaveBeenCalled();
    expect(window.location.search).toBe("");
  });

  it("回退到已消费回调且无会话时清理状态并强制全新登录", async () => {
    window.history.replaceState({}, "", "/?code=used&state=used-state");
    oidc.signinRedirectCallback.mockRejectedValue(new Error("No matching state"));
    oidc.getUser.mockResolvedValue(null);

    await ensureSession();

    expect(oidc.removeUser).toHaveBeenCalledTimes(1);
    expect(oidc.clearStaleState).toHaveBeenCalledTimes(1);
    expect(oidc.signinRedirect).toHaveBeenCalledWith({ prompt: "login", redirectMethod: "replace" });
  });

  it("为 API 请求附加当前会话令牌和 JSON 内容类型", async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(null, { status: 204 }));
    vi.stubGlobal("fetch", fetchMock);
    oidc.getUser.mockResolvedValue({ expired: false, access_token: "access-token" });

    await authorizedFetch("/api/v1/admin/users", { method: "POST", body: "{}" });

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    const headers = new Headers(init.headers);
    expect(headers.get("Authorization")).toBe("Bearer access-token");
    expect(headers.get("Content-Type")).toBe("application/json");
  });

  it("令牌过期时拒绝发送受保护请求", async () => {
    oidc.getUser.mockResolvedValue({ expired: true, access_token: "expired-token" });

    await expect(authorizedFetch("/api/v1/me")).rejects.toThrow("UNAUTHENTICATED");
  });

  it("过期会话优先尝试静默续期，续期失败后才跳转登录", async () => {
    oidc.getUser.mockResolvedValue({ expired: true, access_token: "expired-token" });
    oidc.signinSilent.mockResolvedValue({ expired: false, access_token: "renewed-token" });

    await ensureSession();

    expect(oidc.signinSilent).toHaveBeenCalledTimes(1);
    expect(oidc.signinRedirect).not.toHaveBeenCalled();
  });

  it("身份提供方会话失效导致静默续期失败时重新登录", async () => {
    oidc.signinRedirect.mockResolvedValue(undefined);

    oidc.silentRenewErrorHandler?.(new Error("login_required"));

    await vi.waitFor(() => expect(oidc.signinRedirect).toHaveBeenCalledTimes(1));
  });

  it("静默续期失败时回退到身份提供方登录", async () => {
    oidc.getUser.mockResolvedValue({ expired: true, access_token: "expired-token" });
    oidc.signinSilent.mockRejectedValue(new Error("session_expired"));

    await ensureSession();

    expect(oidc.signinRedirect).toHaveBeenCalledTimes(1);
  });

  it("退出时调用身份提供方的退出流程", async () => {
    await signOut();

    expect(oidc.stopSilentRenew).toHaveBeenCalledTimes(1);
    expect(oidc.signoutRedirect).toHaveBeenCalledTimes(1);
    expect(oidc.signoutRedirect).toHaveBeenCalledWith({
      post_logout_redirect_uri: `${window.location.origin}/logout-callback.html`,
      redirectMethod: "replace",
    });
  });

  it("令牌失效后的重新登录保留当前视图并清理本地状态", async () => {
    window.history.replaceState({}, "", "/?view=audit");

    await reauthenticate();

    expect(oidc.stopSilentRenew).toHaveBeenCalledTimes(1);
    expect(oidc.removeUser).toHaveBeenCalledTimes(1);
    expect(oidc.clearStaleState).toHaveBeenCalledTimes(1);
    expect(oidc.signinRedirect).toHaveBeenCalledWith({ prompt: "login", redirectMethod: "replace" });
  });

  it("退出跳转失败时恢复静默续期", async () => {
    oidc.signoutRedirect.mockRejectedValueOnce(new Error("logout_failed"));

    await expect(signOut()).rejects.toThrow("logout_failed");

    expect(oidc.stopSilentRenew).toHaveBeenCalledTimes(1);
    expect(oidc.startSilentRenew).toHaveBeenCalledTimes(1);
  });

  it("退出回调清理本地状态并替换进入全新登录页", async () => {
    await completeLogout();

    expect(oidc.signoutRedirectCallback).toHaveBeenCalledTimes(1);
    expect(oidc.removeUser).toHaveBeenCalledTimes(1);
    expect(oidc.clearStaleState).toHaveBeenCalledTimes(1);
    expect(oidc.signinRedirect).toHaveBeenCalledWith({
      prompt: "login",
      redirectMethod: "replace",
    });
  });

  it("退出回调状态缺失时仍完成本地清理并重新登录", async () => {
    const warning = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    oidc.signoutRedirectCallback.mockRejectedValueOnce(new Error("No matching state"));

    await completeLogout();

    expect(warning).toHaveBeenCalledWith(
      "OIDC logout callback state was unavailable; continuing local cleanup.",
    );
    expect(oidc.removeUser).toHaveBeenCalledTimes(1);
    expect(oidc.clearStaleState).toHaveBeenCalledTimes(1);
    expect(oidc.signinRedirect).toHaveBeenCalledWith({
      prompt: "login",
      redirectMethod: "replace",
    });
    warning.mockRestore();
  });

  it("退出回调的新登录跳转失败时向静态页面返回错误", async () => {
    oidc.signinRedirect.mockRejectedValueOnce(new Error("identity_unavailable"));

    await expect(completeLogout()).rejects.toThrow("identity_unavailable");

    expect(oidc.removeUser).toHaveBeenCalledTimes(1);
    expect(oidc.clearStaleState).toHaveBeenCalledTimes(1);
  });
});
