import { beforeEach, expect, it, vi } from "vitest";

vi.mock("oidc-client-ts", () => ({
  UserManager: class {
    events = { addSilentRenewError: vi.fn() };
    getUser = vi.fn().mockResolvedValue(null);
  },
  WebStorageStateStore: class {},
}));

beforeEach(() => {
  vi.resetModules();
  vi.unstubAllEnvs();
  window.sessionStorage.clear();
  vi.stubEnv("VITE_AUTH_MODE", "dev");
  vi.stubEnv("VITE_DEV_SUBJECT", "fixture-admin");
});

it("uses the explicitly configured development subject", async () => {
  const fetchMock = vi.fn().mockResolvedValue(new Response(null, { status: 204 }));
  vi.stubGlobal("fetch", fetchMock);
  const auth = await import("./auth");
  await auth.authorizedFetch("/api/v1/me");
  const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
  expect(new Headers(init.headers).get("X-Dev-Subject")).toBe("fixture-admin");
});

it("ignores identity selectors left by the retired frontend", async () => {
  window.sessionStorage.setItem("rag.local-data-test.subject", "admin-subject");
  vi.stubEnv("VITE_FRONTEND_TEST_DATA", "true");
  const auth = await import("./auth");
  expect(auth.getDevSubject()).toBe("fixture-admin");
});

it("never sends developer identity headers in a production build", async () => {
  vi.stubEnv("DEV", false);
  const fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
  const auth = await import("./auth");
  await expect(auth.authorizedFetch("/api/v1/me")).rejects.toThrow("UNAUTHENTICATED");
  expect(fetchMock).not.toHaveBeenCalled();
});
