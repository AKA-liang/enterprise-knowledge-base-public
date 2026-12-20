import { authorizedFetch } from "../api/auth";
import { getRandomUUID } from "../api/oidcCryptoFallback";
import type { components } from "./schema";

export type Account = components["schemas"]["AccountView"];
export type Department = components["schemas"]["DepartmentView"];
export type Me = components["schemas"]["MeView"];
export type WorkScope = components["schemas"]["WorkScopeView"];
export type PublicDocument = components["schemas"]["PublicDocumentView"];
export type Operation = components["schemas"]["OperationView"];
export type CommandResult = components["schemas"]["CommandResult"];
export type RoleInput = components["schemas"]["RoleInput"];
export type CustomerUnit = components["schemas"]["CustomerUnitView"];
export type MembershipRequest = components["schemas"]["MembershipRequestView"];
export type DocumentInfo = components["schemas"]["DocumentView"];
export type VersionInfo = components["schemas"]["VersionView"];
export type ReviewNotice = components["schemas"]["ReviewNoticeView"];
export type DomainResult = CommandResult | components["schemas"]["CustomerCommandResult"] | components["schemas"]["DocumentCommandResult"];
export type FileResult = components["schemas"]["FileCommandResult"];
export type Candidate = components["schemas"]["CandidateView"];
export type Upload = components["schemas"]["UploadView"];
export type ContentAccess = components["schemas"]["ContentGrantView"];
export type Approval = components["schemas"]["ApprovalView"];
export type ScopeBatch = components["schemas"]["ScopeBatchView"];
export type PublicationResult = components["schemas"]["ApprovalCommandResult"] | components["schemas"]["ScopeBatchCommandResult"];
export type AuditResult = components["schemas"]["AuditCommandResult"];
export type LogPage = components["schemas"]["LogPage"];
export type SecurityPage = components["schemas"]["SecurityPage"];
export type Retention = components["schemas"]["RetentionView"];
export type SecurityGrant = components["schemas"]["SecurityGrantView"];
export type PurgeResult = components["schemas"]["PurgeView"];
export type PurgeCommandResult = components["schemas"]["PurgeCommandResult"];
export type IsolationPlan = components["schemas"]["IsolationView"];
export type Handover = components["schemas"]["HandoverView"];
export type ManagedBackup = components["schemas"]["BackupView"];
export type RecoveryRun = components["schemas"]["RecoveryView"];
export type SearchPage = components["schemas"]["SearchPage"];
export type SearchHit = components["schemas"]["SearchHit"];
export type SourcePreview = components["schemas"]["SourcePreview"];
export type SourceAnchor = components["schemas"]["SourceAnchor"];
export type ChatRun = components["schemas"]["ChatRunView"];
export type Conversation = components["schemas"]["ConversationRef"];
export type WebResult = components["schemas"]["WebResultView"];
export type WebSearch = components["schemas"]["WebSearchView"];
export type WebCapture = components["schemas"]["WebCaptureView"];
export type AgentConnection = components["schemas"]["AgentConnection"];
export type AgentTask = components["schemas"]["AgentTaskView"];
export type BusinessRecord = components["schemas"]["RecordView"];
export type BusinessPage = components["schemas"]["RecordPage"];
export type BusinessObject = components["schemas"]["BusinessObjectView"];
export type BusinessType = components["schemas"]["BusinessTypeView"];
export type CustomerFields = components["schemas"]["CustomerFieldsView"];
export type SourceConnection = components["schemas"]["SourceConnectionView"];
export type SourceSync = components["schemas"]["SyncRunView"];
export const recoveryErrors: Record<string, string> = {
  RESTORE_ISOLATED: "恢复验证尚未完成，业务访问已封锁。请由运维完成事实重放与当前身份核验。",
  CONTROL_REPLAY_REQUIRED: "当前事实尚未追平，业务访问已封锁。请由运维核对独立事实账本。",
  CONTROL_FACTS_UNAVAILABLE: "独立事实账本暂不可验证，业务访问已封锁。请联系运维。",
};
export interface Command {
  method: "POST" | "PATCH" | "PUT";
  path: string;
  body: unknown;
  revision?: number;
  key: string;
}

