import { useCallback, useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import { sha256 } from "hash-wasm";
import { newCommand, recoveryErrors, RestartApiError } from "./api";
import type { Candidate, Command, ContentAccess, DocumentInfo, Me, RestartClient, Upload } from "./api";

type UploadPlan = { file: File; create: Command; upload?: Upload; bytes?: ArrayBuffer; offset: number; partKeys: Map<number, string>; complete?: Command };
const stages: Record<string, string> = { uploading: "上传中", scanning: "等待或正在扫描", processing: "等待或正在处理", ready: "处理就绪，尚未审核生效", pending_review: "待审核", activated: "本人资料已生效", blocked: "处理受阻", rejected: "已拒收", withdrawn: "已撤回" };
const errors: Record<string, string> = { SCAN_UNAVAILABLE: "扫描暂不可用，原件已隔离。", PROCESSOR_NOT_CONFIGURED: "文件已接纳，解析服务尚未接入。", REJECTED_INFECTED: "扫描确认感染，本次原件已拒收。", CLEANUP_INCOMPLETE: "暂存副本清理尚未完成，可重试清理。", PROCESSING_LIMITED: "解析受限，保留原件，暂停正文搜索和问答。", EXTERNAL_PROCESSING_FORBIDDEN: "当前没有符合资料处理限制的服务。", CANDIDATE_IN_PROGRESS: "该资料已有在途候选，请先处理原候选。", SCAN_REQUIRED: "安全状态已变化，请先完成有效扫描。", OWNER_INACTIVE: "维护账号已停用，处理暂停。" };
Object.assign(errors, { OCR_BUSY: "文字识别服务繁忙，稍后可重试处理。", OCR_TIMEOUT: "文字识别超时，原件已保留，可重试处理。", OCR_UNAVAILABLE: "文字识别服务暂不可用，原件已保留。", OCR_RESPONSE_INVALID: "文字识别结果未通过校验，暂停正文检索。", OCR_INPUT_LIMIT: "图像超出本次识别范围，保留原件，暂停正文检索。", OCR_CONTEXT_CHANGED: "资料权限或任务状态已变化，本次识别结果未采用。", OCR_CONTEXT_REQUIRED: "文字识别缺少有效任务上下文，请重试处理。" });

export function FileWorkbench({ me, client, document, permissionFailure, onLockedChange }: { me: Me; client: RestartClient; document: DocumentInfo | null; permissionFailure: (caught: unknown) => void; onLockedChange?: (locked: boolean) => void }) {
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [candidate, setCandidate] = useState<Candidate | null>(null);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [uncertain, setUncertain] = useState(false);
  const [hasPlan, setHasPlan] = useState(false);
  const [uploadedBytes, setUploadedBytes] = useState(0);
  const [pollPaused, setPollPaused] = useState(false);
  const [candidates, setCandidates] = useState<Candidate[]>([]);
  const plan = useRef<UploadPlan | null>(null);
  const pending = useRef<{ command: Command; download: boolean } | null>(null);
  const epoch = useRef(0);
  const fail = useCallback((caught: unknown) => {
    const code = caught instanceof RestartApiError ? caught.code : "REQUEST_FAILED";
    const unknown = caught instanceof RestartApiError && caught.unconfirmed;
    setUncertain(unknown);
    if (recoveryErrors[code] || ["AUTHENTICATION_REQUIRED", "RESOURCE_NOT_FOUND", "ACCESS_CONTEXT_CHANGED", "ACTION_FORBIDDEN"].includes(code)) { epoch.current += 1; setCandidate(null); setCandidates([]); plan.current = null; pending.current = null; setHasPlan(false); setSelectedFile(null); setUncertain(false); permissionFailure(caught); }
    setMessage(unknown ? "结果尚未确认，请继续原上传或重试原请求。" : errors[code] ?? "操作未完成，请刷新候选核对当前状态。");
  }, [permissionFailure]);
  useEffect(() => { onLockedChange?.(busy || hasPlan || uncertain); }, [busy, hasPlan, uncertain, onLockedChange]);
  async function currentCandidates() {
    if (!document) return;
    const started = epoch.current;
    try { const rows = await client.page<Candidate>(`/api/v1/documents/${document.id}/candidates`); if (started === epoch.current) setCandidates(rows); }
    catch (caught) { if (started === epoch.current) fail(caught); }
  }
  useEffect(() => {
    const started = ++epoch.current; setCandidate(null); setCandidates([]); setPollPaused(false);
    if (document) void client.page<Candidate>(`/api/v1/documents/${document.id}/candidates`).then(rows => { if (started === epoch.current) setCandidates(rows); }).catch(caught => { if (started === epoch.current) fail(caught); });
    return () => { epoch.current += 1; };
  }, [client, me.user_id, me.access_revision, me.context_revision, document, fail]);
  const watching = candidate && ["scanning", "processing"].includes(candidate.state);
  useEffect(() => {
    if (!candidate || !watching || busy || hasPlan || uncertain || pollPaused) return;
    const started = epoch.current;
    let cancelled = false;
    let reading = false;
    const timer = setInterval(() => {
      if (reading || window.document.visibilityState === "hidden") return;
      reading = true;
      void client.request<Candidate>(`/api/v1/candidates/${encodeURIComponent(candidate.id)}`).then(row => {
        if (!cancelled && started === epoch.current) setCandidate(row);
      }).catch(caught => {
        if (!cancelled && started === epoch.current) { setPollPaused(true); fail(caught); }
      }).finally(() => { reading = false; });
    }, 2000);
    return () => { cancelled = true; clearInterval(timer); };
  }, [candidate, watching, busy, hasPlan, uncertain, pollPaused, client, fail]);
  async function continueUpload() {
    const current = plan.current;
    if (!current || busy) return;
    setBusy(true); setMessage("");
    const started = epoch.current;
    try {
      if (!current.upload) {
        const result = await client.fileCommand(current.create);
        current.upload = result.upload ?? undefined;
        if (started === epoch.current) setCandidate(result.candidate);
      }
      if (started !== epoch.current) return;
      if (!current.upload) throw new Error("UPLOAD_NOT_AVAILABLE");
      current.bytes ??= await current.file.arrayBuffer();
      if (started !== epoch.current) return;
      const upload = current.upload;
      while (current.offset < current.bytes.byteLength) {
        const number = Math.floor(current.offset / upload.part_bytes) + 1;
        const part = current.bytes.slice(current.offset, current.offset + upload.part_bytes);
        if (!current.partKeys.has(number)) current.partKeys.set(number, newCommand("PUT", "", {}).key);
        await client.part(upload.id, number, part, await sha256(new Uint8Array(part)), current.partKeys.get(number)!);
        if (started !== epoch.current) return;
        current.offset += part.byteLength;
        setUploadedBytes(current.offset);
      }
      current.complete ??= newCommand("POST", `/api/v1/uploads/${upload.id}/complete`, { sha256: await sha256(new Uint8Array(current.bytes)) }, upload.candidate_revision);
      const result = await client.fileCommand(current.complete);
      if (started !== epoch.current) return;
      plan.current = null; setHasPlan(false); setUncertain(false); setSelectedFile(null);
      if (started === epoch.current) { setCandidate(result.candidate); setMessage("文件已提交，等待安全扫描；接纳与版本生效状态请分别核对。"); }
    } catch (caught) {
      if (started !== epoch.current) return;
      if (!current.upload && caught instanceof RestartApiError && !caught.unconfirmed) { plan.current = null; setHasPlan(false); }
      fail(caught);
    }
    finally { setBusy(false); }
  }
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!selectedFile || plan.current || busy || pending.current) return;
    const data = new FormData(event.currentTarget);
    const update = data.get("update") === "on" && document;
    const suffix = selectedFile.name.split(".").pop()?.toLowerCase();
    const body = { title: String(data.get("title") || selectedFile.name), filename: selectedFile.name, size: selectedFile.size, declared_format: suffix,
      ...(update ? { document_id: document.id } : { initial_processing_policy: data.get("restricted") === "on" }) };
    plan.current = { file: selectedFile, create: newCommand("POST", "/api/v1/uploads", body, update ? document.revision : undefined), offset: 0, partKeys: new Map() };
    setUploadedBytes(0); setPollPaused(false); setHasPlan(true); void continueUpload();
  }
  async function refresh(id: string) {
    const started = ++epoch.current;
    setPollPaused(true);
    if (candidate?.id !== id) setCandidate(null);
    try { const row = await client.request<Candidate>(`/api/v1/candidates/${encodeURIComponent(id)}`); if (started === epoch.current) { setCandidate(row); setPollPaused(false); } }
    catch (caught) { if (started === epoch.current) fail(caught); }
  }
  async function action(command: Command, download = false) {
    if (busy || plan.current || (pending.current && pending.current.command.key !== command.key)) return;
    pending.current = { command, download }; setBusy(true); setMessage("");
    const started = epoch.current;
    try {
      if (download) {
        const access = await client.request<ContentAccess>(command.path, { method: "POST", body: JSON.stringify(command.body), headers: { "Content-Type": "application/json", "Idempotency-Key": command.key } });
        pending.current = null; setUncertain(false);
        const original = await client.original(access.content_url);
        if (started === epoch.current) {
          const url = URL.createObjectURL(original.blob); const anchor = window.document.createElement("a"); anchor.href = url; anchor.download = original.filename; anchor.click(); URL.revokeObjectURL(url);
          setMessage("已读取当前有权原件。");
        }
      } else {
        const result = await client.fileCommand(command); pending.current = null; setUncertain(false);
        if (started === epoch.current) setCandidate(result.candidate);
      }
    } catch (caught) { if (started !== epoch.current) return; if (!(caught instanceof RestartApiError && caught.unconfirmed)) pending.current = null; fail(caught); }
    finally { setBusy(false); }
  }
  const disabled = busy || hasPlan || uncertain;
  return <section className="restart-card" aria-label="文件接纳">
    <h3>文件上传与候选</h3>
    {message && <p role="status">{message}</p>}
    {hasPlan && <button disabled={busy} onClick={() => void continueUpload()}>继续原上传</button>}
    {hasPlan && plan.current && <div className="restart-file-progress"><label>文件传输<progress aria-label="文件传输进度" max={Math.max(1, plan.current.file.size)} value={uploadedBytes} /></label><small>{uploadedBytes.toLocaleString()} / {plan.current.file.size.toLocaleString()} 字节已确认接收；完成后进入安全扫描。</small></div>}
    {hasPlan && candidate && !uncertain && <button disabled={busy} onClick={() => { plan.current = null; setHasPlan(false); void action(newCommand("POST", `/api/v1/candidates/${candidate.id}/withdraw`, {}, candidate.revision)); }}>撤回本次上传</button>}
    {uncertain && pending.current && <button disabled={busy} onClick={() => pending.current && void action(pending.current.command, pending.current.download)}>重试原文件请求</button>}
    <form onSubmit={submit}><fieldset disabled={disabled}>
      <label>上传文件<input type="file" required onChange={event => setSelectedFile(event.target.files?.[0] ?? null)} /></label>
      <label>候选标题<input name="title" maxLength={512} /></label>
      <label><input type="checkbox" name="restricted" />禁止向不符合限制的外部服务处理</label>
      {document?.allowed_actions.includes("upload") && <label><input type="checkbox" name="update" />作为当前资料的新版本</label>}
      <button>提交文件</button>
    </fieldset></form>
    <form onSubmit={event => { event.preventDefault(); void refresh(String(new FormData(event.currentTarget).get("candidate_id"))); }}><label>候选引用标识<input name="candidate_id" required /></label><button disabled={busy}>查询候选状态</button></form>
    {document && <button disabled={disabled} onClick={() => void currentCandidates()}>查看当前资料候选</button>}
    {candidates.length > 0 && <ul>{candidates.map(row => <li key={row.id}><button disabled={busy} onClick={() => void refresh(row.id)}>{row.title ?? "文件候选"} · {stages[row.state] ?? row.state}</button></li>)}</ul>}
    {candidate && <article><h4>{candidate.title ?? "文件候选"}</h4><p role="status">状态：{stages[candidate.state] ?? candidate.state}</p>
      <ol className="restart-processing-steps" aria-label="文件处理进度">
        <li data-complete={Boolean(candidate.version_id) || ["scanning", "processing", "ready", "pending_review", "activated", "rejected"].includes(candidate.state)}>1 · 接收原件</li>
        <li data-complete={candidate.scan_state === "passed"}>2 · 安全扫描</li>
        <li data-complete={["ready", "complete"].includes(candidate.processing_state ?? "")}>3 · 解析与文字识别</li>
      </ol>
      {watching && !pollPaused && <p className="restart-processing-note">处理状态自动更新，离开页面后后台任务继续执行。</p>}
      {pollPaused && candidate && <p role="status">状态更新已暂停，请点击“刷新候选”核对；不会自动重新上传或重试处理。</p>}
      <p>安全状态：{candidate.scan_state === "passed" ? "扫描通过" : candidate.scan_state === "isolated" ? "已安全隔离" : "尚不可放行"}</p>
      <p>处理状态：{({ queued: "等待处理", running: "处理中", ready: "处理就绪", complete: "处理完成", limited: "处理受限", failed: "处理失败", cancelled: "已取消" } as Record<string, string>)[candidate.processing_state ?? ""] ?? "尚无处理完成回执"}；版本审核：{candidate.state === "pending_review" ? "待审核" : candidate.state === "activated" ? "已生效" : "尚未生效或无需发布审核"}</p>
      {candidate.safe_error && <p>{errors[candidate.safe_error] ?? "处理尚未完成，请核对或重试。"}</p>}
      {candidate.cleanup_state === "retry_wait" && <p>暂存清理尚未完成。</p>}
      {candidate.cleanup_state === "pending" && <p>暂存副本等待清理，尚未确认完成。</p>}
      {candidate.scan_evidence_kind === "test" && <p>测试扫描回执，仅用于流程验证。</p>}
      {candidate.processing_evidence_kind === "test" && <p>测试处理结果，不代表真实解析或 OCR。</p>}
      <button disabled={busy} onClick={() => void refresh(candidate.id)}>刷新候选</button>
      {candidate.allowed_actions.includes("retry") && <>{(["scan", "processing", "cleanup"] as const).map(stage => <button key={stage} disabled={disabled} onClick={() => void action(newCommand("POST", `/api/v1/candidates/${candidate.id}/retry`, { stage }, candidate.revision))}>{({ scan: "重新扫描", processing: "重试处理", cleanup: "重试临时清理" })[stage]}</button>)}</>}
      {candidate.allowed_actions.includes("withdraw") && <button disabled={busy || uncertain} onClick={() => void action(newCommand("POST", `/api/v1/candidates/${candidate.id}/withdraw`, {}, candidate.revision))}>撤回候选</button>}
      {candidate.version_id && candidate.scan_state === "passed" && <button disabled={disabled} onClick={() => void action(newCommand("POST", "/api/v1/document-content-grants", { document_id: candidate.document_id, version_id: candidate.version_id, purpose: "download" }), true)}>读取候选原件</button>}
    </article>}
  </section>;
}
