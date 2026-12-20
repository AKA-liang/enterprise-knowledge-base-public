import { useCallback, useEffect, useRef, useState } from "react";
import { isContextFailure, newCommand, recoveryErrors, RestartApiError } from "./api";
import type { BusinessObject, BusinessPage, BusinessRecord, BusinessType, Command, ContentAccess, CustomerFields, DocumentInfo, Me, RestartClient, SourceConnection, SourceSync } from "./api";
import { PublicationWorkbench } from "./PublicationWorkbench";

const fieldLabels: Record<string, string> = { name: "项目名称", status: "状态", owner: "负责人", progress: "进度（来源原值）", private_note: "内部备注", attachments: "附件", source_name: "来源名称", business_key: "业务编号", source_version: "来源版本", source_updated_at: "来源更新时间", synced_at: "同步就绪时间" };
const states: Record<string, string> = { accepted: "已接收", processing: "处理中", effective: "已生效", pending_review: "就绪待审核", pending_restore: "就绪待确认恢复", retry_wait: "异常，等待重试", failed: "失败", unlisted: "来源已删除或作废", superseded: "已被后续版本替代", ambiguous_order: "顺序不明确，未生效", available: "可查询", unavailable: "停止查询" };
const messages: Record<string, string> = { CUSTOMER_FIELDS_UNAVAILABLE: "该业务类型暂无客户可用字段，暂不可查询。", BUSINESS_FIELD_FORBIDDEN: "所选字段当前不可查询、筛选或排序，请重新选择。", SOURCE_NOT_RETRYABLE: "当前事件不可重试，请先核对同步状态。", SOURCE_EVENT_SUPERSEDED: "已有更新的来源状态，旧事件不能恢复资料。", SOURCE_REJECTED: "原件未通过接纳，需要来源提供新版本。", BUSINESS_RESTORE_NOT_READY: "来源尚未重新有效或快照未就绪，不能恢复查询。", ETAG_MISMATCH: "状态已变化，请刷新后重新核对。", TARGET_INVALID: "授权目标已停用或不可用。", SOURCE_CANDIDATE_SUPERSEDED: "已有新的就绪版本，请刷新后审核最新版本。" };

export function BusinessRecordCard({ record, onResolve, onAttachment, disabled = false }: { record: BusinessRecord; onResolve?: () => void; onAttachment?: (documentId: string, versionId: string) => void; disabled?: boolean }) {
  return <article className="restart-card restart-business-record" aria-label="原始业务记录">
    <h3>{String(record.allowed_fields.name ?? "原始业务记录")}</h3>
    <dl>{Object.entries({ ...record.allowed_fields, ...record.allowed_provenance }).map(([key, value]) => <div key={key}><dt>{fieldLabels[key] ?? key}</dt><dd>{value === null ? "（空值）" : String(value)}</dd></div>)}</dl>
    {record.newer_version_available && <p>已有新版，当前展示引用时的原始版本。</p>}
    {record.sync_error && <p role="status">来源同步异常，当前展示最后成功且仍有权访问的数据。</p>}
    {(record.document_links ?? []).map(link => onAttachment ? <button key={`${link.field_code}:${link.document_id}`} disabled={disabled} onClick={() => onAttachment(link.document_id, link.version_id)}>{link.title} · 下载附件</button> : <p key={link.document_id}>{link.title} · 附件请在业务记录页按当前权限下载</p>)}
    {onResolve && <button disabled={disabled} onClick={onResolve}>核验记录来源</button>}
  </article>;
}