export class RestartApiError extends Error {
  constructor(public code: string, public unconfirmed = false, public operationId?: string) {
    super(code);
  }
}

export function isContextFailure(caught: unknown): caught is RestartApiError {
  return caught instanceof RestartApiError && (Boolean(recoveryErrors[caught.code]) || [
    "AUTHENTICATION_REQUIRED", "ACCESS_CONTEXT_CHANGED", "ACTION_FORBIDDEN",
    "RESOURCE_NOT_FOUND", "SECURITY_LOG_VIEW_REQUIRED",
  ].includes(caught.code));
}

export function scopeQuery(scope?: WorkScope) {
  if (!scope || scope.kind === "all") return "";
  const query = new URLSearchParams({ work_scope: scope.kind });
  if (scope.department_id) query.set("department_id", scope.department_id);
  return query.toString();
}

export function newCommand(method: Command["method"], path: string, body: unknown, revision?: number): Command {
  return { method, path, body, revision, key: getRandomUUID() };
}

export function originalFilename(header: string | null) {
  const encoded = header?.match(/filename\*=UTF-8''([^;]+)/i)?.[1];
  try { return encoded ? decodeURIComponent(encoded) : "original"; }
  catch { return "original"; }
}

export class RestartClient {
  private contextEpoch = 0;
  private listeners = new Set<(error: RestartApiError) => void>();
  constructor(private fetcher: typeof authorizedFetch = authorizedFetch) {}

  subscribeContextFailure(listener: (error: RestartApiError) => void) {
    this.listeners.add(listener);
    return () => { this.listeners.delete(listener); };
  }

  private reject(error: RestartApiError, started: number): never {
    if (isContextFailure(error) && started === this.contextEpoch) {
      this.contextEpoch += 1;
      this.listeners.forEach(listener => listener(error));
    }
    throw error;
  }

  private assertCurrent(started: number) {
    if (started !== this.contextEpoch) throw new RestartApiError("ACCESS_CONTEXT_CHANGED");
  }

  async request<T>(path: string, init?: RequestInit): Promise<T> {
    const started = this.contextEpoch;
    const mutating = Boolean(init?.method && init.method !== "GET" && init.method !== "HEAD");
    let response: Response;
    try {
      response = await this.fetcher(path, init);
    } catch (caught) {
      if (caught instanceof Error && caught.message === "UNAUTHENTICATED") {
        this.reject(new RestartApiError("AUTHENTICATION_REQUIRED"), started);
      }
      throw new RestartApiError("CONNECTION_FAILED", mutating);
    }
    const body = await response.json().catch(() => null);
    if (!response.ok) {
      const operationId = body?.error?.details?.operation_id;
      const code = body?.error?.code ?? "REQUEST_FAILED";
      const error = new RestartApiError(code, mutating && response.status >= 500 && !operationId, operationId);
      if (isContextFailure(error)) error.unconfirmed = false;
      this.reject(error, started);
    }
    this.assertCurrent(started);
    if (body === null) throw new RestartApiError("INVALID_RESPONSE", mutating);
    return body as T;
  }

