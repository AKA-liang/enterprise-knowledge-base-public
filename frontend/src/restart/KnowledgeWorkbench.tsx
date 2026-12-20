import { useCallback, useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import { ArrowUp, BookOpen, ChevronDown, Copy, FileSearch, Globe2, History, Search, ShieldCheck, Sparkles } from "lucide-react";
import { isContextFailure, newCommand, recoveryErrors, RestartApiError } from "./api";
import type { ChatRun, Command, ContentAccess, Conversation, RestartClient, SearchHit, SearchPage, SourceAnchor, SourcePreview } from "./api";
import type { BusinessRecord } from "./api";
import { BusinessRecordCard } from "./BusinessWorkbench";
import { WebWorkbench } from "./WebWorkbench";

const messages: Record<string, string> = {
  MODEL_NOT_CONFIGURED: "问答模型尚未配置，请联系管理员。",
  MODEL_UNAVAILABLE: "模型请求未完成，请核对当前结果。",
  MODEL_RESPONSE_INVALID: "模型未返回完整、有效且关联证据的回答。",
  MODEL_RESULT_UNCONFIRMED: "模型调用结果未确认，系统不会自动重复调用。",
  CUSTOMER_FIELDS_UNAVAILABLE: "该业务类型暂无客户可用字段，暂不可查询。",
  BUSINESS_QUERY_FORBIDDEN: "当前入口不能查询业务记录。",
  DOCUMENT_NOT_READY: "所选资料尚未完成解析，不能扩大范围继续提问。",
  EXTERNAL_PROCESSING_FORBIDDEN: "所选资料含禁止外发内容，当前没有符合限制的模型服务。请主动调整范围后重提。",
  INDEX_CONTENT_UNVERIFIED: "解析工件校验未通过，请先修复处理结果。",
  ACCESS_CONTEXT_CHANGED: "权限或资料已变化，旧结果已撤下，请重新查询。",
  RESOURCE_NOT_FOUND: "资料已不可访问，旧结果已撤下。",
  VISITOR_SESSION_REQUIRED: "访客会话已失效，请重新开始查询。",
  WEB_NOT_CONFIGURED: "联网服务尚未配置，请联系管理员。",
  WEB_UNAVAILABLE: "本次网络检索未完成，没有生成部分来源的回答。",
  WEB_QUERY_LIMIT: "联网问题超过 128 字，请主动填写本次检索关键词。",
  WEB_SEARCH_FORBIDDEN: "当前账号不能使用联网功能。",
  WEB_RESULT_UNCONFIRMED: "本次网络检索结果未确认，不会自动重复调用。",
};
const states: Record<string, string> = {
  queued: "问答已受理，等待执行", running: "正在生成有依据的回答",
  completed: "回答完成", evidence_insufficient: "当前资料不足以支持回答，请自行补充资料或调整范围。",
  unsupported_calculation: "本知识库只读取已保存的原始值，统计计算请交给调用方智能体。",
  context_changed: "权限、版本或处理限制已变化，本次回答已停止。", failed: "本次问答未完成。",
};

function location(anchor: SourceAnchor | null | undefined) {
  if (!anchor) return "文件名命中";
  if (anchor.kind === "spreadsheet") return `工作表 ${anchor.sheet} · ${anchor.cell_range}`;
  if (anchor.kind === "pdf_page") return `PDF 第 ${anchor.page} 页`;
  if (anchor.kind === "slide") return `第 ${anchor.slide} 张幻灯片`;
  if (anchor.kind === "image_region") return `原图区域 ${anchor.bbox?.join(", ")}`;
  return `第 ${anchor.paragraph_start} 段${anchor.block_path ? ` · ${anchor.block_path}` : ""}`;
}

function Cells({ value }: { value: unknown }) {
  if (!value || typeof value !== "object" || !("cells" in value) || !Array.isArray(value.cells)) return null;
  return <table aria-label="原文件保存值"><tbody><tr>{value.cells.map((cell: Record<string, unknown>, i: number) => <td key={i}>
    {String(cell.display_text ?? "") || <span aria-label="空单元格">（空）</span>}
    {cell.address != null && <small>{String(cell.address)}</small>}
    {cell.formula != null && <small>公式：{String(cell.formula)}{cell.cached_result_state === "missing" ? " · 缺少已保存结果" : " · 只读文件保存值"}</small>}
  </td>)}</tr></tbody></table>;
}

export function KnowledgeWorkbench({ client, permissionFailure, ensureActor, onLockedChange, publicMode = false, allowWeb = false }: {
  client: RestartClient; permissionFailure?: (caught: unknown) => void;
  ensureActor?: () => Promise<void>; onLockedChange?: (locked: boolean) => void;
  publicMode?: boolean;
  allowWeb?: boolean;
}) {
  const base = publicMode ? "/api/v1/public/knowledge" : "/api/v1/knowledge";
  const [query, setQuery] = useState("");
  const [matchMode, setMatchMode] = useState("natural");
  const [question, setQuestion] = useState("");
  const [selectionMode, setSelectionMode] = useState<"authorized" | "documents">("authorized");
  const [sourceMode, setSourceMode] = useState<"auto" | "documents" | "business">("auto");
  const [webEnabled, setWebEnabled] = useState(false);
  const [webKeywords, setWebKeywords] = useState("");
  const [webLocked, setWebLocked] = useState(false);
  const webActivity = useCallback((locked: boolean) => setWebLocked(locked), []);
  const [businessPreview, setBusinessPreview] = useState<BusinessRecord | null>(null);
  const [selected, setSelected] = useState<Record<string, string>>({});
  const [page, setPage] = useState<SearchPage | null>(null);
  const [run, setRun] = useState<ChatRun | null>(null);
  const [history, setHistory] = useState<ChatRun[]>([]);
  const [conversations, setConversations] = useState<Conversation[]>([]);
  const [preview, setPreview] = useState<SourcePreview | null>(null);
  const [image, setImage] = useState<string | null>(null);
  const [imageSize, setImageSize] = useState<[number, number] | null>(null);
  const [busy, setBusy] = useState(false);
  const [unknown, setUnknown] = useState(false);
  const [expiredPending, setExpiredPending] = useState(false);
  const [notice, setNotice] = useState("");
  const [searching, setSearching] = useState(false);
  const [searchSeconds, setSearchSeconds] = useState<number | null>(null);
  const epoch = useRef(0);
  const pending = useRef<Command | null>(null);
  const imageRef = useRef<string | null>(null);
  const busyRef = useRef(false);
  const clearImage = useCallback(() => {
    if (imageRef.current) URL.revokeObjectURL(imageRef.current);
    imageRef.current = null; setImage(null); setImageSize(null);
  }, []);
  const clearContent = useCallback(() => {
    epoch.current += 1;
    setPage(null); setRun(null); setHistory([]); setConversations([]); setPreview(null); setBusinessPreview(null); setSelected({}); clearImage();
  }, [clearImage]);
  const fail = useCallback((caught: unknown) => {
    const code = caught instanceof RestartApiError ? caught.code : "REQUEST_FAILED";
    if (isContextFailure(caught) || code === "VISITOR_SESSION_REQUIRED") {
      clearContent();
      if (pending.current && code === "VISITOR_SESSION_REQUIRED") setExpiredPending(true);
      permissionFailure?.(caught);
    }
    setNotice(recoveryErrors[code] ?? messages[code] ?? "操作未完成，请重试读取当前结果。");
  }, [clearContent, permissionFailure]);
  useEffect(() => client.subscribeContextFailure(fail), [client, fail]);
  useEffect(() => { onLockedChange?.(busy || unknown || webLocked); }, [busy, unknown, webLocked, onLockedChange]);
  useEffect(() => () => { epoch.current += 1; if (imageRef.current) URL.revokeObjectURL(imageRef.current); onLockedChange?.(false); }, [onLockedChange]);

  async function task(work: (started: number) => Promise<void>) {
    if (busyRef.current) return;
    busyRef.current = true; setBusy(true); setNotice("");
    const started = epoch.current;
    try { await ensureActor?.(); if (started === epoch.current) await work(started); }
    catch (caught) { if (started === epoch.current) fail(caught); }
    finally { busyRef.current = false; setBusy(false); }
  }
  function selection() { return { mode: selectionMode, document_ids: selectionMode === "documents" ? Object.keys(selected) : [] }; }
  function validateSelection() {
    if (selectionMode === "documents" && Object.keys(selected).length === 0) {
      setNotice("请先选择资料；限定为空时不会扩大到全部资料。"); return false;
    }
    return true;
  }
  function search(event?: FormEvent, cursor?: string | null) {
    event?.preventDefault(); if (!validateSelection() || unknown) return;
    void task(async started => {
      setPage(null); setPreview(null); clearImage(); setSearchSeconds(null); setSearching(true);
      const began = performance.now();
      try {
      const result = await client.request<SearchPage>(`${base}/search`, { method: "POST",
        body: JSON.stringify({ query, match_mode: matchMode, selection: selection(), cursor: cursor ?? null }),
        headers: { "Content-Type": "application/json" } });
      if (started === epoch.current) { setPage(result); setSearchSeconds((performance.now() - began) / 1000); }
      } finally { setSearching(false); }
    });
  }
  async function send(command: Command, started: number) {
    pending.current = command;
    try {
      const result = await client.request<ChatRun>(command.path, { method: command.method,
        body: JSON.stringify(command.body), headers: { "Content-Type": "application/json", "Idempotency-Key": command.key } });
      if (started !== epoch.current) return;
      pending.current = null; setUnknown(false); setExpiredPending(false); setRun(result); setHistory([]);
    } catch (caught) {
      if (started !== epoch.current) return;
      if (unknown && caught instanceof RestartApiError && caught.code === "VISITOR_SESSION_REQUIRED") {
        clearContent(); setExpiredPending(true);
        setNotice("原访客会话已失效，问答结果仍未确认，请保留原请求联系管理员核对。");
        return;
      }
      if (caught instanceof RestartApiError && caught.unconfirmed) {
        setUnknown(true); setNotice("问答提交结果未确认，请重试原请求；问题和范围已冻结。");
      } else { pending.current = null; setUnknown(false); throw caught; }
    }
  }
  function ask(event: FormEvent) {
    event.preventDefault(); if (!validateSelection() || unknown) return;
    const command = newCommand("POST", `${base}/chat-runs`, {
      question, scope: publicMode || selectionMode === "documents" ? "documents" : sourceMode, selection: selection(),
      conversation_id: run?.conversation_id ?? null,
      web: { enabled: allowWeb && !publicMode && selectionMode === "authorized" && webEnabled,
        keywords: allowWeb && !publicMode && selectionMode === "authorized" && webEnabled && webKeywords ? [webKeywords] : [] },
    });
    void task(started => send(command, started));
  }
  const refreshRun = useCallback(async () => {
    if (!run || busyRef.current) return;
    busyRef.current = true;
    const started = epoch.current;
    try {
      const current = await client.request<ChatRun>(`${base}/chat-runs/${run.run_id}`);
      if (started === epoch.current) setRun(current);
    } catch (caught) { if (started === epoch.current) fail(caught); }
    finally { busyRef.current = false; }
  }, [base, client, fail, run]);
  useEffect(() => {
    if (!run || !["queued", "running"].includes(run.status)) return;
    const timer = setTimeout(() => { void refreshRun(); }, 1500);
    return () => clearTimeout(timer);
  }, [run, refreshRun]);
  function openSource(path: string) {
    void task(async started => {
      setPreview(null); clearImage();
      const result = await client.request<SourcePreview>(path);
      if (started !== epoch.current) return;
      if (result.image_url) {
        const bytes = await client.original(result.image_url);
        if (started !== epoch.current) return;
        const url = URL.createObjectURL(bytes.blob); imageRef.current = url; setImage(url);
      }
      if (started === epoch.current) setPreview(result);
    });
  }
  function download(hit: SearchHit) {
    void task(async started => {
      const command = newCommand("POST", ensureActor ? "/api/v1/public/document-content-grants" : "/api/v1/document-content-grants", {
        document_id: hit.document_id, version_id: hit.version_id, purpose: "trace",
      });
      const grant = await client.request<ContentAccess>(command.path, { method: "POST", body: JSON.stringify(command.body),
        headers: { "Content-Type": "application/json", "Idempotency-Key": command.key } });
      const bytes = await client.original(grant.content_url);
      if (started !== epoch.current) return;
      const url = URL.createObjectURL(bytes.blob); const a = document.createElement("a");
      a.href = url; a.download = bytes.filename; a.click(); URL.revokeObjectURL(url);
    });
  }
  function showRun(value: ChatRun) {
    return <article key={value.run_id} className="restart-card restart-answer">
      <div className="restart-answer-label"><Sparkles aria-hidden="true" size={17} /><span>知识回答</span></div>
      {value.question && <h3>{value.question}</h3>}
      <p role="status">{states[value.status] ?? value.status}</p>
      {value.safe_error && <p>{messages[value.safe_error] ?? "当前条件不允许完成本次回答。"}</p>}
      {(value.segments ?? []).map(segment => <p key={segment.segment_id}>{segment.visibility === "visible" ? segment.text : segment.visibility === "cleared" ? "关联个人内容已清除。" : "来源已失权，直接原文已隐藏。"}</p>)}
      <div className="restart-citation-list">{(value.citations ?? []).map(c => <div className={`restart-citation${c.source_kind === "business" ? " restart-citation-business" : ""}`} key={c.citation_id}>{c.visibility === "visible" ? <>
        {c.source_kind === "web" && c.web_result ? <><strong>网络来源 · {c.web_result.title}</strong><p>{c.text}</p><p><a href={c.web_result.url} target="_blank" rel="noreferrer noopener">{c.web_result.url}</a> · 获取时间：{c.web_result.retrieved_at}</p></> : c.source_kind === "business" && c.business_record ? <BusinessRecordCard record={c.business_record} disabled={busy || unknown} onResolve={() => void task(async started => {
          setBusinessPreview(null);
          const current = await client.request<NonNullable<ChatRun["citations"]>[number]>(`${base}/citations/${c.citation_id}`);
          if (started === epoch.current && current.visibility === "visible") setBusinessPreview(current.business_record ?? null);
          else if (started === epoch.current) { setRun(null); setHistory([]); setNotice("来源或字段已变化，请重新读取回答。"); }
        })} /> : <><strong>{c.title}</strong><p>{c.text}</p><p>{location(c.anchor)}{c.newer_version_available ? " · 已有新版，本引用保留原版本" : ""}</p>
        <button disabled={busy || unknown} onClick={() => openSource(`${base}/citations/${c.citation_id}/source`)}>定位引用原文</button></>}
      </> : <p>{c.visibility === "cleared" ? "来源已清除" : "来源当前不可访问"}</p>}</div>)}</div>
      <button className="restart-answer-copy" disabled={busy || unknown} onClick={() => void task(async started => {
        setRun(null); setHistory([]); setPreview(null); clearImage();
        const current = await client.request<ChatRun>(`${base}/chat-runs/${value.run_id}`);
        if (started !== epoch.current) return;
        setRun(current);
        const text = (current.segments ?? []).filter(s => s.visibility === "visible").map(s => s.text).join("\n");
        await navigator.clipboard.writeText(text); setNotice("已按当前权限复制可见回答。");
      })}><Copy aria-hidden="true" size={14} />核验并复制回答</button>
    </article>;
  }
  return <section aria-label="资料搜索与问答" className="restart-knowledge">
    <div className="restart-section-heading"><span className="restart-heading-icon"><BookOpen aria-hidden="true" size={21} /></span><div><h2>资料搜索与问答</h2><p>只使用当前有权访问的有效资料。证据不足会明确提示，表格只读取文件保存值。</p></div><span className="restart-trust-label"><ShieldCheck aria-hidden="true" size={13} />有据可查</span></div>
    {notice && <p role="alert">{notice}</p>}
    <fieldset className="restart-knowledge-scope" disabled={busy || unknown}><legend>搜索与问答范围</legend>
      <label><input type="radio" name="knowledge-scope" checked={selectionMode === "authorized"} onChange={() => setSelectionMode("authorized")} />全部有权资料</label>
      <label><input type="radio" name="knowledge-scope" checked={selectionMode === "documents"} onChange={() => setSelectionMode("documents")} />仅所选资料</label>
      <ul>{Object.entries(selected).map(([id, title]) => <li key={id}>{title}<button type="button" onClick={() => setSelected(old => { const next = { ...old }; delete next[id]; return next; })}>移除 {title}</button></li>)}</ul>
    </fieldset>
    <form className="restart-search-form" onSubmit={search}><fieldset disabled={busy || unknown}>
      <label className="restart-search-input"><span><Search aria-hidden="true" size={17} />搜索资料</span><input value={query} onChange={event => setQuery(event.target.value)} placeholder="输入问题、关键词或文件名，找到需要的知识" required maxLength={2000} /></label>
      <label>搜索方式<select value={matchMode} onChange={event => setMatchMode(event.target.value)}><option value="natural">自然语言</option><option value="keyword">正文关键词</option><option value="filename">文件名</option></select></label>
      <button className="restart-primary"><Search aria-hidden="true" size={16} />搜索</button>
    </fieldset></form>
    {searching && <p className="restart-processing-note" role="status">正在检索当前有权资料并核验来源，请稍候，无需重复提交。</p>}
    <form className="restart-question-form" onSubmit={ask}><fieldset disabled={busy || unknown || webLocked}>
      <div className="restart-composer-title"><Sparkles aria-hidden="true" size={18} /><strong>与企业知识对话</strong><span>从问题，到有依据的答案</span></div>
      <label className="restart-question-label">向资料提问<textarea value={question} onChange={event => setQuestion(event.target.value)} placeholder="有什么想了解的？例如：这份制度的主要规定是什么？" required maxLength={4000} /></label>
      <div className="restart-composer-toolbar"><div className="restart-composer-options">{!publicMode && <label>问答来源<select value={selectionMode === "documents" ? "documents" : sourceMode} disabled={selectionMode === "documents"} onChange={event => setSourceMode(event.target.value as typeof sourceMode)}><option value="auto">自动判断</option><option value="documents">仅查文档</option><option value="business">仅查业务记录</option></select></label>}{allowWeb && !publicMode && <label className="restart-web-toggle"><input type="checkbox" checked={selectionMode === "authorized" && webEnabled} disabled={selectionMode === "documents"} onChange={e => setWebEnabled(e.target.checked)} /><Globe2 aria-hidden="true" size={15} />本次主动联网检索</label>}</div><button className="restart-primary restart-send-question">提交问题<ArrowUp aria-hidden="true" size={17} /></button></div>
      {allowWeb && !publicMode && webEnabled && selectionMode === "authorized" && <label>主动提供联网关键词（可选）<input value={webKeywords} onChange={e => setWebKeywords(e.target.value)} maxLength={128} /><small>留空时仅发送当前问题，不附带库内内容。</small></label>}
    </fieldset></form>
    {page && <section aria-label="搜索结果"><p>{page.items.length ? "以下片段来自当前有效版本。" : "当前范围内没有命中。"}</p>
      {searchSeconds !== null && <small>本次检索耗时 {searchSeconds.toFixed(2)} 秒</small>}
      <p role="status">{({ ready: "语义检索和相关性重排已启用。", partial: "部分资料的语义索引仍在准备或受处理限制，其余内容使用关键词检索。", unavailable: "语义服务暂不可用，本次使用关键词检索。", restricted: "当前资料的处理限制要求使用本地关键词检索。", local: "本次使用本地关键词检索。" })[page.retrieval_status ?? "local"]}</p>
      {["partial", "unavailable"].includes(page.retrieval_status ?? "") && <p>可继续查看本次结果，稍后按当前条件重新检索。<button disabled={busy || unknown} onClick={() => search()}>重新检索</button></p>}
      {page.items.map((hit, i) => <article key={hit.chunk_id ?? `${hit.document_id}:${i}`} className="restart-card restart-search-hit">
        <span className="restart-hit-kind"><FileSearch aria-hidden="true" size={15} />资料来源</span><h3>{hit.title}</h3><p>{hit.filename} · {location(hit.anchor)}</p><p className="restart-source-text">{hit.text}</p>
        {hit.source_sync && <p>最近成功同步：{String(hit.source_sync.last_success_at ?? "无")}<br />当前版本生效：{String(hit.source_sync.last_effective_at ?? "无")}{hit.source_sync.latest_ready_pending_review ? " · 来源新版已就绪待审核，当前继续已审核版本" : ""}{hit.source_sync.safe_error ? " · 来源同步异常，当前使用最后成功且仍有效的版本" : ""}</p>}
        {hit.web_source && <p>已保存网络资料 · 原始来源：{String(hit.web_source.url)} · 保存时间：{String(hit.web_source.saved_at)}</p>}
        {hit.quality === "uncertain" && <p>识别不确定：可搜索、可定位原图，不用于问答。</p>}
        <Cells value={hit.table_data} />
        <label><input type="checkbox" disabled={busy || unknown} checked={Boolean(selected[hit.document_id])} onChange={event => setSelected(old => { const next = { ...old }; if (event.target.checked) next[hit.document_id] = hit.title; else delete next[hit.document_id]; return next; })} />选择 {hit.title}</label>
        {hit.chunk_id && <button disabled={busy || unknown} onClick={() => openSource(`${base}/chunks/${hit.chunk_id}`)}>定位原文</button>}
        <button disabled={busy || unknown} onClick={() => download(hit)}>下载原件</button>
      </article>)}
      {page.next_cursor && <button disabled={busy || unknown} onClick={() => search(undefined, page.next_cursor)}>下一页</button>}
    </section>}
    {allowWeb && !publicMode && <details className="restart-web-details"><summary onClick={event => { if (busy || unknown || webLocked) event.preventDefault(); }}><Globe2 aria-hidden="true" size={17} /><span>联网检索与网页保存<small>按需获取网络资料，完整正文可保存至个人库</small></span><ChevronDown aria-hidden="true" size={16} /></summary><WebWorkbench client={client} permissionFailure={permissionFailure} onLockedChange={webActivity} extraResults={[run, ...history].flatMap(value => value?.citations?.flatMap(c => c.visibility === "visible" && c.web_result ? [c.web_result] : []) ?? [])} /></details>}
    {businessPreview && <aside aria-label="问答业务来源"><BusinessRecordCard record={businessPreview} /></aside>}
    {unknown && <button disabled={busy || expiredPending} onClick={() => pending.current && void task(started => send(pending.current!, started))}>重试原问答请求</button>}
    {expiredPending && <p>原访客会话已失效，提交结果仍未确认，请保留原请求并联系管理员核对。</p>}
    {run && <><button disabled={busy || unknown} onClick={() => void refreshRun()}>刷新回答</button>{showRun(run)}</>}
    <button className="restart-history-trigger" disabled={busy || unknown} onClick={() => void task(async started => { setHistory([]); setConversations([]); const rows = await client.page<Conversation>(`${base}/conversations`); if (started === epoch.current) setConversations(rows); })}><History aria-hidden="true" size={16} />查看历史会话</button>
    <ul>{conversations.map((c, i) => <li key={c.id}><button disabled={busy || unknown} onClick={() => void task(async started => { setHistory([]); setRun(null); setPreview(null); clearImage(); const current = await client.request<{ messages: ChatRun[] }>(`${base}/conversations/${c.id}`); if (started === epoch.current) setHistory(current.messages); })}>打开会话 {i + 1}</button></li>)}</ul>
    {history.map(showRun)}
    {preview && <aside aria-label="原文定位" className="restart-card"><h3>{preview.source.title}</h3><p>版本：{preview.source.version_id}</p><p>{location(preview.source.anchor)}</p><p className="restart-source-text">{preview.source.text}</p><Cells value={preview.source.table_data} />
      {preview.original_url && <button disabled={busy || unknown} onClick={() => void task(async started => {
        const original = await client.original(preview.original_url);
        if (started !== epoch.current) return;
        const url = URL.createObjectURL(original.blob); const link = document.createElement("a");
        link.href = url; link.download = original.filename; link.click(); URL.revokeObjectURL(url);
      })}>下载此版本原件</button>}
      {image && <div className="restart-source-image"><img src={image} alt="引用对应的原始图片或 PDF 页面" onLoad={event => setImageSize([event.currentTarget.naturalWidth, event.currentTarget.naturalHeight])} />
        {imageSize && preview.source.anchor?.bbox && <svg aria-label="引用区域" viewBox={`0 0 ${imageSize[0]} ${imageSize[1]}`}><rect x={preview.source.anchor.bbox[0]} y={preview.source.anchor.bbox[1]} width={preview.source.anchor.bbox[2] - preview.source.anchor.bbox[0]} height={preview.source.anchor.bbox[3] - preview.source.anchor.bbox[1]} fill="rgba(255,190,0,.15)" stroke="#aa4e00" strokeWidth={3} /></svg>}
      </div>}
    </aside>}
  </section>;
}
