import { useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import { newCommand, restartClient, RestartApiError } from "./api";
import type { AuditResult, Command, DocumentInfo, LogPage, Me, RestartClient, Retention, SecurityGrant, SecurityPage } from "./api";

type Category = "document" | "governance" | "operations" | "security";
const names = { document: "资料操作历史", governance: "治理日志", operations: "系统运维日志", security: "访客安全日志" };
const policyPath = "/api/v1/admin/retention-policies/visitor-security";

export function AuditWorkbench({ me, document, client = restartClient, permissionFailure, onLockedChange }: {
  me: Me; document: DocumentInfo | null; client?: RestartClient; permissionFailure?: (caught: unknown) => void; onLockedChange?: (locked: boolean) => void;
}) {
  const key = JSON.stringify([me.user_id, me.access_revision, me.context_revision, me.capabilities]);
  return <AuditPanel key={key} me={me} document={document} client={client} permissionFailure={permissionFailure} onLockedChange={onLockedChange} />;
}

function AuditPanel({ me, document, client, permissionFailure, onLockedChange }: {
  me: Me; document: DocumentInfo | null; client: RestartClient; permissionFailure?: (caught: unknown) => void; onLockedChange?: (locked: boolean) => void;
}) {
  const categories: Category[] = [];
  if (document?.allowed_actions.includes("events")) categories.push("document");
  if (me.capabilities.includes("audit.governance")) categories.push("governance");
  if (me.capabilities.includes("audit.operations")) categories.push("operations");
  if (me.capabilities.includes("security.events.read")) categories.push("security");
  const manage = me.capabilities.includes("security.retention.manage");
  const manageGrants = me.capabilities.includes("security.grants.manage");
  const [category, setCategory] = useState<Category | null>(categories[0] ?? null);
  const [page, setPage] = useState<LogPage | SecurityPage | null>(null);
  const [status, setStatus] = useState("");
  const [busy, setBusy] = useState(false);
  const [unknown, setUnknown] = useState(false);
  useEffect(() => { onLockedChange?.(busy || unknown); }, [busy, unknown, onLockedChange]);
  const [policy, setPolicy] = useState<Retention | null>(null);
  const [grant, setGrant] = useState<SecurityGrant | null>(null);
  const [receipt, setReceipt] = useState<AuditResult | null>(null);
  const pending = useRef<Command | null>(null);
  const epoch = useRef(0);
  const mounted = useRef(true);
  const filters = useRef("");
  const canTrace = Boolean(document?.allowed_actions.includes("events"));
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; epoch.current += 1; }; }, []);
  useEffect(() => {
    epoch.current += 1; filters.current = ""; setPage(null);
    setCategory(value => value === "document" && !canTrace ? null : value ?? (canTrace ? "document" : null));
    if (!pending.current) setBusy(false);
  }, [document?.id, document?.revision, canTrace]);
  if (!categories.length && !manage && !manageGrants) return null;

  function failure(caught: unknown) {
    setPage(null); setGrant(null); setPolicy(null);
    setStatus(caught instanceof RestartApiError && caught.code === "SECURITY_LOG_VIEW_REQUIRED"
      ? "尚未获得安全日志查看授权。" : "日志或管理信息无法读取，请刷新当前权限后重试。");
    permissionFailure?.(caught);
  }
  function path(value: Category) {
    return value === "document" ? `/api/v1/documents/${document!.id}/events`
      : value === "operations" ? "/api/v1/admin/operations-audit"
      : value === "security" ? "/api/v1/security-events" : "/api/v1/governance-events";
  }
  async function read(cursor?: string) {
    if (!category || busy || unknown) return;
    const token = ++epoch.current;
    setBusy(true); setPage(null); setStatus("");
    try {
      const result = await client.request<LogPage | SecurityPage>(`${path(category)}?limit=20${filters.current}${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`);
      if (mounted.current && token === epoch.current) setPage(result);
    } catch (caught) { if (mounted.current && token === epoch.current) failure(caught); }
    finally { if (mounted.current && token === epoch.current) setBusy(false); }
  }
  async function inspect<T>(url: string, setter: (value: T) => void) {
    if (busy || unknown) return;
    const token = ++epoch.current;
    setBusy(true); setStatus("");
    try { const result = await client.request<T>(url); if (mounted.current && token === epoch.current) setter(result); }
    catch (caught) { if (mounted.current && token === epoch.current) failure(caught); }
    finally { if (mounted.current && token === epoch.current) setBusy(false); }
  }
  async function execute(command: Command) {
    if (busy || (pending.current && pending.current.key !== command.key)) return;
    pending.current = command; setBusy(true); setReceipt(null); setPage(null); setStatus("");
    try {
      const result = await client.auditCommand(command);
      if (!mounted.current) return;
      pending.current = null; setUnknown(false); setReceipt(result);
      if (result.policy) setPolicy(result.policy);
      if (result.grant) setGrant(result.grant);
      setStatus(result.cleanup?.state === "retry" ? "保留策略已记录，清理失败，可重试清理回执。"
        : result.cleanup?.state === "complete" ? `清理完成，共删除 ${result.cleanup.deleted_count} 条到期安全记录。`
        : result.cleanup ? "清理请求已受理，尚未核验完成，请刷新保留策略查看回执。"
        : "查看授权已更新，请刷新工作台权限以更新可用入口。");
    } catch (caught) {
      if (!mounted.current) return;
      if (caught instanceof RestartApiError && (caught.unconfirmed || caught.operationId)) { setUnknown(true); setStatus(`操作结果尚未确认${caught.operationId ? `（${caught.operationId}）` : ""}，请重试原请求。`); }
      else { pending.current = null; setUnknown(false); failure(caught); }
    } finally { if (mounted.current) setBusy(false); }
  }
  function search(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); const data = new FormData(event.currentTarget); const params = new URLSearchParams();
    for (const name of ["action", "result", "actor_id", "department_id", "ip_address", "start", "end"]) {
      const value = String(data.get(name) ?? "").trim();
      if (value) params.set(name, name === "start" || name === "end" ? new Date(value).toISOString() : value);
    }
    filters.current = params.size ? `&${params}` : ""; void read();
  }
  const disabled = busy || unknown;
  return <section className="restart-card restart-audit" aria-label="日志与安全管理"><h2>日志与安全管理</h2>
    <p>日志按当前职责呈现，跨范围记录仅显示允许的摘要。日志查看权不会增加历史原件读取权。</p>
    {status && <p role="status">{status}</p>}
    {unknown && <><button disabled={busy} onClick={() => pending.current && void execute(pending.current)}>重试原请求</button></>}
    {receipt && <p>操作标识：{receipt.operation_id} · {receipt.phase}</p>}
    {categories.length > 0 && <><nav aria-label="日志类别">{categories.map(value => <button key={value} disabled={disabled} aria-pressed={value === category} onClick={() => { epoch.current += 1; setCategory(value); setPage(null); filters.current = ""; setStatus(""); }}>{names[value]}</button>)}</nav>
      <form key={category} onSubmit={search}><fieldset disabled={disabled}>
        <label>动作<input name="action" maxLength={80} /></label><label>结果<input name="result" maxLength={30} /></label>
        {category !== "security" && <><label>操作人标识<input name="actor_id" /></label><label>部门标识<input name="department_id" /></label></>}
        {category === "security" && <label>IP 地址<input name="ip_address" autoComplete="off" /></label>}
        <label>开始时间<input name="start" type="datetime-local" /></label><label>结束时间<input name="end" type="datetime-local" /></label>
        <button>查询日志</button></fieldset></form>
      {page && <><p>当前有权结果 {page.total} 条{"retention_days" in page && ` · 保留 ${page.retention_days} 天`}</p>
        <table><thead><tr><th>时间</th><th>动作</th><th>结果</th><th>允许的信息</th></tr></thead><tbody>{page.items.map(item => <tr key={item.event_id}><td>{new Date(item.occurred_at).toLocaleString()}</td><td>{item.action}</td><td>{item.result}</td><td>{"ip_address" in item ? <>{item.ip_address ?? "无可用 IP"} · 请求 {item.request_id} · 会话 {item.visitor_session_id ?? "无"} · {item.resource_ref} · HTTP {item.http_status}</> : <>{item.summary_only ? "跨范围摘要" : `操作人 ${item.actor_id ?? "系统"}`} · 版本 {item.version_id ?? "无"}{item.scopes.map(scope => <span key={`${scope.kind}:${scope.id}`}> · {scope.kind}{scope.id ? ` ${scope.id}` : ""}</span>)}{Object.keys(item.details).length > 0 && <pre>{JSON.stringify(item.details, null, 2)}</pre>}</>}</td></tr>)}</tbody></table>
        {page.has_more && page.next_cursor && <button disabled={disabled} onClick={() => void read(page.next_cursor!)}>下一页日志</button>}</>}
    </>}
    {manageGrants && <section><h3>安全日志查看授权</h3><p>系统管理员可显式授予自己或其他当前系统管理员，也可撤销；操作留痕。</p>
      <form onSubmit={event => { event.preventDefault(); setGrant(null); void inspect<SecurityGrant>(`/api/v1/admin/security-log-view-grants/${encodeURIComponent(String(new FormData(event.currentTarget).get("user_id")))}`, setGrant); }}><fieldset disabled={disabled}><label>系统管理员账号标识<input name="user_id" required defaultValue={me.user_id} /></label><button>读取查看授权</button></fieldset></form>
      {grant && <p>账号 {grant.user_id} · {grant.enabled ? "已授权" : "未授权"} · {grant.effective ? "当前有效" : "当前无效"}<button disabled={disabled} onClick={() => void execute(newCommand("PUT", `/api/v1/admin/security-log-view-grants/${grant.user_id}`, { enabled: !grant.enabled }, grant.revision))}>{grant.enabled ? "撤销查看授权" : "显式授予查看权"}</button></p>}
    </section>}
    {manage && <section><h3>安全日志保留与清理</h3><p>默认保留 30 天。修改按每条记录的原始时间计算，缩短立即清理，延长不会找回已删除记录。调整权限不包含查看 IP 的权限。</p>
      <button disabled={disabled} onClick={() => void inspect<Retention>(policyPath, setPolicy)}>读取保留策略</button>
      {policy && <><form key={policy.revision} onSubmit={event => { event.preventDefault(); void execute(newCommand("PUT", policyPath, { days: Number(new FormData(event.currentTarget).get("days")) }, policy.revision)); }}><fieldset disabled={disabled}><label>保留天数<input name="days" type="number" min={1} max={2147483647} step={1} required defaultValue={policy.days} /></label><button>保存并执行到期清理</button></fieldset></form>
        <button disabled={disabled} onClick={() => void execute(newCommand("POST", `${policyPath}/cleanup`, {}))}>执行当前到期清理</button>
        {policy.last_cleanup && <p>最近清理：{policy.last_cleanup.id} · {policy.last_cleanup.state} · 删除 {policy.last_cleanup.deleted_count} 条 · 尝试 {policy.last_cleanup.attempt} 次{policy.last_cleanup.safe_error && ` · ${policy.last_cleanup.safe_error}`}{policy.last_cleanup.state !== "complete" && <button disabled={disabled} onClick={() => void execute(newCommand("POST", `/api/v1/admin/security-cleanups/${policy.last_cleanup!.id}/retry`, {}))}>重试清理回执</button>}</p>}
      </>}
    </section>}
  </section>;
}