  me() { return this.request<Me>("/api/v1/me"); }
  documents(scope?: WorkScope) {
    const query = scopeQuery(scope);
    return this.page<DocumentInfo>(`/api/v1/documents${query ? `?${query}` : ""}`);
  }
  approvals(mode: "actionable" | "submitted", scope?: WorkScope) {
    const query = scopeQuery(scope);
    return this.page<Approval>(`/api/v1/approval-requests?mode=${mode}${query ? `&${query}` : ""}`);
  }
  purgeCommand(command: Command) { return this.request<PurgeCommandResult>(command.path, {
    method: command.method, body: JSON.stringify(command.body), headers: { "Content-Type": "application/json", "Idempotency-Key": command.key, ...(command.revision === undefined ? {} : { "If-Match": `"v${command.revision}"` }) },
  }); }
  fileCommand(command: Command) { return this.request<FileResult>(command.path, {
    method: command.method, body: JSON.stringify(command.body), headers: { "Content-Type": "application/json", "Idempotency-Key": command.key, ...(command.revision === undefined ? {} : { "If-Match": `"v${command.revision}"` }) },
  }); }
  part(uploadId: string, number: number, bytes: ArrayBuffer, sha256: string, key: string) {
    return this.request<FileResult>(`/api/v1/uploads/${uploadId}/parts/${number}`, { method: "PUT", body: bytes, headers: { "Content-Type": "application/octet-stream", "X-Content-SHA256": sha256, "Idempotency-Key": key } });
  }
  async original(path: string) {
    const started = this.contextEpoch;
    let response: Response;
    try { response = await this.fetcher(path); }
    catch (caught) {
      this.reject(new RestartApiError(caught instanceof Error && caught.message === "UNAUTHENTICATED" ? "AUTHENTICATION_REQUIRED" : "CONNECTION_FAILED"), started);
    }
    if (!response.ok) {
      const body = await response.json().catch(() => null);
      this.reject(new RestartApiError(body?.error?.code ?? "REQUEST_FAILED"), started);
    }
    const blob = await response.blob();
    this.assertCurrent(started);
    return { blob, filename: originalFilename(response.headers.get("Content-Disposition")) };
  }
  operation(id: string) { return this.request<Operation>(`/api/v1/operations/${encodeURIComponent(id)}`); }
  account(id: string) { return this.request<Account>(`/api/v1/admin/accounts/${encodeURIComponent(id)}`); }

  async list<T>(collection: "accounts" | "departments" | "customer-units" | "customer-membership-requests"): Promise<T[]> {
    const items: T[] = [];
    let cursor: string | null | undefined;
    do {
      const page = await this.request<{ items: T[]; next_cursor: string | null; has_more: boolean }>(
        `/api/v1/admin/${collection}?limit=100${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`,
      );
      items.push(...page.items);
      cursor = page.has_more ? page.next_cursor : null;
    } while (cursor);
    return items;
  }

  async page<T>(path: string): Promise<T[]> {
    const items: T[] = [];
    let cursor: string | null = null;
    do {
      const result: { items: T[]; next_cursor: string | null; has_more: boolean } = await this.request(
        `${path}${path.includes("?") ? "&" : "?"}limit=100${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`,
      );
      items.push(...result.items);
      cursor = result.has_more ? result.next_cursor : null;
    } while (cursor);
    return items;
  }

  domainCommand(command: Command): Promise<DomainResult> {
    return this.request(command.path, {
      method: command.method, body: JSON.stringify(command.body),
      headers: { "Content-Type": "application/json", "Idempotency-Key": command.key,
        ...(command.revision === undefined ? {} : { "If-Match": `"v${command.revision}"` }) },
    });
  }

  publicationCommand(command: Command): Promise<PublicationResult> {
    return this.request(command.path, {
      method: command.method, body: JSON.stringify(command.body),
      headers: { "Content-Type": "application/json", "Idempotency-Key": command.key,
        ...(command.revision === undefined ? {} : { "If-Match": `"v${command.revision}"` }) },
    });
  }

  auditCommand(command: Command): Promise<AuditResult> {
    return this.request(command.path, {
      method: command.method, body: JSON.stringify(command.body),
      headers: { "Content-Type": "application/json", "Idempotency-Key": command.key,
        ...(command.revision === undefined ? {} : { "If-Match": `"v${command.revision}"` }) },
    });
  }

  command(command: Command): Promise<CommandResult> {
    return this.request(command.path, {
      method: command.method, body: JSON.stringify(command.body),
      headers: { "Content-Type": "application/json", "Idempotency-Key": command.key,
        ...(command.revision === undefined ? {} : { "If-Match": `"v${command.revision}"` }) },
    });
  }
}

export const restartClient = new RestartClient();