export function BusinessWorkbench({ me, client, permissionFailure, onLockedChange }: { me: Me; client: RestartClient; permissionFailure: (caught: unknown) => void; onLockedChange?: (value: boolean) => void }) {
  const admin = me.capabilities.includes("business.manage");
  const [page, setPage] = useState<BusinessPage | null>(null);
  const [preview, setPreview] = useState<BusinessRecord | null>(null);
  const [objects, setObjects] = useState<BusinessObject[]>([]);
  const [types, setTypes] = useState<BusinessType[]>([]);
  const [connections, setConnections] = useState<SourceConnection[]>([]);
  const [syncs, setSyncs] = useState<SourceSync[]>([]);
  const [selected, setSelected] = useState<BusinessObject | null>(null);
  const [fields, setFields] = useState<CustomerFields | null>(null);
  const [allowed, setAllowed] = useState<string[]>([]);
  const [targets, setTargets] = useState("");
  const [targetKind, setTargetKind] = useState("company");
  const [filterField, setFilterField] = useState("");
  const [filterValue, setFilterValue] = useState("");
  const [orderField, setOrderField] = useState("");
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const [unknown, setUnknown] = useState(false);
  const [reviewDocument, setReviewDocument] = useState<DocumentInfo | null>(null);
  const [reviewLocked, setReviewLocked] = useState(false);
  const epoch = useRef(0);
  const busyRef = useRef(false);
  const pending = useRef<{ command: Command; download?: boolean } | null>(null);
  const clear = useCallback(() => { epoch.current += 1; setPage(null); setPreview(null); setObjects([]); setTypes([]); setConnections([]); setSyncs([]); setSelected(null); setFields(null); setAllowed([]); setTargets(""); setReviewDocument(null); }, []);
  const fail = useCallback((caught: unknown) => {
    const code = caught instanceof RestartApiError ? caught.code : "REQUEST_FAILED";
    if (isContextFailure(caught)) { clear(); permissionFailure(caught); }
    if (code === "CUSTOMER_FIELDS_UNAVAILABLE" || code === "BUSINESS_FIELD_FORBIDDEN") { setPage(null); setPreview(null); }
    setNotice(recoveryErrors[code] ?? messages[code] ?? "操作未完成，请重新读取当前状态。");
  }, [clear, permissionFailure]);
  useEffect(() => client.subscribeContextFailure(fail), [client, fail]);
  useEffect(() => { onLockedChange?.(busy || unknown || reviewLocked); }, [busy, unknown, reviewLocked, onLockedChange]);
  useEffect(() => () => { epoch.current += 1; onLockedChange?.(false); }, [onLockedChange]);
  const load = useCallback(async (started: number) => {
    if (!admin) return;
    const result = await Promise.all([client.page<BusinessObject>("/api/v1/business/objects"), client.page<BusinessType>("/api/v1/business/object-types"), client.page<SourceConnection>("/api/v1/source-connections"), client.page<SourceSync>("/api/v1/source-sync-runs")]);
    if (started === epoch.current) { setObjects(result[0]); setTypes(result[1]); setConnections(result[2]); setSyncs(result[3]); setSelected(old => result[0].find(o => o.id === old?.id) ?? null); }
  }, [admin, client]);
  useEffect(() => { const started = epoch.current; void load(started).catch(fail); }, [load, fail]);
  async function task(work: (started: number) => Promise<void>) {
    if (busyRef.current || reviewLocked) return;
    busyRef.current = true; setBusy(true); setNotice(""); const started = epoch.current;
    try { await work(started); } catch (caught) { if (started === epoch.current) fail(caught); }
    finally { busyRef.current = false; setBusy(false); }
  }
  async function execute(value: { command: Command; download?: boolean }, started: number) {
    pending.current = value;
    try {
      const c = value.command;
      const result = await client.request<ContentAccess>(c.path, { method: c.method, body: JSON.stringify(c.body), headers: { "Content-Type": "application/json", "Idempotency-Key": c.key, ...(c.revision === undefined ? {} : { "If-Match": `"v${c.revision}"` }) } });
      if (started !== epoch.current) return;
      pending.current = null; setUnknown(false); setPreview(null); setPage(null);
      if (value.download) {
        const original = await client.original(result.content_url);
        if (started !== epoch.current) return;
        const url = URL.createObjectURL(original.blob); const link = document.createElement("a"); link.href = url; link.download = original.filename; link.click(); URL.revokeObjectURL(url);
      } else { setNotice("操作已生效，记录内容请按当前权限重新查询。"); setFields(null); await load(started); }
    } catch (caught) {
      if (caught instanceof RestartApiError && caught.unconfirmed && started === epoch.current) { setUnknown(true); setNotice("提交结果未确认，设置已冻结，请重试原请求核对。"); }
      else { pending.current = null; setUnknown(false); throw caught; }
    }
  }
  const disabled = busy || unknown || reviewLocked;
  function change(command: Command) { void task(started => execute({ command }, started)); }
  function attachment(documentId: string, versionId: string) { void task(started => execute({ command: newCommand("POST", "/api/v1/document-content-grants", { document_id: documentId, version_id: versionId, purpose: "current" }), download: true }, started)); }
  function query(cursor?: string | null) {
    void task(async started => {
      setPage(null); setPreview(null);
      const result = await client.request<BusinessPage>("/api/v1/business/record-queries", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ limit: 20, cursor: cursor ?? null, filters: filterField ? [{ field: filterField, op: "contains", value: filterValue }] : [], sort: orderField ? { field: orderField } : null }) });
      if (started === epoch.current) setPage(result);
    });
  }
  const keys = [...new Set(page?.items.flatMap(r => [...Object.keys(r.allowed_fields), ...Object.keys(r.allowed_provenance)]) ?? [])];
  return <section aria-label="业务记录与来源"><h2>原始业务记录</h2><p>仅查询当前获授权对象的来源原值。统计计算交由调用方智能体完成。</p>
    {notice && <p role="alert">{notice}</p>}
    <fieldset className="restart-business-query" disabled={disabled}><label>筛选字段<select value={filterField} onChange={e => setFilterField(e.target.value)}><option value="">不筛选</option>{keys.map(k => <option key={k} value={k}>{fieldLabels[k] ?? k}</option>)}</select></label><label>包含内容<input value={filterValue} onChange={e => setFilterValue(e.target.value)} /></label><label>排序字段<select value={orderField} onChange={e => setOrderField(e.target.value)}><option value="">默认顺序</option>{keys.map(k => <option key={k} value={k}>{fieldLabels[k] ?? k}</option>)}</select></label><button onClick={() => query()}>查询原始记录</button></fieldset>
    {page && <section aria-label="业务查询结果">{!page.items.length && <p>当前授权范围没有可查询记录。</p>}{page.items.map(r => <BusinessRecordCard key={r.record_ref} record={r} disabled={disabled} onAttachment={attachment} onResolve={() => void task(async started => { setPreview(null); const result = await client.request<BusinessRecord>(`/api/v1/business/references/${r.record_ref}/resolve`, { method: "POST" }); if (started === epoch.current) setPreview(result); })} />)}{page.next_cursor && <button disabled={disabled} onClick={() => query(page.next_cursor)}>下一页原始记录</button>}</section>}
    {preview && <aside aria-label="业务来源核验"><BusinessRecordCard record={preview} onAttachment={attachment} disabled={disabled} /></aside>}
    {admin && <><h2>业务对象与来源管理</h2><button disabled={disabled} onClick={() => void task(load)}>刷新业务与同步状态</button><p>治理目录不自动授予原始记录访问权。客户字段清单与对象授权分别生效。</p>
      <label>业务对象<select disabled={disabled} value={selected?.id ?? ""} onChange={e => { const obj = objects.find(o => o.id === e.target.value) ?? null; setSelected(obj); setTargets(obj?.grants.map(g => `${g.kind}${g.id ? `:${g.id}` : ""}`).join("\n") ?? ""); }}><option value="">选择对象</option>{objects.map(o => <option key={o.id} value={o.id}>{types.find(t => t.id === o.type_id)?.code} · {o.id} · {states[o.query_state]}</option>)}</select></label>
      {selected && <fieldset disabled={disabled}><legend>对象授权与处理限制</legend><p>当前：{states[selected.query_state]}</p><label>新增授权类别<select value={targetKind} onChange={e => setTargetKind(e.target.value)}>{[["company", "全公司"], ["department", "直接部门成员"], ["employee", "指定员工"], ["customer_unit", "客户单位"], ["customer_account", "客户账号"]].map(([v, l]) => <option key={v} value={v}>{l}</option>)}</select></label><form onSubmit={e => { e.preventDefault(); const id = String(new FormData(e.currentTarget).get("target_id") ?? "").trim(); const line = targetKind + (targetKind === "company" ? "" : `:${id}`); setTargets(old => [old, line].filter(Boolean).join("\n")); }}><label>目标引用标识<input name="target_id" required={targetKind !== "company"} disabled={targetKind === "company"} /></label><button>加入授权清单</button></form><label>完整授权清单（清空后保存即撤销全部）<textarea value={targets} onChange={e => setTargets(e.target.value)} /></label><button onClick={() => { const values = targets.split(/\r?\n/).map(v => v.trim()).filter(Boolean).map(v => { const [kind, id] = v.split(":"); return { kind, id: id || null }; }); change(newCommand("PUT", `/api/v1/business/objects/${selected.id}/grants`, { targets: values }, selected.revision)); }}>保存完整授权</button>
        <button onClick={() => change(newCommand("PATCH", `/api/v1/business/objects/${selected.id}/processing-policy`, { external_processing_forbidden: !selected.external_processing_forbidden }, selected.revision))}>{selected.external_processing_forbidden ? "允许符合当前设置的模型处理" : "禁止外部模型处理"}</button>
        {selected.query_state === "pending_restore" && <button onClick={() => change(newCommand("POST", `/api/v1/business/objects/${selected.id}/query-restorations`, {}, selected.revision))}>确认按当前授权恢复查询</button>}
      </fieldset>}
      <fieldset disabled={disabled}><legend>按业务类型配置客户字段</legend><label>业务类型<select value={fields?.type_id ?? ""} onChange={e => { const id = e.target.value; setFields(null); setAllowed([]); if (id) void task(async started => { const value = await client.request<CustomerFields>(`/api/v1/business/object-types/${id}/customer-fields`); if (started === epoch.current) { setFields(value); setAllowed(value.allowed_field_codes); } }); }}><option value="">选择类型</option>{types.map(t => <option key={t.id} value={t.id}>{t.code}</option>)}</select></label>{fields && <>{Object.keys(types.find(t => t.id === fields.type_id)?.field_registry ?? {}).map(k => <label key={k}><input type="checkbox" checked={allowed.includes(k)} onChange={e => setAllowed(old => e.target.checked ? [...old, k] : old.filter(v => v !== k))} />{fieldLabels[k] ?? k}</label>)}<p>清单为空时，客户业务查询明确拒绝。来源名称、业务编号和时间也须单独允许。</p><button onClick={() => change(newCommand("PUT", `/api/v1/business/object-types/${fields.type_id}/customer-fields`, { allowed_field_codes: allowed }, fields.revision))}>保存客户字段清单</button></>}</fieldset>
      <section aria-label="来源连接状态"><h3>来源连接</h3>{connections.map(c => <p key={c.id}>{c.name} · 最近成功获取：{c.last_poll_success_at ?? "尚未获取"}{c.safe_error ? " · 获取异常，保留最后成功数据并重试" : ""}</p>)}</section>
      <section aria-label="来源同步记录"><h3>同步与生效</h3>{syncs.map(s => <article className="restart-card" key={s.id}><strong>{s.source_version_key} · {states[s.state] ?? s.state}</strong><p>接收：{s.received_at}<br />来源更新：{s.source_updated_at}<br />就绪：{s.ready_at ?? "未就绪"}<br />生效：{s.effective_at ?? "未生效"}<br />最近成功同步：{s.last_success_at ?? "无"}</p>{s.safe_error && <p>同步存在异常，当前状态请以上方生效记录为准。</p>}{s.state === "retry_wait" && <button disabled={disabled} onClick={() => change(newCommand("POST", `/api/v1/source-sync-runs/${s.id}/retry`, {}, s.revision))}>重试原来源事件</button>}{s.document_id && <button disabled={disabled} onClick={() => void task(async started => { const doc = await client.request<DocumentInfo>(`/api/v1/documents/${s.document_id}`); if (started === epoch.current) setReviewDocument(doc); })}>管理此来源资料的开放与审核</button>}</article>)}</section>
      {reviewDocument && <PublicationWorkbench me={me} client={client} documents={[reviewDocument]} document={reviewDocument} permissionFailure={fail} onLockedChange={setReviewLocked} onChanged={async () => { const started = epoch.current; const doc = await client.request<DocumentInfo>(`/api/v1/documents/${reviewDocument.id}`); if (started === epoch.current) setReviewDocument(doc); await load(started); }} />}
    </>}
    {unknown && <button disabled={busy} onClick={() => pending.current && void task(started => execute(pending.current!, started))}>重试原业务请求</button>}
  </section>;
}
