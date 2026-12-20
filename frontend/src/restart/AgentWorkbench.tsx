import { useCallback, useEffect, useRef, useState } from "react";
import { Bot, Cable, Code2, PlugZap, ShieldCheck } from "lucide-react";
import { isContextFailure, newCommand, RestartApiError } from "./api";
import type { AgentConnection, AgentTask, Command, RestartClient } from "./api";

export function AgentWorkbench({ client, permissionFailure, onLockedChange }: {
  client: RestartClient; permissionFailure?: (error: unknown) => void;
  onLockedChange?: (locked: boolean) => void;
}) {
  const [connection, setConnection] = useState<AgentConnection | null>(null);
  const [tasks, setTasks] = useState<AgentTask[]>([]);
  const [busy, setBusy] = useState(false);
  const [unknown, setUnknown] = useState(false);
  const [notice, setNotice] = useState("");
  const epoch = useRef(0); const working = useRef(false); const pending = useRef<Command | null>(null);
  const fail = useCallback((error: unknown) => {
    if (isContextFailure(error)) { epoch.current += 1; setTasks([]); setConnection(null); permissionFailure?.(error); }
    setNotice(error instanceof RestartApiError && error.code === "RESOURCE_NOT_FOUND" ? "该任务当前不可访问。" : "操作未完成，请核对当前账号和任务结果。");
  }, [permissionFailure]);
  useEffect(() => client.subscribeContextFailure(fail), [client, fail]);
  useEffect(() => { onLockedChange?.(busy || unknown); }, [busy, unknown, onLockedChange]);
  useEffect(() => () => { epoch.current += 1; onLockedChange?.(false); }, [onLockedChange]);
  async function refresh() {
    if (working.current || unknown) return;
    working.current = true; setBusy(true); setNotice(""); const started = epoch.current;
    try {
      const config = await client.request<AgentConnection>("/api/v1/agent/connection");
      const rows = await client.page<AgentTask>("/api/v1/agent/tasks");
      if (started === epoch.current) { setConnection(config); setTasks(rows); }
    } catch (error) { fail(error); }
    finally { working.current = false; setBusy(false); }
  }
  async function send(command: Command) {
    if (working.current) return;
    working.current = true; setBusy(true); const started = epoch.current; pending.current = command;
    try {
      const row = await client.request<AgentTask>(command.path, { method: command.method,
        body: JSON.stringify(command.body), headers: { "Content-Type": "application/json", "Idempotency-Key": command.key } });
      if (started !== epoch.current) return;
      pending.current = null; setUnknown(false); setTasks(old => old.map(t => t.id === row.id ? row : t));
      setNotice(row.cleanup_complete ? "任务已结束，受管任务副本已核验清理。" : "任务已停止使用，副本清理尚未完成，可重试清理。");
    } catch (error) {
      if (error instanceof RestartApiError && error.unconfirmed) { setUnknown(true); setNotice("结束结果未确认，请重试原请求。"); }
      else { pending.current = null; setUnknown(false); fail(error); }
    } finally { working.current = false; setBusy(false); }
  }
  return <section aria-label="自有智能体接入"><div className="restart-section-heading"><span className="restart-heading-icon"><Bot aria-hidden="true" size={23} /></span><div><h2>自有智能体接入</h2>
    <p>智能体使用你的登录身份和当前资料权限。客户保持只读，访客不使用此入口。</p></div></div>
    {notice && <p role="status">{notice}</p>}
    <button className="restart-primary" disabled={busy || unknown} onClick={() => void refresh()}><PlugZap aria-hidden="true" size={16} />读取接入信息与本人任务</button>
    {connection && <div className="restart-card restart-agent-connection"><div className="restart-card-heading"><h3>接入配置</h3><span><ShieldCheck aria-hidden="true" size={14} />绑定当前账号</span></div><div className="restart-protocols"><article><h4><Cable aria-hidden="true" size={18} />MCP</h4><code>{connection.mcp_endpoint}</code><p>协议版本 · {connection.protocol_version}</p></article>
      <article><h4><Code2 aria-hidden="true" size={18} />HTTP</h4><code>{connection.http_endpoint}</code><p>{connection.authentication === "oidc" ? "使用已注册客户端的本人登录令牌" : "本地开发身份验证模式"}</p></article></div>
      <p>任务最长 {connection.task_ttl_seconds / 60} 分钟，下载链接最长 {connection.download_ttl_seconds / 60} 分钟；结束或实际失权立即失效。</p>
      <p>每账号每分钟 {connection.calls_per_minute} 次工具调用，最多 {connection.active_tasks} 个未结束任务。</p>
      <div className="restart-tool-list"><h4>当前可用工具</h4>{connection.tools.map(t => <code key={String(t.name)}>{String(t.name)}</code>)}</div>
    </div>}
    {connection && <div className="restart-task-heading"><h3>本人任务</h3><p>{tasks.length ? "核对任务状态，按需结束并清理受管副本。" : "当前没有本人任务。"}</p></div>}
    {tasks.map(task => <article key={task.id} className="restart-card"><div className="restart-card-heading"><h3>任务 {task.id}</h3><span>{task.status}</span></div>
      <p>调用来源：{task.caller_ref} · 截止：{task.expires_at}</p>
      <p>{task.cleanup_complete ? "受管任务副本已清理或尚未产生" : "仍有任务副本，结束或失权后清理"}</p>
      {task.caches.map(c => <p key={c.id}>副本 {c.id} · {c.status}{c.safe_error ? " · 清理失败，尚未完成物理清除" : ""} · 清理尝试 {c.cleanup_attempts}</p>)}
      <button disabled={busy || unknown || (task.status !== "active" && task.cleanup_complete)} onClick={() => void send(newCommand("POST", `/api/v1/agent/tasks/${task.id}/end`, {}))}>{task.status === "active" ? "结束任务并清理" : "重试副本清理"}</button>
    </article>)}
    {unknown && <button disabled={busy} onClick={() => pending.current && void send(pending.current)}>重试原结束请求</button>}
  </section>;
}
