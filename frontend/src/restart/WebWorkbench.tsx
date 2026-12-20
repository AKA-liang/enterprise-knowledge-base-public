import { useCallback, useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import { isContextFailure, newCommand, RestartApiError } from "./api";
import type { Candidate, Command, RestartClient, WebCapture, WebResult, WebSearch } from "./api";

const errors: Record<string, string> = {
  WEB_NOT_CONFIGURED: "联网检索服务尚未配置，请联系管理员。",
  WEB_UNAVAILABLE: "网络来源未能完成获取，请核对当前结果。",
  WEB_RESPONSE_INVALID: "来源返回内容未通过校验。",
  WEB_BODY_UNVERIFIED: "无法核验完整正文，未保存搜索摘要。",
  WEB_RETENTION_FORBIDDEN: "该来源不允许留存，未保存正文。",
  WEB_SEARCH_FORBIDDEN: "当前账号不能使用联网功能。",
  AUTHENTICATION_REQUIRED: "登录已失效，请重新核对账号。",
  RESOURCE_NOT_FOUND: "该结果已不可访问。",
};

export function WebWorkbench({ client, extraResults = [], permissionFailure, onLockedChange }: {
  client: RestartClient; extraResults?: WebResult[];
  permissionFailure?: (error: unknown) => void; onLockedChange?: (locked: boolean) => void;
}) {
  const [query, setQuery] = useState("");
  const [rights, setRights] = useState(false);
  const [forbid, setForbid] = useState(false);
  const [search, setSearch] = useState<WebSearch | null>(null);
  const [capture, setCapture] = useState<WebCapture | null>(null);
  const [candidate, setCandidate] = useState<Candidate | null>(null);
  const [busy, setBusy] = useState(false);
  const [unknown, setUnknown] = useState(false);
  const [notice, setNotice] = useState("");
  const epoch = useRef(0);
  const busyRef = useRef(false);
  const pending = useRef<Command | null>(null);
  const fail = useCallback((error: unknown) => {
    if (isContextFailure(error)) {
      epoch.current += 1; setSearch(null); setCapture(null); setCandidate(null); permissionFailure?.(error);
    }
    const code = error instanceof RestartApiError ? error.code : "REQUEST_FAILED";
    setNotice(errors[code] ?? "操作未完成，请读取当前结果后重试。");
  }, [permissionFailure]);
  useEffect(() => client.subscribeContextFailure(fail), [client, fail]);
  useEffect(() => { onLockedChange?.(busy || unknown); }, [busy, unknown, onLockedChange]);
  useEffect(() => () => { epoch.current += 1; onLockedChange?.(false); }, [onLockedChange]);

  async function send(command: Command) {
    if (busyRef.current) return;
    const started = epoch.current; busyRef.current = true; setBusy(true); setNotice(""); pending.current = command;
    try {
      const response = await client.request<WebSearch | WebCapture>(command.path, { method: command.method,
        body: JSON.stringify(command.body), headers: { "Content-Type": "application/json", "Idempotency-Key": command.key } });
      if (started !== epoch.current) return;
      pending.current = null; setUnknown(false);
      if ("results" in response) { setSearch(response); setCapture(null); setCandidate(null); }
      else { setCapture(response); setCandidate(null); }
      if (response.safe_error) setNotice(errors[response.safe_error] ?? "来源获取未完成，未记为保存成功。");
    } catch (error) {
      if (error instanceof RestartApiError && error.unconfirmed) {
        setUnknown(true); setNotice("提交结果未确认，请重试原请求；输入已冻结。");
      } else { pending.current = null; setUnknown(false); fail(error); }
    } finally { busyRef.current = false; setBusy(false); }
  }
  function submit(event: FormEvent) {
    event.preventDefault(); if (unknown) return;
    void send(newCommand("POST", "/api/v1/knowledge/web-searches", { question: query }));
  }
  const results = [...new Map([...(search?.results ?? []), ...extraResults].map(r => [r.id, r])).values()];
  return <section aria-label="联网检索与保存" className="restart-card"><h3>主动联网检索</h3>
    <p>仅发送本次输入的检索词。网络结果单独标注，保存时重新获取完整正文。</p>
    {notice && <p role="alert">{notice}</p>}
    <form onSubmit={submit}><fieldset disabled={busy || unknown}>
      <label>本次联网检索词<input value={query} onChange={e => setQuery(e.target.value)} maxLength={128} required /></label>
      <button>检索网络</button>
    </fieldset></form>
    {search?.status === "completed" && !search.results.length && <p>本次没有网络检索结果。</p>}
    <fieldset disabled={busy || unknown}><legend>保存网页到本人私有资料</legend>
      <label><input type="checkbox" checked={rights} onChange={e => setRights(e.target.checked)} />我有权获取并获准留存所选网页正文</label>
      <label><input type="checkbox" checked={forbid} onChange={e => setForbid(e.target.checked)} />禁止外部模型处理保存内容</label>
    </fieldset>
    {results.map(row => <article key={row.id} className="restart-card"><strong>网络来源 · {row.title}</strong>
      <p><a href={row.url} target="_blank" rel="noreferrer noopener">{row.url}</a></p><p>{row.snippet}</p>
      <p>获取时间：{row.retrieved_at} · 搜索摘要</p>
      <button disabled={!rights || busy || unknown} onClick={() => void send(newCommand("POST",
        `/api/v1/knowledge/web-results/${row.id}/captures`, { retention_confirmed: true, initial_processing_policy: forbid }))}>保存完整正文到个人库</button>
    </article>)}
    {unknown && <button disabled={busy} onClick={() => pending.current && void send(pending.current)}>重试原联网请求</button>}
    {capture && <aside aria-label="网页保存结果"><p>{capture.status === "intake_pending" ? "完整正文已提交安全扫描和解析，处理就绪后才可搜索使用。" : capture.status === "cleared" ? "保存的个人资料已清除。" : "网页未保存完成。"}</p>
      {capture.source_url && <p>原始来源：{capture.source_url} · {capture.status === "intake_pending" ? "保存时间" : "提交时间"}：{capture.saved_at}</p>}
      {capture.candidate_id && <button disabled={busy || unknown} onClick={() => {
        if (busyRef.current) return;
        const started = epoch.current; busyRef.current = true; setBusy(true);
        void client.request<Candidate>(`/api/v1/candidates/${capture.candidate_id}`).then(row => { if (started === epoch.current) setCandidate(row); })
          .catch(fail).finally(() => { busyRef.current = false; setBusy(false); });
      }}>读取保存处理状态</button>}
      {candidate && <p>扫描：{candidate.scan_state} · 处理：{candidate.processing_state ?? "等待"} · {candidate.state}{candidate.safe_error ? ` · ${candidate.safe_error}` : ""}</p>}
    </aside>}
  </section>;
}
