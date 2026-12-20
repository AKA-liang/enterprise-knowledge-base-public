import { useEffect, useRef, useState } from "react";
import { newCommand, recoveryErrors, restartClient, RestartApiError } from "./api";
import type { Command, DocumentInfo, Handover, IsolationPlan, ManagedBackup, Me, PurgeResult, RecoveryRun, RestartClient } from "./api";

const names: Record<string, string> = {
  pending: "待处理", purging: "正在清除", retry_wait: "等待重试", complete: "已核验完成",
  intervention_required: "需运维接入清除层", unassessed: "备份范围尚未核清", isolated_dirty: "隔离待退役",
  overdue: "已逾期，需处置", isolated: "隔离中", cancelled: "已取消", superseded: "已被新事件替代",
  purge_committed: "清除事实已提交", ineligible: "已不符合条件", assigned: "已接管",
  creating: "备份未完成", available: "可用于隔离恢复", retired: "已退役", isolated_restore: "隔离恢复中",
  facts_loaded: "事实已加载", replaying: "事实重放中", verifying: "核验中", ready_to_open: "等待当前身份核验",
  open: "已通过开放核验", blocked: "已封锁",
};
const label = (state: string) => names[state] ?? state;

export function PersonalLifecycleWorkbench({ me, document, client = restartClient, onChanged, openDocument, permissionFailure, onLockedChange }: {
  me: Me; document: DocumentInfo | null; client?: RestartClient; onChanged: () => Promise<void>;
  openDocument: (id: string) => Promise<void>; permissionFailure?: (caught: unknown) => void; onLockedChange?: (locked: boolean) => void;
}) {
  const [results, setResults] = useState<PurgeResult[]>([]);
  const [plans, setPlans] = useState<IsolationPlan[]>([]);
  const [handovers, setHandovers] = useState<Handover[]>([]);
  const [backups, setBackups] = useState<ManagedBackup[]>([]);
  const [runs, setRuns] = useState<RecoveryRun[]>([]);
  const [confirmed, setConfirmed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [unknown, setUnknown] = useState(false);
  useEffect(() => { onLockedChange?.(busy || unknown); }, [busy, unknown, onLockedChange]);
  const [error, setError] = useState("");
  const pending = useRef<Command | null>(null);
  const epoch = useRef(0);
  const personal = me.capabilities.includes("personal_purge.results");
  const operations = me.capabilities.includes("personal_purge.operations");
  const handoverAccess = me.capabilities.includes("maintenance.handovers");
  const recovery = me.capabilities.includes("recovery.operations");
  useEffect(() => {
    epoch.current += 1; setResults([]); setPlans([]); setHandovers([]); setBackups([]); setRuns([]); setError("");
    return () => { epoch.current += 1; };
  }, [me.user_id, me.access_revision, me.context_revision]);
  // Selection changes must clear confirmation without changing an uncertain command.
  useEffect(() => { setConfirmed(false); }, [document?.id, document?.revision]);
  function failed(caught: unknown) {
    const code = caught instanceof RestartApiError ? caught.code : "REQUEST_FAILED";
    setResults([]); setPlans([]); setHandovers([]); setBackups([]); setRuns([]);
    setError(recoveryErrors[code] ?? ({ ETAG_MISMATCH: "资料已变化，请刷新核对后再确认清除。", PRIVATE_PURGE_INELIGIBLE: "该资料曾开放或不属于个人资料，不能特殊清除。", RESOURCE_NOT_FOUND: "回执不存在或当前无权查看。", AUTHENTICATION_REQUIRED: "账号已失效，请重新登录。" } as Record<string, string>)[code] ?? "操作未完成，请核对当前状态。");
    permissionFailure?.(caught);
  }
  async function read<T>(path: string, apply: (rows: T[]) => void) {
    const started = epoch.current; setError(""); setBusy(true);
    try { const rows = await client.page<T>(path); if (started === epoch.current) apply(rows); }
    catch (caught) { if (started === epoch.current) failed(caught); }
    finally { setBusy(false); }
  }
  async function execute(command: Command) {
    if (busy || (pending.current && pending.current.key !== command.key)) return;
    pending.current = command; setBusy(true); setError(""); const started = epoch.current;
    try {
      const result = await client.purgeCommand(command);
      pending.current = null; setUnknown(false); setConfirmed(false);
      if (started === epoch.current) { setResults([result.purge]); await onChanged(); }
    } catch (caught) {
      if (started !== epoch.current) return;
      if (caught instanceof RestartApiError && (caught.unconfirmed || caught.operationId)) {
        setUnknown(true); setError("清除结果尚未确认，请核对原请求；不能改投另一份资料。");
      } else { pending.current = null; setUnknown(false); if (started === epoch.current) failed(caught); }
    } finally { setBusy(false); }
  }
  const disabled = busy || unknown;
  if (!personal && !operations && !handoverAccess && !recovery) return null;
  return <section className="restart-card restart-personal" aria-label="离职接管与个人清除">
    <h3>离职接管与个人清除</h3>
    {error && <p role="alert">{error}</p>}
    {unknown && <button disabled={busy} onClick={() => pending.current && void execute(pending.current)}>核对原清除请求</button>}
    {document?.allowed_actions.includes("private_purge") && <form onSubmit={event => {
      event.preventDefault(); if (confirmed && !disabled) void execute(newCommand("POST", `/api/v1/documents/${document.id}/private-purge`, { confirmed: true }, document.revision));
    }}><fieldset disabled={disabled}><legend>清除本人的从未开放资料</legend>
      <p>立即阻止读取和写入，并清除所有版本及原件。相关受管备份最迟在生效后 30 天内完成清除或整份退役。</p>
      <label className="restart-check"><input type="checkbox" checked={confirmed} onChange={event => setConfirmed(event.target.checked)} />我确认永久清除当前资料及全部版本</label>
      <button disabled={!confirmed}>确认个人特殊清除</button>
    </fieldset></form>}
    <div className="restart-actions">
      {personal && <button disabled={disabled} onClick={() => void read<PurgeResult>("/api/v1/my/purge-results", setResults)}>本人的清除回执</button>}
      {operations && <><button disabled={disabled} onClick={() => void read<PurgeResult>("/api/v1/admin/purge-operations", setResults)}>清除运维回执</button><button disabled={disabled} onClick={() => void read<IsolationPlan>("/api/v1/admin/personal-isolation-plans", setPlans)}>90 天隔离计划</button></>}
      {handoverAccess && <button disabled={disabled} onClick={() => void read<Handover>("/api/v1/maintenance-handovers", setHandovers)}>当前范围接管队列</button>}
      {recovery && <><button disabled={disabled} onClick={() => void read<ManagedBackup>("/api/v1/admin/managed-backups", setBackups)}>受管备份回执</button><button disabled={disabled} onClick={() => void read<RecoveryRun>("/api/v1/admin/recovery-runs", setRuns)}>恢复核验回执</button></>}
    </div>
    {results.map(row => <article key={row.id} aria-label={`清除回执 ${row.id}`}>
      <h4>清除回执 {row.id}</h4><p>资料标识 {row.document_id}</p>
      <p>生效时间 {row.effective_at} · 备份最晚截止 {row.backup_deadline_at}</p>
      <p>运行层：{label(row.runtime_state)}；备份层：{label(row.backup_state)}；{row.complete ? "全部核验完成" : "仍有未完成项"}</p>
      {row.overdue && <p role="alert">备份清除已逾期，截止时间不变，请联系运维处置。</p>}
      {row.safe_error && <p>处理码：{row.safe_error}</p>}
      <ul>{row.steps.map(step => <li key={step.id}>{({ originals: "原件", intake: "上传临时文件", metadata: "资料元数据" } as Record<string, string>)[step.layer] ?? step.layer}：{label(step.state)} · 第 {step.attempt} 次核验</li>)}</ul>
      <button disabled={disabled} onClick={() => { const started = epoch.current; void client.request<PurgeResult>(`/api/v1/purge-operations/${row.id}`).then(value => { if (started === epoch.current) setResults(previous => previous.map(old => old.id === value.id ? value : old)); }).catch(caught => { if (started === epoch.current) failed(caught); }); }}>刷新此清除回执</button>
      {row.retryable && <button disabled={disabled} onClick={() => void execute(newCommand("POST", `/api/v1/purge-operations/${row.id}/retry`, {}))}>重试此清除回执</button>}
    </article>)}
    <ul>{plans.map(plan => <li key={plan.id}>资料标识 {plan.document_id} · 事件 {plan.status_event_id} · {label(plan.state)} · 隔离起点 {plan.effective_at} · 到期 {plan.due_at}</li>)}</ul>
    {plans.length > 0 && <p>每次实际停用或离职状态变更重新计时；重复提交相同状态不产生新事件。及时恢复有效状态只取消对应隔离计划。</p>}
    <ul>{handovers.map(row => <li key={row.id}>{row.title ?? row.document_id} · {label(row.state)} <button disabled={disabled} onClick={() => void openDocument(row.document_id).catch(failed)}>查看并分配维护人</button></li>)}</ul>
    <ul>{backups.map(row => <li key={row.id}>备份 {row.id} · {label(row.state)} · 建立于 {row.captured_at} · 事实序号 {row.fact_sequence}</li>)}</ul>
    <ul>{runs.map(row => <li key={row.id}>恢复 {row.id} · {label(row.state)} · 已重放 {row.fact_sequence} · 已核验 {row.verified_sequence}{row.safe_error && ` · ${row.safe_error}`}</li>)}</ul>
    {recovery && <p>恢复须先写入独立隔离目标，由运维完成当前事实重放和身份核验；存在未核验项时业务访问保持封锁。</p>}
  </section>;
}
