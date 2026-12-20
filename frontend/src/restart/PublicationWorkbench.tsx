import { useCallback, useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import { newCommand, recoveryErrors, RestartApiError } from "./api";
import type { Approval, Candidate, Command, ContentAccess, DocumentInfo, Me, RestartClient, ScopeBatch, VersionInfo, WorkScope } from "./api";

const names: Record<string, string> = { ready: "处理就绪", blocked: "处理受阻", scanning: "扫描中", activated: "已激活", department: "部门", company: "公司", customer_unit: "客户单位", customer_account: "客户账号", public: "公开", waiting_ready: "等待扫描和处理就绪", pending: "待审核", applied: "已生效", partial: "部分完成", rejected: "已驳回", withdrawn: "已撤回", stale: "依据已变化，需重新申请", cancelled_target_invalid: "目标已失效，申请已取消", cancelled_owner_inactive: "本人已停用，申请已取消", processing: "批次处理中", completed: "批次已完成", failed: "失败", conflict: "冲突", cancelled: "已取消", queued: "等待提交", ACTION_FORBIDDEN: "当前无权审核此项", ETAG_MISMATCH: "修订已变化", RESOURCE_NOT_FOUND: "目标或资料不可用" };
const messages: Record<string, string> = { DEPARTMENT_PUBLICATION_REQUIRED: "个人资料须先向部门发布，再申请公司、客户或公开开放。", TARGET_INVALID: "目标标识无效或已停用。", SCOPE_ALREADY_ACTIVE: "所选范围已生效。", APPROVAL_IN_PROGRESS: "该目标已有未完成申请，请先处理原申请。", VERSION_NOT_READY: "当前版本尚未满足扫描和处理条件。", PUBLIC_REVIEW_REQUIRED: "请先确认已核对公开内容及脱敏。", REVIEW_BASIS_CHANGED: "版本或审核依据已变化，请撤回旧项并针对当前状态重新申请。", ETAG_MISMATCH: "申请已变化，请刷新后核对各项结果。", REQUEST_NOT_PENDING: "目标已处理或已取消，请刷新。", VALIDATION_ERROR: "请核对目标标识和理由；驳回理由不能为空。" };
type Target = { kind: "department" | "company" | "customer_unit" | "customer_account" | "public"; id: string | null };
const actionNames: Record<string, string> = { open_scope: "开放范围", activate_version: "统一激活新版", restore_version_safety: "恢复版本安全状态", revoke_scope: "撤回开放范围", unlist: "整份下架", restore: "恢复开放范围" };
Object.assign(messages, { SCOPE_NOT_GRANTED: "所选目标已无可撤回授权。", SCOPE_NOT_SUSPENDED: "只能恢复本次下架时暂停且尚未撤销的既有目标。", SCOPE_REQUIRES_RESTORE: "所选目标仍处于下架暂停状态，请走范围恢复审核。", DOCUMENT_ALREADY_UNLISTED: "资料已下架，请核对当前状态。" });
messages.NO_RETAINED_SCOPE = "全部范围已撤销，没有可暂停的范围；继续按零范围公司治理管理。";

function parseTargets(value: string): Target[] {
  const result: Target[] = value.split(/\r?\n/).map(line => line.trim()).filter(Boolean).map(line => {
    const [kind, id, extra] = line.split(/\s*:\s*/);
    if (extra || !["department", "company", "customer_unit", "customer_account", "public"].includes(kind)) throw new Error("INVALID_TARGET");
    if ((["company", "public"].includes(kind) && id) || (!["company", "public"].includes(kind) && !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(id ?? ""))) throw new Error("INVALID_TARGET");
    return { kind: kind as Target["kind"], id: id ?? null };
  });
  if (!result.length || new Set(result.map(t => `${t.kind}:${t.id ?? ""}`)).size !== result.length) throw new Error("INVALID_TARGET");
  return result;
}

export function PublicationWorkbench({ me, client, documents, document, onChanged, permissionFailure, workScope, onLockedChange }: { me: Me; client: RestartClient; documents: DocumentInfo[]; document: DocumentInfo | null; onChanged: () => Promise<void>; permissionFailure: (caught: unknown) => void; workScope?: WorkScope; onLockedChange?: (locked: boolean) => void }) {
  const [queue, setQueue] = useState<Approval[]>([]);
  const [submitted, setSubmitted] = useState<Approval[]>([]);
  const [selected, setSelected] = useState<Approval | null>(null);
  const [batch, setBatch] = useState<ScopeBatch | null>(null);
  const [busy, setBusy] = useState(false);
  const [unknown, setUnknown] = useState(false);
  const [message, setMessage] = useState("");
  const [selection, setSelection] = useState<string[]>([]);
  const [batchItems, setBatchItems] = useState<string[]>([]);
  const [batchDocs, setBatchDocs] = useState<string[]>([]);
  const [batchAction, setBatchAction] = useState<"open_scope" | "revoke_scope" | "restore">("open_scope");
  const [candidates, setCandidates] = useState<Candidate[]>([]);
  const [versions, setVersions] = useState<VersionInfo[]>([]);
  const versionEpoch = useRef(0);
  const pending = useRef<{ command: Command; content?: boolean } | null>(null);
  const epoch = useRef(0);
  useEffect(() => { onLockedChange?.(busy || unknown); }, [busy, unknown, onLockedChange]);
  const invalidate = useCallback(() => { epoch.current += 1; versionEpoch.current += 1; setQueue([]); setSubmitted([]); setSelected(null); setBatch(null); setSelection([]); setBatchItems([]); setBatchDocs([]); setCandidates([]); setVersions([]); }, []);
  const fail = useCallback((caught: unknown) => {
    const code = caught instanceof RestartApiError ? caught.code : "INVALID_TARGET";
    const uncertain = caught instanceof RestartApiError && caught.unconfirmed;
    setUnknown(uncertain);
    if (recoveryErrors[code] || ["AUTHENTICATION_REQUIRED", "ACCESS_CONTEXT_CHANGED", "ACTION_FORBIDDEN", "RESOURCE_NOT_FOUND"].includes(code)) { invalidate(); setBusy(false); permissionFailure(caught); }
    if (code === "REVIEW_BASIS_CHANGED") { invalidate(); setBusy(false); }
    setMessage(uncertain ? "结果尚未确认，请查询状态或继续原请求。" : messages[code] ?? "操作未完成，请核对已知目标标识及当前权限。");
  }, [invalidate, permissionFailure]);
  const refreshQueues = useCallback(async (started: number) => {
    const [nextQueue, own] = await Promise.all([client.approvals("actionable", workScope), client.approvals("submitted", workScope)]);
    if (started === epoch.current) { setQueue(nextQueue); setSubmitted(own); }
  }, [client, workScope]);
  useEffect(() => {
    invalidate(); pending.current = null; setUnknown(false); setBusy(false); setMessage("");
    const started = epoch.current;
    void refreshQueues(started).catch(caught => { if (started === epoch.current) fail(caught); });
    return () => { epoch.current += 1; };
  }, [me.user_id, me.access_revision, me.context_revision, refreshQueues, invalidate, fail]);
  useEffect(() => { versionEpoch.current += 1; setCandidates([]); setVersions([]); }, [document?.id, document?.revision]);
  async function loadVersions() {
    if (!document) return;
    const started = ++versionEpoch.current; const context = epoch.current;
    setCandidates([]); setVersions([]);
    try {
      const [nextCandidates, nextVersions] = await Promise.all([
        client.page<Candidate>(`/api/v1/documents/${document.id}/candidates`),
        client.page<VersionInfo>(`/api/v1/documents/${document.id}/versions`),
      ]);
      if (started === versionEpoch.current && context === epoch.current) { setCandidates(nextCandidates); setVersions(nextVersions); }
    } catch (caught) { if (started === versionEpoch.current && context === epoch.current) fail(caught); }
  }
  async function refresh() {
    if (busy || unknown) return;
    const started = ++epoch.current; setSelected(null); setBatch(null); setSelection([]); setBatchItems([]); setQueue([]); setSubmitted([]);
    try { await refreshQueues(started); } catch (caught) { if (started === epoch.current) fail(caught); }
  }
  async function open(id: string) {
    if (busy || unknown) return;
    const started = ++epoch.current; setSelected(null); setSelection([]);
    try { const row = await client.request<Approval>(`/api/v1/approval-requests/${encodeURIComponent(id)}`); if (started === epoch.current) setSelected(row); }
    catch (caught) { if (started === epoch.current) fail(caught); }
  }
  async function execute(command: Command, content = false) {
    if (busy || (pending.current && pending.current.command.key !== command.key)) return;
    pending.current = { command, content }; setBusy(true); setMessage("");
    const started = epoch.current;
    try {
      if (content) {
        const access = await client.request<ContentAccess>(command.path, { method: command.method, body: JSON.stringify(command.body), headers: { "Content-Type": "application/json", "Idempotency-Key": command.key } });
        if (started !== epoch.current) return;
        const original = await client.original(access.content_url);
        if (started !== epoch.current) return;
        const url = URL.createObjectURL(original.blob); const anchor = window.document.createElement("a"); anchor.href = url; anchor.download = original.filename; anchor.click(); URL.revokeObjectURL(url);
        setMessage("已按当前审核资格读取指定版本原件。");
      } else {
        const result = await client.publicationCommand(command);
        if (started !== epoch.current) return;
        if (!result.resource) { setSelected(null); setBatch(null); setSelection([]); setBatchItems([]); }
        if (result.resource && "targets" in result.resource) { setSelected(result.resource); setSelection([]); }
        if (result.resource && "items" in result.resource) { setBatch(result.resource); setBatchItems([]); }
        if (result.state === "pending") { setUnknown(true); setMessage("批次尚未完成，请继续原请求核对逐项结果。"); return; }
        setMessage("请求已处理，请核对逐项结果。");
        await refreshQueues(started);
        if (started !== epoch.current) return;
        await onChanged();
      }
      pending.current = null; setUnknown(false);
    } catch (caught) {
      if (started !== epoch.current) return;
      fail(caught);
      if (caught instanceof RestartApiError && ["ETAG_MISMATCH", "REQUEST_NOT_PENDING", "REVIEW_BASIS_CHANGED"].includes(caught.code)) {
        setBusy(true);
        pending.current = null;
        const current = epoch.current;
        try {
          if (selected) { const row = await client.request<Approval>(`/api/v1/approval-requests/${selected.id}`); if (current === epoch.current) { setSelected(row); setSelection([]); } }
          else if (batch) { const row = await client.request<ScopeBatch>(`/api/v1/scope-change-batches/${batch.id}`); if (current === epoch.current) { setBatch(row); setBatchItems([]); } }
          await refreshQueues(current);
        } catch (latest) { if (current === epoch.current) fail(latest); }
      }
    }
    finally { setBusy(false); }
  }
  async function queryBatch(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); if (busy || unknown) return; const id = String(new FormData(event.currentTarget).get("batch_id"));
    const started = ++epoch.current; setBatch(null); setBatchItems([]);
    try { const row = await client.request<ScopeBatch>(`/api/v1/scope-change-batches/${encodeURIComponent(id)}`); if (started === epoch.current) setBatch(row); }
    catch (caught) { if (started === epoch.current) fail(caught); }
  }
  function submitTargets(event: FormEvent<HTMLFormElement>, many: boolean) {
    event.preventDefault();
    try {
      const targets = parseTargets(String(new FormData(event.currentTarget).get("targets")));
      if (many) {
        const docs = documents.filter(d => batchDocs.includes(d.id) && d.allowed_actions.includes(batchAction) && d.current_version_id);
        if (docs.length !== batchDocs.length || !docs.length || docs.length * targets.length > 100) throw new Error("INVALID_TARGET");
        void execute(newCommand("POST", "/api/v1/scope-change-batches", { items: docs.flatMap(d => targets.map(target => ({ document_id: d.id, action: batchAction, target, version_id: d.current_version_id, expected_revision: d.revision }))) }));
      } else if (document?.current_version_id) void execute(newCommand("POST", `/api/v1/documents/${document.id}/approval-requests`, { action: "open_scope", version_id: document.current_version_id, targets }, document.revision));
    } catch (caught) { fail(caught); }
  }
  function decision(event: FormEvent<HTMLFormElement>, many: boolean) {
    event.preventDefault(); const data = new FormData(event.currentTarget); const intent = data.get("decision"); const reason = String(data.get("reason") ?? "").trim();
    if (intent === "reject" && !reason) { setMessage("驳回理由不能为空。"); return; }
    const body = { decision: intent, reason: reason || null, public_content_checked: data.get("public_checked") === "on" };
    if (many && batch) void execute(newCommand("POST", `/api/v1/scope-change-batches/${batch.id}/decisions`, { ...body, items: batch.items.filter(i => batchItems.includes(i.id)).map(i => ({ item_id: i.id, expected_revision: i.expected_revision })) }));
    else if (selected) void execute(newCommand("POST", `/api/v1/approval-requests/${selected.id}/decisions`, { ...body, target_item_ids: selection }, selected.revision));
  }
  function submitVersion(event: FormEvent<HTMLFormElement>, restore: boolean) {
    event.preventDefault(); if (!document) return;
    const data = new FormData(event.currentTarget);
    if (restore) {
      const v = versions.find(row => row.id === data.get("version_id") && row.allowed_actions?.includes("restore_version_safety"));
      if (v?.restoration_receipt_id) void execute(newCommand("POST", `/api/v1/documents/${document.id}/approval-requests`, { action: "restore_version_safety", version_id: v.id, scan_receipt_id: v.restoration_receipt_id }, document.revision));
    } else {
      const c = candidates.find(row => row.id === data.get("candidate_id"));
      if (c?.version_id) void execute(newCommand("POST", `/api/v1/documents/${document.id}/approval-requests`, { action: "activate_version", version_id: c.version_id, candidate_id: c.id }, document.revision));
    }
  }
  function submitLifecycle(event: FormEvent<HTMLFormElement>, action: "revoke_scope" | "restore") {
    event.preventDefault();
    if (!document?.current_version_id || !document.allowed_actions.includes(action)) return;
    if (action === "restore" && document.source_governance_restore && document.source_restoration_version_id) {
      void execute(newCommand("POST", `/api/v1/documents/${document.id}/approval-requests`, { action, version_id: document.source_restoration_version_id, targets: [] }, document.revision));
      return;
    }
    const keys = new FormData(event.currentTarget).getAll("scope").map(String);
    const rows = (document.scope_states ?? []).filter(s => s.target_active && keys.includes(`${s.kind}:${s.id ?? ""}`) && (action === "restore" ? s.state === "suspended_unlisted" : ["active", "suspended_unlisted"].includes(s.state)));
    if (!rows.length || rows.length !== keys.length) { setMessage("请选择当前有效且符合本次动作的已有范围。"); return; }
    void execute(newCommand("POST", `/api/v1/documents/${document.id}/approval-requests`, { action, version_id: action === "restore" ? document.source_restoration_version_id ?? document.current_version_id : document.current_version_id, targets: rows.map(s => ({ kind: s.kind, id: s.id ?? null })) }, document.revision));
  }
  const disabled = busy || unknown;
  const targetHelp = "每行一项：department:部门 UUID、customer_unit:单位 UUID、customer_account:账号 UUID；公司填 company，公开填 public。仅使用已知标识。";
  const toggle = (ids: string[], id: string) => ids.includes(id) ? ids.filter(v => v !== id) : [...ids, id];
  return <section className="restart-publication" aria-label="发布与审核">
    <h2>发布与审核</h2>
    <p>个人资料先向部门发布；目标分别审核并生效。有对应当前角色的维护人可自审，仍保留完整记录。</p>
    <button disabled={busy} onClick={() => void refresh()}>刷新审核队列</button>
    {unknown && <button disabled={busy || !pending.current} onClick={() => { const task = pending.current; if (task) void execute(task.command, task.content); }}>继续原审核请求</button>}
    {message && <p role="status">{message}</p>}
    {document?.current_version_id && document.scope_states && (document.allowed_actions.includes("unlist") || document.allowed_actions.includes("restore") || document.allowed_actions.includes("revoke_scope")) && <section aria-label="撤回下架与范围恢复" key={`${document.id}:${document.revision}`}>
      <h3>撤回、下架与范围恢复</h3><p>当前资料{document.lifecycle === "unlisted" ? "已下架" : "可用"}。审核通过前保持原状态；下架保留全部版本，恢复仅开放本次获批目标。</p>
      <ul>{document.scope_states.map(s => <li key={`${s.kind}:${s.id ?? ""}`}>{names[s.kind]} {s.id ?? ""} · {s.state === "active" ? "已开放" : s.state === "suspended_unlisted" ? "下架暂停" : "已撤销"}{!s.target_active && " · 目标已失效，当前不产生访问权"}</li>)}</ul>
      {document.allowed_actions.includes("revoke_scope") && <form onSubmit={event => submitLifecycle(event, "revoke_scope")}><fieldset disabled={disabled}>
        <label>待撤回范围<select name="scope" multiple required>{document.scope_states.filter(s => s.target_active && ["active", "suspended_unlisted"].includes(s.state)).map(s => <option key={`${s.kind}:${s.id ?? ""}`} value={`${s.kind}:${s.id ?? ""}`}>{names[s.kind]} {s.id ?? ""}</option>)}</select></label><button>提交范围撤回申请</button>
      </fieldset></form>}
      {document.allowed_actions.includes("unlist") && <button disabled={disabled} onClick={() => void execute(newCommand("POST", `/api/v1/documents/${document.id}/approval-requests`, { action: "unlist", version_id: document.current_version_id }, document.revision))}>提交整份下架申请</button>}
      {document.allowed_actions.includes("restore") && <form onSubmit={event => submitLifecycle(event, "restore")}><fieldset disabled={disabled}>
        {document.source_governance_restore ? <>
          <p>来源已重新有效，当前没有有效的既有恢复目标。公司知识管理员审核后，仅有权知识管理员可查阅最新就绪版本，不新增开放授权；已撤销或失效目标保持原状态。</p>
          <button>提交仅管理员查阅恢复审核</button>
        </> : <>
        <p>只选择下架时暂停的既有目标，可逐目标批准。原跨范围恢复仍由公司审核；新目标在恢复后另走开放申请。</p>
        {document.source_restoration_version_id && <p>本次恢复绑定来源最新就绪版本，版本与获批范围一并生效。</p>}
        <label>待恢复开放范围<select name="scope" multiple required>{document.scope_states.filter(s => s.target_active && s.state === "suspended_unlisted").map(s => <option key={`${s.kind}:${s.id ?? ""}`} value={`${s.kind}:${s.id ?? ""}`}>{names[s.kind]} {s.id ?? ""}</option>)}</select></label><button>提交范围恢复申请</button>
        {!document.scope_states.some(s => s.target_active && s.state === "suspended_unlisted") && <p>暂无可恢复的有效暂停目标；已撤销或失效目标不会自动恢复。</p>}
        </>}
      </fieldset></form>}
    </section>}
    {document?.allowed_actions.includes("version_review") && <section aria-label="版本审核与安全恢复">
      <h3>版本审核与安全恢复</h3><p>待审或失败继续使用旧有效版。安全恢复只解除指定版隔离，不切换有效版或恢复开放范围。</p>
      <button disabled={disabled} onClick={() => void loadVersions()}>读取候选与安全状态</button>
      {document.first_shared_at && document.allowed_actions.includes("upload") && <form onSubmit={event => submitVersion(event, false)}><fieldset disabled={disabled}>
        <label>新版候选<select name="candidate_id" required><option value="">选择已接纳候选</option>{candidates.filter(c => c.version_id && !["activated", "superseded"].includes(c.state)).map(c => <option key={c.id} value={c.id}>{c.title ?? c.version_id} · {names[c.state] ?? c.state}</option>)}</select></label><button>提交新版审核或原稿重提</button>
      </fieldset></form>}
      <form onSubmit={event => submitVersion(event, true)}><fieldset disabled={disabled}>
        <label>待恢复版本<select name="version_id" required><option value="">选择有新有效回执的隔离版本</option>{versions.filter(v => v.allowed_actions?.includes("restore_version_safety") && v.restoration_receipt_id).map(v => <option key={v.id} value={v.id}>版本 {v.version_number} · {v.display_title}</option>)}</select></label><button>提交安全恢复</button>
      </fieldset></form>
      {versions.some(v => v.safety_state === "isolated" && !v.restoration_receipt_id) && <p>隔离版本尚无可用于恢复的新有效扫描回执，请先完成复扫。</p>}
      {document.first_shared_at === null && <p>本人从未共享的私有版本满足条件后直接恢复并留痕。</p>}
    </section>}
    {document?.allowed_actions.includes("open_scope") && document.current_version_id && <form onSubmit={event => submitTargets(event, false)}><fieldset disabled={disabled}>
      <legend>为当前资料申请开放：{document.title}</legend><p>{targetHelp}</p><label>本次开放目标<textarea name="targets" required /></label><button>提交开放申请</button>
    </fieldset></form>}
    <form onSubmit={event => submitTargets(event, true)}><fieldset disabled={disabled}>
      <legend>{batchAction === "open_scope" ? "批量申请开放" : batchAction === "revoke_scope" ? "批量申请撤回" : "批量申请恢复"}</legend>
      <label>批次范围动作<select value={batchAction} onChange={event => { setBatchAction(event.target.value as typeof batchAction); setBatchDocs([]); }}><option value="open_scope">开放范围</option><option value="revoke_scope">撤回范围</option><option value="restore">恢复暂停范围</option></select></label>
      {documents.filter(d => d.allowed_actions.includes(batchAction) && d.current_version_id).map(d => <label className="restart-check" key={d.id}><input type="checkbox" checked={batchDocs.includes(d.id)} onChange={() => setBatchDocs(toggle(batchDocs, d.id))} />批量资料：{d.title}</label>)}
      <p>{targetHelp}</p><label>{batchAction === "open_scope" ? "批次开放目标" : batchAction === "revoke_scope" ? "批次撤回目标" : "批次恢复目标"}<textarea name="targets" required /></label><button disabled={!batchDocs.length}>{batchAction === "open_scope" ? "提交开放批次" : batchAction === "revoke_scope" ? "提交撤回批次" : "提交恢复批次"}</button>
    </fieldset></form>
    <h3>当前可处理</h3><ul>{queue.map(q => <li key={q.id}><button disabled={disabled} onClick={() => void open(q.id)}>{q.action !== "open_scope" && `${actionNames[q.action]} · `}{q.title ?? "待就绪资料"} · {names[q.state] ?? q.state}</button></li>)}</ul>
    <h3>我提交的申请</h3><ul>{submitted.map(q => <li key={q.id}><button disabled={disabled} onClick={() => void open(q.id)}>申请 {q.id} · {names[q.state] ?? q.state}</button></li>)}</ul>
    {selected && <article aria-label="申请详情"><h3>{selected.title ?? "等待处理就绪"}</h3><p>{actionNames[selected.action]} · 申请 {selected.id} · {names[selected.state] ?? selected.state} · 绑定版本 {selected.version_id}</p>
      <p>{selected.ready ? "指定版本已满足本次就绪条件。" : "尚不具备可批准条件，请核对处理状态或审核依据。"}</p>
      {selected.action !== "restore_version_safety" && (selected.content_available ?? selected.ready) && selected.targets.some(t => t.allowed_actions.includes("approve")) && <button disabled={disabled} onClick={() => void execute(newCommand("POST", "/api/v1/document-content-grants", { document_id: selected.document_id, version_id: selected.version_id, purpose: "download" }), true)}>读取审核原件</button>}
      {selected.action === "restore_version_safety" && <p>绑定扫描回执 {selected.scan_receipt_id}；批准前原件保持隔离。</p>}
      <form onSubmit={event => decision(event, false)}><fieldset disabled={disabled}>
        {selected.targets.map(t => <div key={t.id}><label className="restart-check"><input type="checkbox" checked={selection.includes(t.id)} disabled={!t.allowed_actions.includes("approve")} onChange={() => setSelection(toggle(selection, t.id))} />{t.target.kind === "document" ? `${selected.action === "unlist" ? "整份资料" : "整份版本"}（${t.review_route === "department" ? "单部门审核" : t.review_route === "personal" ? "本人直接恢复" : "公司审核"}）` : `${names[t.target.kind]} ${t.target.id ?? ""}`} · {names[t.state] ?? t.state}</label>{selected.action === "restore" && <p>恢复审核责任：{t.review_route === "department" ? "对应部门" : "公司知识管理员"}</p>}{t.decision && <p>决定：{t.decision.decision === "approve" ? "批准" : "驳回"} · 审核人 {t.decision.actor_id} · {t.decision.reason}</p>}</div>)}
        <label>审核决定<select name="decision"><option value="approve">批准</option><option value="reject">驳回</option></select></label>
        <label>审核理由<textarea name="reason" maxLength={2000} /></label><label className="restart-check"><input name="public_checked" type="checkbox" />已核对公开内容及脱敏</label><button disabled={!selection.length}>提交所选目标决定</button>
      </fieldset></form>
      {selected.allowed_actions.includes("withdraw") && <button disabled={disabled} onClick={() => void execute(newCommand("POST", `/api/v1/approval-requests/${selected.id}/withdraw`, {}, selected.revision))}>撤回未生效目标</button>}
    </article>}
    <form onSubmit={event => void queryBatch(event)}><label>批次标识<input name="batch_id" required /></label><button disabled={busy}>查询批次</button></form>
    {batch && <article aria-label="批次反馈"><h3>批次 {batch.id}</h3><p>{names[batch.state] ?? batch.state}</p><p>{Object.entries(batch.counts).map(([key, count]) => `${names[key] ?? key} ${count}`).join(" · ")}</p>
      <form onSubmit={event => decision(event, true)}><fieldset disabled={disabled}>
        {batch.items.map(i => <div key={i.id}><label className="restart-check"><input type="checkbox" checked={batchItems.includes(i.id)} disabled={!i.allowed_actions.includes("approve")} onChange={() => setBatchItems(toggle(batchItems, i.id))} />资料 {i.document_id} → {names[i.target.kind]} {i.target.id ?? ""} · {names[i.state] ?? i.state}</label><p>{names[i.safe_error ?? ""] ?? i.safe_error} {names[batch.item_results?.[i.id] ?? ""] ?? batch.item_results?.[i.id]}</p></div>)}
        <label>批次审核决定<select name="decision"><option value="approve">批准</option><option value="reject">驳回</option></select></label><label>批次审核理由<textarea name="reason" maxLength={2000} /></label><label className="restart-check"><input type="checkbox" name="public_checked" />已核对本批公开内容及脱敏</label><button disabled={!batchItems.length}>提交批次所选决定</button>
      </fieldset></form>
    </article>}
  </section>;
}
