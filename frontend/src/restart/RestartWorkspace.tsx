import { useCallback, useMemo, useRef, useState } from "react";
import type { FormEvent } from "react";
import { ArrowRight, BookOpen, FileText, FlaskConical, Globe2, Library, LogIn, Quote, ShieldCheck, UserPlus } from "lucide-react";
import { IdentityWorkbench } from "./IdentityWorkbench";
import { KnowledgeWorkbench } from "./KnowledgeWorkbench";
import { DataUsageNotice, DataUsageSummary } from "./DataUsageNotice";
import { newCommand, recoveryErrors, RestartApiError, RestartClient } from "./api";
import type { Command, ContentAccess, Operation, PublicDocument } from "./api";

export function RestartWorkspace({ publicFetch = fetch }: { publicFetch?: typeof fetch }) {
  const [mode, setMode] = useState<"public" | "register" | "account">(() => {
    const parameters = new URLSearchParams(window.location.search);
    // The account workbench completes OIDC. Mount it on the actual login return.
    return parameters.get("view") === "account" || (parameters.has("code") && parameters.has("state")) ? "account" : "public";
  });
  const [status, setStatus] = useState("");
  const [title, setTitle] = useState("");
  const [publicDocumentRef, setPublicDocumentRef] = useState<{ id: string; current_version_id: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const [unknown, setUnknown] = useState(false);
  const [accountLocked, setAccountLocked] = useState(false);
  const [knowledgeLocked, setKnowledgeLocked] = useState(false);
  const knowledgeActivity = useCallback((locked: boolean) => setKnowledgeLocked(locked), []);
  const publicClient = useMemo(() => new RestartClient((path, init) => publicFetch(path, { ...init, credentials: "include" })), [publicFetch]);
  const pending = useRef<Command | null>(null);
  const sessionReady = useRef(false);
  const operationPath = useRef<string | null>(null);
  const downloadTask = useRef<Command | null>(null);
  function request<T>(path: string, init?: RequestInit) {
    return publicClient.request<T>(path, init);
  }
  const startSession = useCallback(async () => {
    if (!sessionReady.current) { await publicClient.request("/api/v1/public/sessions", { method: "POST" }); sessionReady.current = true; }
  }, [publicClient]);
  const publicFailure = useCallback((caught: unknown) => {
    if (caught instanceof RestartApiError && caught.code === "VISITOR_SESSION_REQUIRED") sessionReady.current = false;
    setTitle(""); setPublicDocumentRef(null);
  }, []);
  async function publicDocument(id: string) {
    const path = `/api/v1/public/documents/${encodeURIComponent(id)}`;
    await startSession();
    try { return await request<PublicDocument>(path); }
    catch (caught) {
      if (!(caught instanceof RestartApiError) || caught.code !== "VISITOR_SESSION_REQUIRED") throw caught;
      sessionReady.current = false;
      await startSession();
      return request<PublicDocument>(path);
    }
  }
  async function downloadPublic() {
    if ((!publicDocumentRef && !downloadTask.current) || busy) return;
    downloadTask.current ??= newCommand("POST", "/api/v1/public/document-content-grants", { document_id: publicDocumentRef!.id, version_id: publicDocumentRef!.current_version_id, purpose: "download" });
    setBusy(true);
    try {
      const command = downloadTask.current;
      const access = await request<ContentAccess>(command.path, { method: "POST", body: JSON.stringify(command.body), headers: { "Content-Type": "application/json", "Idempotency-Key": command.key } });
      downloadTask.current = null; setUnknown(false);
      const original = await publicClient.original(access.content_url);
      const url = URL.createObjectURL(original.blob); const anchor = document.createElement("a"); anchor.href = url; anchor.download = original.filename; anchor.click(); URL.revokeObjectURL(url);
      setStatus("已读取公开原件。");
    } catch (caught) {
      if (caught instanceof RestartApiError && caught.unconfirmed) { setUnknown(true); setStatus("读取授权结果尚未确认，请重试原请求。"); }
      else {
        downloadTask.current = null; setUnknown(false); setTitle(""); setPublicDocumentRef(null);
        if (caught instanceof RestartApiError && caught.code === "VISITOR_SESSION_REQUIRED") sessionReady.current = false;
        setStatus(caught instanceof RestartApiError && recoveryErrors[caught.code] ? "系统恢复核验尚未完成，公开资料暂不可读。" : "下载未完成，旧资料信息已撤下，请重新核对当前公开状态。");
      }
    }
    finally { setBusy(false); }
  }
  async function register(command: Command) {
    if (busy || (pending.current && command.key !== pending.current.key)) return;
    pending.current = command; setBusy(true); setStatus("");
    try {
      await startSession();
      const result = await request<Operation>(command.path, { method: "POST", body: JSON.stringify(command.body), headers: { "Content-Type": "application/json", "Idempotency-Key": command.key } });
      operationPath.current = result.status_url;
      pending.current = null; setUnknown(false);
      setStatus(result.state === "applied" ? "注册完成，请使用独立用户名登录；单位归属须另行申请审核。" : result.state === "failed" ? "注册未完成，请核对后重新提交。" : "注册结果待核对，请查询原操作。");
    } catch (caught) {
      const code = caught instanceof Error ? caught.message : "REQUEST_FAILED";
      if (caught instanceof TypeError || (caught instanceof RestartApiError && caught.unconfirmed)) { setUnknown(true); setStatus("注册结果尚未确认，请重试原请求。"); }
      else if (code === "VISITOR_SESSION_REQUIRED" && unknown) {
        setStatus("原访客会话已失效，注册结果仍未确认，请联系系统管理员核对原注册操作。");
      } else { pending.current = null; setUnknown(false); if (code === "VISITOR_SESSION_REQUIRED") sessionReady.current = false; setStatus(code === "USERNAME_ALREADY_EXISTS" ? "用户名已被使用，请更换。" : code.startsWith("PUBLIC_") ? "请求过于频繁，请稍后重试。" : "请求未完成，请检查输入或稍后重试。"); }
    } finally { setBusy(false); }
  }
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault(); const data = new FormData(event.currentTarget);
    void register(newCommand("POST", "/api/v1/customer-registrations", { username: data.get("username"), password: data.get("password"), email: data.get("email") || null, phone: data.get("phone") || null }));
  }
  const entranceIcons = { public: Globe2, register: UserPlus, account: LogIn };
  return <div className="restart-root">
    <header className="restart-global-header">
      <div className="restart-brand"><span className="restart-brand-mark"><Library aria-hidden="true" size={23} /></span><div><strong>企业知识库</strong><span>KNOWLEDGE WORKSPACE</span></div></div>
      <nav className="restart-top-nav" aria-label="知识库入口">{(["public", "register", "account"] as const).map(value => {
        const Icon = entranceIcons[value];
        return <button key={value} className={value === "account" ? "restart-login-entry" : ""} disabled={unknown || busy || accountLocked || knowledgeLocked} aria-pressed={mode === value} onClick={() => { window.history.replaceState({}, "", value === "account" ? "/?view=account" : "/"); setMode(value); setStatus(""); setTitle(""); setPublicDocumentRef(null); downloadTask.current = null; }}><Icon aria-hidden="true" size={16} />{({ public: "公开资料", register: "客户注册", account: "登录工作台" })[value]}</button>;
      })}</nav>
    </header>
    {import.meta.env.DEV && import.meta.env.VITE_RESTART_DEMO === "true" && <aside className="restart-demo-notice" aria-label="本地测试说明"><FlaskConical aria-hidden="true" size={17} /><div><strong>{import.meta.env.VITE_RESTART_PROJECT_DOCUMENTS === "true" ? "本地个人库验收 · 项目开发文档" : "本地功能演示 · 测试资料"}</strong><p>{import.meta.env.VITE_RESTART_PROJECT_DOCUMENTS === "true" ? "开发文档通过个人文件流程入库，默认仅上传员工可见。身份和安全扫描使用受控测试组件；问答使用现有模型服务。" : "身份和安全扫描使用受控测试组件，请只使用合成资料。问答使用现有模型服务；真实来源和正式登录另行验收。"}</p></div></aside>}
    {mode === "account" ? <IdentityWorkbench onLockedChange={setAccountLocked} /> : <main className={`restart-app restart-public-page${mode === "register" ? " restart-registration-page" : ""}`}>
      <header className="restart-public-hero"><div><span className="restart-section-kicker"><span className="restart-dot" />{mode === "register" ? "客户协作空间" : "公开知识空间"}</span><h1>{mode === "register" ? <>连接企业，<br /><em>从这里开始。</em></> : <>让每一份知识，<br /><em>都能找到答案。</em></>}</h1><p>{mode === "register" ? "创建独立账号，访问向你开放的企业资料。" : "发现企业公开资料，查阅原文，用有据可循的知识解答问题。"}</p></div><div className="restart-hero-note"><BookOpen aria-hidden="true" size={29} strokeWidth={1.4} /><p>把分散的资料<br /><strong>连接成清晰的知识</strong></p><div><span><FileText aria-hidden="true" size={15} />资料原文</span><span><Quote aria-hidden="true" size={15} />可信引用</span><span><ShieldCheck aria-hidden="true" size={15} />按权限访问</span></div></div></header>
      <DataUsageSummary registering={mode === "register"} />
      {status && <div role="status">{status}{unknown && <button disabled={busy} onClick={() => { if (pending.current) void register(pending.current); else if (downloadTask.current) void downloadPublic(); }}>重试原请求</button>}</div>}
      {mode === "register" ? <section className="restart-registration-card restart-card"><div className="restart-section-heading"><span className="restart-heading-icon"><UserPlus aria-hidden="true" size={21} /></span><div><h2>客户注册</h2><p>使用独立用户名，建立你的访问身份。</p></div></div><form onSubmit={submit}><fieldset disabled={busy || unknown}><label>注册用户名<input name="username" placeholder="设置一个独立用户名" required maxLength={128} /></label><label>注册密码<input name="password" placeholder="设置登录密码" type="password" autoComplete="new-password" required /></label><div className="restart-form-pair"><label>注册邮箱（选填）<input name="email" type="email" placeholder="name@company.com" /></label><label>注册手机号（选填）<input name="phone" maxLength={64} placeholder="便于联系" /></label></div><button className="restart-primary">注册客户账号<ArrowRight aria-hidden="true" size={17} /></button></fieldset></form><p className="restart-form-note"><ShieldCheck aria-hidden="true" size={15} />注册后可申请客户单位归属，资料仍按当前授权开放。</p>
        {operationPath.current && <button disabled={busy} onClick={() => void request<Operation>(operationPath.current!).then(result => setStatus(result.state === "applied" ? "注册完成，可登录。" : result.state === "failed" ? "原注册操作未完成，请核对结果。" : "原注册操作仍待核对。")).catch(() => setStatus("无法查询原操作，请保留当前会话稍后重试。"))}>查询注册结果</button>}</section> : <><p className="restart-public-note"><ShieldCheck aria-hidden="true" size={15} />本入口免登录，仅展示已向访客开放的有效资料。</p>
      <KnowledgeWorkbench publicMode client={publicClient} ensureActor={startSession} permissionFailure={publicFailure} onLockedChange={knowledgeActivity} />
      <section className="restart-reference-block" aria-label="引用资料直达"><div><FileText aria-hidden="true" size={21} /><h2>已有资料引用？</h2><p>通过引用标识直接查阅公开资料。</p></div><form onSubmit={event => {
        event.preventDefault(); if (busy || unknown) return; const id = String(new FormData(event.currentTarget).get("document_id")); setBusy(true); setTitle(""); setPublicDocumentRef(null); downloadTask.current = null;
        void publicDocument(id).then(result => { setTitle(result.title); setPublicDocumentRef(result); setStatus(""); }).catch(() => setStatus("资料不存在、暂不可用或当前请求受限。")).finally(() => setBusy(false));
      }}><fieldset disabled={busy || unknown}><label>公开资料引用标识<input name="document_id" placeholder="输入资料引用标识" required /></label><button>读取公开资料信息</button></fieldset></form>{title && <h2>{title}</h2>}{publicDocumentRef?.current_version_id && <button disabled={busy || unknown} onClick={() => void downloadPublic()}>下载公开原件</button>}</section></>}
    </main>}
    <DataUsageNotice />
  </div>;
}
