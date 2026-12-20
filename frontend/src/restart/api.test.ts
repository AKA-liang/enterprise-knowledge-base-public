import { describe, expect, it, vi } from "vitest";
import { newCommand, RestartApiError, RestartClient } from "./api";

vi.mock("../api/auth", () => ({ authorizedFetch: vi.fn() }));

describe("restart command recovery", () => {
  it("keeps read failures definite and treats a recovery gate as an access failure", async () => {
    const fetcher = vi.fn().mockResolvedValueOnce(Response.json({ error: { code: "DEPENDENCY_UNAVAILABLE" } }, { status: 503 }))
      .mockResolvedValueOnce(Response.json({ error: { code: "RESTORE_ISOLATED" } }, { status: 503 }));
    const client = new RestartClient(fetcher); const denied = vi.fn(); client.subscribeContextFailure(denied);
    await expect(client.request("/api/v1/me")).rejects.toMatchObject({ unconfirmed: false });
    await expect(client.command(newCommand("POST", "/api/v1/x", {}))).rejects.toMatchObject({ code: "RESTORE_ISOLATED", unconfirmed: false });
    expect(denied).toHaveBeenCalledTimes(1);
  });

  it("rejects late metadata and bytes after another entry loses access", async () => {
    let metadata!: (value: Response) => void; let bytes!: (value: Response) => void;
    const client = new RestartClient(vi.fn(async (path: RequestInfo) => {
      if (String(path).endsWith("metadata")) return new Promise<Response>(resolve => { metadata = resolve; });
      if (String(path).endsWith("bytes")) return new Promise<Response>(resolve => { bytes = resolve; });
      return Response.json({ error: { code: "ACTION_FORBIDDEN" } }, { status: 403 });
    }));
    const denied = vi.fn(); client.subscribeContextFailure(denied);
    const oldMetadata = client.request("/metadata"); const oldBytes = client.original("/bytes");
    await expect(client.request("/denied")).rejects.toMatchObject({ code: "ACTION_FORBIDDEN" });
    metadata(Response.json({ title: "old private title" })); bytes(new Response("old private bytes"));
    await expect(oldMetadata).rejects.toMatchObject({ code: "ACCESS_CONTEXT_CHANGED" });
    await expect(oldBytes).rejects.toMatchObject({ code: "ACCESS_CONTEXT_CHANGED" });
    expect(denied).toHaveBeenCalledTimes(1);
  });

  it("normalizes an expired original read and builds scope queries from generated types", async () => {
    const denied = vi.fn();
    const client = new RestartClient(vi.fn().mockRejectedValue(new Error("UNAUTHENTICATED")));
    client.subscribeContextFailure(denied);
    await expect(client.original("/content")).rejects.toMatchObject({ code: "AUTHENTICATION_REQUIRED", unconfirmed: false });
    expect(denied).toHaveBeenCalledTimes(1);
    const fetcher = vi.fn<typeof fetch>(async () => Response.json({ items: [], has_more: false, next_cursor: null }));
    const scoped = new RestartClient(fetcher);
    const scope = { key: "department:one", kind: "department" as const, department_id: "one", label: "部门" };
    await scoped.documents(scope); await scoped.approvals("actionable", scope);
    expect(fetcher.mock.calls.every(([path]) => String(path).includes("work_scope=department&department_id=one"))).toBe(true);
  });
  it("keeps the original key, payload and precondition when confirming a lost response", async () => {
    const fetcher = vi.fn()
      .mockRejectedValueOnce(new TypeError("network failure"))
      .mockResolvedValueOnce(new Response(JSON.stringify({ operation_id: "op", state: "applied" })));
    const client = new RestartClient(fetcher);
    const command = newCommand("PATCH", "/api/v1/admin/accounts/account", { phone: null }, 7);
    await expect(client.command(command)).rejects.toMatchObject({ unconfirmed: true });
    await expect(client.command(command)).resolves.toMatchObject({ operation_id: "op" });
    const first = fetcher.mock.calls[0][1] as RequestInit;
    const second = fetcher.mock.calls[1][1] as RequestInit;
    expect(second).toEqual(first);
    expect(new Headers(second.headers).get("If-Match")).toBe('"v7"');
    expect(new Headers(second.headers).get("Idempotency-Key")).toBe(command.key);
  });

  it("does not turn a known expired session or ETag rejection into an unknown result", async () => {
    const expired = new RestartClient(vi.fn().mockRejectedValue(new Error("UNAUTHENTICATED")));
    await expect(expired.command(newCommand("POST", "/x", {}))).rejects.toMatchObject({
      code: "AUTHENTICATION_REQUIRED", unconfirmed: false,
    });
    const stale = new RestartClient(vi.fn().mockResolvedValue(new Response(JSON.stringify({
      error: { code: "ETAG_MISMATCH", details: {} },
    }), { status: 409 })));
    await expect(stale.command(newCommand("PATCH", "/x", {}, 1))).rejects.toMatchObject({
      code: "ETAG_MISMATCH", unconfirmed: false,
    });
  });

  it("preserves a known server operation when identity provisioning was rejected", async () => {
    const client = new RestartClient(vi.fn().mockResolvedValue(new Response(JSON.stringify({
      error: { code: "DEPENDENCY_UNAVAILABLE", details: { operation_id: "original" } },
    }), { status: 503 })));
    await expect(client.command(newCommand("POST", "/x", {}))).rejects.toEqual(
      new RestartApiError("DEPENDENCY_UNAVAILABLE", false, "original"),
    );
  });
  it("preserves original bytes and the Unicode source filename for a controlled download", async () => {
    const bytes = new Uint8Array([0, 255, 17, 42]);
    const client = new RestartClient(vi.fn().mockResolvedValue(new Response(bytes, {
      headers: { "Content-Type": "application/octet-stream", "Content-Disposition": "attachment; filename*=UTF-8''" + encodeURIComponent("扫描原件.xlsx") },
    })));
    const result = await client.original("/api/v1/content/current-grant");
    expect(result.filename).toBe("扫描原件.xlsx");
    expect(new Uint8Array(await result.blob.arrayBuffer())).toEqual(bytes);
  });
});
