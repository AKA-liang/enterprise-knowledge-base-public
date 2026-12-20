import { PersonalLifecycleWorkbench } from "./PersonalLifecycleWorkbench";
import { useCallback, useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import { isContextFailure, newCommand, recoveryErrors, restartClient, RestartApiError } from "./api";
import { FileWorkbench } from "./FileWorkbench";
import { PublicationWorkbench } from "./PublicationWorkbench";
import { AuditWorkbench } from "./AuditWorkbench";
import type { Account, Command, ContentAccess, CustomerUnit, DocumentInfo, Me, MembershipRequest, RestartClient, ReviewNotice, VersionInfo, WorkScope } from "./api";
import type { WorkPane } from "./workspace";

const statusNames: Record<string, string> = { active: "有效", inactive: "停用", archived: "归档", pending: "待审核", approved: "已批准", rejected: "已驳回", withdrawn: "已撤回", invalidated: "归属已变化，需重新申请" };

export function DomainWorkbench({ me, client = restartClient, permissionFailure, pane = "all", workScope, onLockedChange }: {
  me: Me; client?: RestartClient; permissionFailure?: (caught: unknown) => void;
  pane?: WorkPane | "all"; workScope?: WorkScope; onLockedChange?: (locked: boolean) => void;
}) {
  const [units, setUnits] = useState<CustomerUnit[]>([]);
  const [requests, setRequests] = useState<MembershipRequest[]>([]);
  const [docs, setDocs] = useState<DocumentInfo[]>([]);
  const [customers, setCustomers] = useState<Account[]>([]);
  const [maintainers, setMaintainers] = useState<{ id: string; display_name: string; username: string }[]>([]);
  const [selected, setSelected] = useState<DocumentInfo | null>(null);
  const [versions, setVersions] = useState<VersionInfo[]>([]);
  const [notices, setNotices] = useState<ReviewNotice[]>([]);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);
  const [unknown, setUnknown] = useState(false);
  const [childLocks, setChildLocks] = useState<Record<string, boolean>>({});
  const fileActivity = useCallback((value: boolean) => setChildLocks(old => old.file === value ? old : { ...old, file: value }), []);
  const reviewActivity = useCallback((value: boolean) => setChildLocks(old => old.review === value ? old : { ...old, review: value }), []);
  const auditActivity = useCallback((value: boolean) => setChildLocks(old => old.audit === value ? old : { ...old, audit: value }), []);
  const lifecycleActivity = useCallback((value: boolean) => setChildLocks(old => old.lifecycle === value ? old : { ...old, lifecycle: value }), []);
  useEffect(() => { onLockedChange?.(busy || unknown || Object.values(childLocks).some(Boolean)); }, [busy, unknown, childLocks, onLockedChange]);
  useEffect(() => () => onLockedChange?.(false), [onLockedChange]);
  const pending = useRef<Command | null>(null);
  const downloadTask = useRef<Command | null>(null);
  const epoch = useRef(0);
  const admin = me.capabilities.includes("customer.admin");
  const customer = me.account_kind === "customer";
  const showCustomers = pane === "all" || pane === "customers";
  const showDocuments = pane !== "customers";
  const canList = me.capabilities.includes("documents.worklist") && showDocuments;
  const load = useCallback(async () => {
    const started = ++epoch.current;
    setSelected(null); setVersions([]); setNotices([]); setMaintainers([]);
    setDocs([]); setUnits([]); setRequests([]); setCustomers([]);
    const results = await Promise.all([
      admin && showCustomers ? client.list<CustomerUnit>("customer-units") : Promise.resolve([]),
      showCustomers ? admin ? client.list<MembershipRequest>("customer-membership-requests") : customer ? client.page<MembershipRequest>("/api/v1/customer-membership-requests") : Promise.resolve([]) : Promise.resolve([]),
      canList ? client.documents(workScope) : Promise.resolve([]),
      admin && showCustomers ? client.list<Account>("accounts") : Promise.resolve([]),
    ]).catch(caught => { if (started === epoch.current) throw caught; return null; });
    if (started !== epoch.current || !results) return;
    const [nextUnits, nextRequests, nextDocs, nextAccounts] = results;
    setUnits(nextUnits); setRequests(nextRequests); setDocs(nextDocs);
    setCustomers(nextAccounts.filter(account => account.account_kind === "customer" && account.status === "active"));
  }, [admin, canList, client, customer, showCustomers, workScope]);
  const failed = useCallback((caught: unknown) => {
    const code = caught instanceof RestartApiError ? caught.code : "REQUEST_FAILED";
    if (recoveryErrors[code] || ["AUTHENTICATION_REQUIRED", "RESOURCE_NOT_FOUND", "ACCESS_CONTEXT_CHANGED", "ACTION_FORBIDDEN"].includes(code)) {
      epoch.current += 1;
      setDocs([]); setUnits([]); setRequests([]); setSelected(null); setVersions([]); setNotices([]);
      setCustomers([]); setMaintainers([]);
    }
    if (isContextFailure(caught)) permissionFailure?.(caught);
    setError(recoveryErrors[code] ?? ({ ETAG_MISMATCH: "内容已变化，请刷新后核对。", ACCESS_CONTEXT_CHANGED: "当前权限或列表已变化，请刷新。", AUTHENTICATION_REQUIRED: "登录已失效，请重新登录。", RESOURCE_NOT_FOUND: "资料不存在或当前无权访问。", ACTION_FORBIDDEN: "当前无此操作权限。", REQUEST_NOT_PENDING: "该申请已处理或失效，请刷新。" } as Record<string, string>)[code] ?? "操作未完成，请核对当前状态。");
  }, [permissionFailure]);
  useEffect(() => { void load().catch(failed); return () => { epoch.current += 1; }; }, [load, failed, me.access_revision, me.context_revision]);
  async function open(id: string) {
    const started = ++epoch.current;
    setVersions([]); setNotices([]); setSelected(null); setMaintainers([]);
    try {
      const doc = await client.request<DocumentInfo>(`/api/v1/documents/${encodeURIComponent(id)}`);
      const choices = doc.allowed_actions.includes("assign") ? await client.page<{ id: string; display_name: string; username: string }>(`/api/v1/documents/${doc.id}/maintenance-candidates`) : [];
      if (started !== epoch.current) return;
      setSelected(doc); setMaintainers(choices);
    }
    catch (caught) { if (started === epoch.current) failed(caught); }
  }
  async function readDocumentPart(part: "versions" | "review-notices") {
    if (!selected) return;
    // A late response belongs to the selection and permission context that started it.
    const started = epoch.current;
    try {
      if (part === "versions") {
        const rows = await client.page<VersionInfo>(`/api/v1/documents/${selected.id}/versions`);
        if (started === epoch.current) setVersions(rows);
      } else {
        const rows = await client.page<ReviewNotice>(`/api/v1/documents/${selected.id}/review-notices`);
        if (started === epoch.current) setNotices(rows);
      }
    } catch (caught) { if (started === epoch.current) failed(caught); }
  }
  async function downloadCurrent() {
    if (busy || (!selected?.current_version_id && !downloadTask.current)) return;
    const command = downloadTask.current ?? newCommand("POST", "/api/v1/document-content-grants", { document_id: selected!.id, version_id: selected!.current_version_id, purpose: "download" });
    downloadTask.current = command; setBusy(true); setError("");
    const started = epoch.current;
    try {
      const access = await client.request<ContentAccess>(command.path, { method: "POST", body: JSON.stringify(command.body), headers: { "Content-Type": "application/json", "Idempotency-Key": command.key } });
      downloadTask.current = null; setUnknown(false);
      const original = await client.original(access.content_url);
      if (started === epoch.current) {
        const url = URL.createObjectURL(original.blob); const anchor = document.createElement("a"); anchor.href = url; anchor.download = original.filename; anchor.click(); URL.revokeObjectURL(url);
      }
    } catch (caught) {
      if (caught instanceof RestartApiError && caught.unconfirmed) { setUnknown(true); setError("读取授权结果尚未确认，请重试原请求。"); }
      else { downloadTask.current = null; setUnknown(false); failed(caught); }
    } finally { setBusy(false); }
  }
  async function execute(command: Command) {
    if (busy || (pending.current && pending.current.key !== command.key)) return;
    setBusy(true); setError(""); setMessage(""); pending.current = command;
    const started = epoch.current;
    try {
      const result = await client.domainCommand(command);
      if (started !== epoch.current) return;
      pending.current = null; setUnknown(false);
      setMessage(result.state === "applied" ? "操作已生效" : "已受理，请查询处理状态");
      await load();
      if (selected) await open(selected.id);
    } catch (caught) {
      if (started !== epoch.current) return;
      if (caught instanceof RestartApiError && caught.unconfirmed) {
        setUnknown(true); setError("结果尚未确认，请重试原请求核对。");
      } else { pending.current = null; setUnknown(false); failed(caught); }
    } finally { setBusy(false); }
  }
  function unitCreate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); const data = new FormData(event.currentTarget);
    void execute(newCommand("POST", "/api/v1/admin/customer-units", { name: data.get("name") }));
  }
  function requestCreate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); const data = new FormData(event.currentTarget);
    const account = String(data.get("customer_id") ?? "");
    const unit = String(data.get("unit_id") ?? "");
    const body = unit ? { unit_id: unit } : { proposed_unit_name: data.get("unit_name") };
    void execute(newCommand("POST", admin ? `/api/v1/admin/accounts/${encodeURIComponent(account)}/customer-membership-requests` : "/api/v1/customer-membership-requests", body));
  }
  const disabled = busy || unknown || Object.values(childLocks).some(Boolean);
  return <section aria-label="客户与资料工作台">
    {pane === "all" ? <h2>客户与资料</h2> : pane === "documents" && <h2>资料工作台</h2>}
    {(pane === "all" || pane === "files") && me.capabilities.includes("files.upload") && <FileWorkbench me={me} client={client} document={selected} permissionFailure={failed} onLockedChange={fileActivity} />}
    {(pane === "all" || pane === "reviews") && me.capabilities.includes("approvals.read") && <PublicationWorkbench me={me} client={client} documents={docs} document={selected} onChanged={load} permissionFailure={failed} workScope={workScope} onLockedChange={reviewActivity} />}
    {(pane === "all" || pane === "lifecycle") && <PersonalLifecycleWorkbench me={me} document={selected} client={client} onChanged={load} openDocument={open} permissionFailure={failed} onLockedChange={lifecycleActivity} />}
    {(pane === "all" || pane === "audit") && <AuditWorkbench me={me} client={client} document={selected} permissionFailure={failed} onLockedChange={auditActivity} />}
    <button disabled={disabled} onClick={() => void load().catch(failed)}>刷新客户与资料</button>
    {error && <div role="alert">{error}{unknown && <button disabled={busy} onClick={() => downloadTask.current ? void downloadCurrent() : pending.current && void execute(pending.current)}>重试原请求</button>}</div>}
    {message && <p role="status">{message}</p>}
    {showCustomers && admin && <section className="restart-card"><h3>客户单位</h3>
      <form onSubmit={unitCreate}><fieldset disabled={disabled}><label>新单位名称<input name="name" required maxLength={128} /></label><button>建立客户单位</button></fieldset></form>
      {units.map(unit => <form key={`${unit.id}:${unit.revision}`} onSubmit={event => {
        event.preventDefault(); const data = new FormData(event.currentTarget);
        void execute(newCommand("PATCH", `/api/v1/admin/customer-units/${unit.id}`, { name: data.get("name"), status: data.get("status") }, unit.revision));
      }}><fieldset disabled={disabled}><legend>{unit.name}</legend><label>单位名称<input name="name" defaultValue={unit.name} required /></label><label>单位状态<select name="status" defaultValue={unit.status}>{["active", "inactive", "archived"].map(s => <option key={s} value={s}>{statusNames[s]}</option>)}</select></label><button>保存单位</button></fieldset></form>)}
    </section>}
    {showCustomers && (admin || customer) && <section className="restart-card"><h3>客户单位归属</h3>
      {customer && <p>当前有效单位：{me.customer_unit_name ?? (me.customer_unit_id ? "已审核归属" : "暂无有效归属")}。申请获批后才使用单位授权。</p>}
      <form onSubmit={requestCreate}><fieldset disabled={disabled}>
        {admin && <label>客户账号<select name="customer_id" required><option value="">选择客户账号</option>{customers.map(account => <option key={account.id} value={account.id}>{account.display_name}（{account.username}）</option>)}</select></label>}
        {admin && <label>匹配单位<select name="unit_id"><option value="">申请新单位</option>{units.filter(u => u.status === "active").map(u => <option key={u.id} value={u.id}>{u.name}</option>)}</select></label>}
        <label>申请单位名称<input name="unit_name" maxLength={128} required={!admin} /></label><button>提交归属申请</button>
      </fieldset></form>
      <ul>{requests.map(row => <li key={row.id}>{admin && `${customers.find(account => account.id === row.customer_user_id)?.username ?? "客户账号"}：`}{row.requested_unit_name ?? units.find(u => u.id === row.requested_unit_id)?.name ?? "已选择单位"} · {statusNames[row.state]}{row.approved_unit_id && admin && ` · 批准归属：${units.find(unit => unit.id === row.approved_unit_id)?.name ?? "已确认单位"}`}
        {row.state === "pending" && (admin ? <form onSubmit={event => {
          event.preventDefault(); const data = new FormData(event.currentTarget);
          void execute(newCommand("POST", `/api/v1/admin/customer-membership-requests/${row.id}/decisions`, { decision: "approve", matched_unit_id: data.get("matched_unit_id") || null }, row.revision));
        }}><fieldset disabled={disabled}><label>批准时匹配单位<select name="matched_unit_id"><option value="">沿用申请，未建单位则建立</option>{units.filter(u => u.status === "active").map(u => <option key={u.id} value={u.id}>{u.name}</option>)}</select></label><button>批准归属</button><button type="button" onClick={() => void execute(newCommand("POST", `/api/v1/admin/customer-membership-requests/${row.id}/decisions`, { decision: "reject" }, row.revision))}>驳回归属</button></fieldset></form> : <button disabled={disabled} onClick={() => void execute(newCommand("POST", `/api/v1/customer-membership-requests/${row.id}/withdraw`, {}, row.revision))}>撤回申请</button>)}
      </li>)}</ul>
    </section>}
    {showDocuments && <section className="restart-card"><h3>资料</h3>
      <form onSubmit={event => { event.preventDefault(); if (!disabled) void open(String(new FormData(event.currentTarget).get("document_id"))); }}><fieldset disabled={disabled}><label>资料引用标识<input name="document_id" required /></label><button>打开资料</button></fieldset></form>
      {canList && <ul>{docs.map(doc => <li key={doc.id}><button disabled={disabled} onClick={() => void open(doc.id)}>{doc.title ?? "资料尚无有效版本"}</button>{doc.original_uploader_id === me.user_id && doc.first_shared_at === null && <span className="restart-library-tag">个人库 · 仅本人可见</span>}</li>)}</ul>}
      {selected && <article><h4>{selected.title ?? "资料尚无有效版本"}</h4><p>状态：{({ available: "可用", unlisted: "已下架", private_isolated: "个人隔离中", purging: "清除中", purged: "已清除" } as Record<string, string>)[selected.lifecycle] ?? "暂不可用"}</p>
        {selected.allowed_actions.includes("download") && <button disabled={disabled} onClick={() => void downloadCurrent()}>下载有权原件</button>}
        {selected.allowed_actions.includes("policy") && <button disabled={disabled} onClick={() => void execute(newCommand("PATCH", `/api/v1/documents/${selected.id}/processing-policy`, { external_processing_forbidden: !selected.external_processing_forbidden }, selected.revision))}>{selected.external_processing_forbidden ? "允许符合规则的外部处理" : "禁止外部处理"}</button>}
        {selected.allowed_actions.includes("assign") && <form onSubmit={event => {
          event.preventDefault(); void execute(newCommand("POST", `/api/v1/documents/${selected.id}/maintenance-assignments`, { new_maintainer_user_id: new FormData(event.currentTarget).get("maintainer_id") }, selected.revision));
        }}><fieldset disabled={disabled}><label>新维护人<select name="maintainer_id" required><option value="">选择员工</option>{maintainers.map(person => <option key={person.id} value={person.id}>{person.display_name}（{person.username}）</option>)}</select></label><button>指定维护人</button></fieldset></form>}
        {selected.allowed_actions.includes("history") && <button disabled={disabled} onClick={() => void readDocumentPart("versions")}>查看有权历史</button>}
        {selected.allowed_actions.includes("notices") && <button disabled={disabled} onClick={() => void readDocumentPart("review-notices")}>查看复核提醒</button>}
        {selected.allowed_actions.includes("redact") && selected.current_version_id && <form onSubmit={event => {
          event.preventDefault(); void execute(newCommand("POST", `/api/v1/documents/${selected.id}/redacted-links`, { redacted_document_id: new FormData(event.currentTarget).get("redacted_id"), basis_version_id: selected.current_version_id }, selected.revision));
        }}><fieldset disabled={disabled}><label>已另建的脱敏资料<select name="redacted_id" required><option value="">选择独立资料</option>{docs.filter(doc => doc.id !== selected.id && doc.allowed_actions.includes("notices")).map(doc => <option key={doc.id} value={doc.id}>{doc.title ?? "尚无有效版"}</option>)}</select></label><button>关联脱敏资料</button></fieldset></form>}
        <ul>{versions.map(v => <li key={v.id}>版本 {v.version_number} · {v.display_title} · {v.effective ? "有效版" : "历史或候选"}</li>)}</ul>
        {notices.length > 0 && <p>关联原资料已有变更，请核对本资料内容。</p>}
      </article>}
    </section>}
  </section>;
}
