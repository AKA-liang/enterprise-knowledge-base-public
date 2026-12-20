import { useCallback, useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import { ArrowUpRight, Bot, Building2, CircleCheck, FileCheck2, FileText, FolderClosed, LayoutGrid, LogOut, MessagesSquare, RefreshCw, ShieldCheck, Upload, Users, Waypoints } from "lucide-react";
import { ensureSession, reauthenticate, signOut } from "../api/auth";
import { isContextFailure, newCommand, recoveryErrors, restartClient, RestartApiError } from "./api";
import { DomainWorkbench } from "./DomainWorkbench";
import { KnowledgeWorkbench } from "./KnowledgeWorkbench";
import { AgentWorkbench } from "./AgentWorkbench";
import { BusinessWorkbench } from "./BusinessWorkbench";
import { workspacePanes } from "./workspace";
import type { WorkPane } from "./workspace";
import type { Account, Command, Department, Me, Operation, RestartClient, RoleInput } from "./api";

type Execute = (command: Command) => Promise<boolean>;
const panePresentation = {
  identity: { icon: Users, description: "管理组织与账号，让每一份知识都有清晰的归属。" },
  knowledge: { icon: MessagesSquare, description: "从资料出发，让每一个问题都有依据。" },
  agents: { icon: Bot, description: "将企业知识带入智能体，访问始终遵循当前账号权限。" },
  business: { icon: Waypoints, description: "连接业务记录与知识，查看可追溯的来源原值。" },
  documents: { icon: FolderClosed, description: "整理资料、管理版本，让知识有序流动。" },
  files: { icon: Upload, description: "从一份文件开始，沉淀可查阅、可引用的企业知识。" },
  reviews: { icon: FileCheck2, description: "逐份审核、逐项开放，让共享清晰而有序。" },
  lifecycle: { icon: Building2, description: "处理资料接管与清除，保留每一步操作的结果。" },
  audit: { icon: ShieldCheck, description: "查看职责范围内的操作与安全记录。" },
  customers: { icon: Users, description: "维护客户单位归属，连接各自有权访问的知识。" },
};
const navigationGroups: { label: string; ids: WorkPane[] }[] = [
  { label: "知识空间", ids: ["knowledge", "documents", "files", "business", "agents"] },
  { label: "管理与协作", ids: ["reviews", "identity", "customers", "lifecycle", "audit"] },
];
const labels: Record<string, string> = {
  active: "有效", disabled: "已停用", offboarded: "已离职", pending_identity: "身份处理中",
  inactive: "已停用", archived: "已归档", employee: "员工", customer: "客户",
  system_admin: "系统管理员", company_knowledge_admin: "公司知识管理员",
  department_knowledge_admin: "部门知识管理员",
};
const messages: Record<string, string> = {
  ETAG_MISMATCH: "资料已被更新，请刷新后核对，再提交修改。",
  ACCESS_CONTEXT_CHANGED: "权限或列表已变化，请刷新后重试。",
  ACTION_FORBIDDEN: "当前账号没有此操作权限。",
  AUTHENTICATION_REQUIRED: "登录已失效或账号已停用，请重新登录。",
  USERNAME_ALREADY_EXISTS: "用户名已被使用，请更换用户名。",
  VALIDATION_ERROR: "请检查填写内容，用户名和初始密码还须符合身份服务要求。",
  DEPENDENCY_UNAVAILABLE: "相关服务暂时不可用。",
  IDENTITY_OPERATION_IN_PROGRESS: "该账号还有身份操作待核对，请先查看处理状态。",
  IDENTITY_CONFIGURATION_INVALID: "身份服务配置尚未就绪，请联系系统管理员。",
  RESOURCE_NOT_FOUND: "资源不存在或当前无权访问。",
};
const emptyToNull = (value: FormDataEntryValue | null) => String(value ?? "").trim() || null;

function CreateAccount({ execute, disabled }: { execute: Execute; disabled: boolean }) {
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    const accepted = await execute(newCommand("POST", "/api/v1/admin/accounts", {
      username: data.get("username"), account_kind: data.get("account_kind"),
      temporary_password: data.get("password"), force_password_reset: true,
      display_name: emptyToNull(data.get("display_name")),
      email: emptyToNull(data.get("email")), phone: emptyToNull(data.get("phone")),
    }));
    if (accepted) form.reset();
  }
  return <form onSubmit={submit} className="restart-card">
    <h2>建立账号</h2>
    <fieldset disabled={disabled}>
      <label>用户名<input name="username" required maxLength={128} autoComplete="off" /></label>
      <label>身份<select name="account_kind"><option value="employee">员工</option><option value="customer">客户</option></select></label>
      <label>显示名（选填）<input name="display_name" maxLength={128} /></label>
      <label>邮箱（选填）<input name="email" type="email" /></label>
      <label>手机号（选填）<input name="phone" maxLength={64} /></label>
      <label>初始密码<input name="password" type="password" required autoComplete="new-password" /></label>
      <p>首次登录须修改密码。联系方式可留空，也可与其他独立账号相同。</p>
      <button type="submit">建立账号</button>
    </fieldset>
  </form>;
}

function AccountEditor({ account, departments, execute, disabled, inspect }: {
  account: Account; departments: Department[]; execute: Execute; disabled: boolean;
  inspect: (id: string) => Promise<void>;
}) {
  const [memberships, setMemberships] = useState(new Set(account.department_ids));
  const [roles, setRoles] = useState<RoleInput[]>(account.role_assignments.map(r => ({
    role: r.role as RoleInput["role"], scope_kind: r.scope_kind as RoleInput["scope_kind"], scope_id: r.scope_id,
  })));
  const base = `/api/v1/admin/accounts/${account.id}`;
  const hasRole = (role: string, id: string | null) => roles.some(r => r.role === role && (r.scope_id ?? null) === id);
  function toggleRole(role: RoleInput["role"], id: string | null) {
    setRoles(current => hasRole(role, id)
      ? current.filter(r => !(r.role === role && (r.scope_id ?? null) === id))
      : [...current, { role, scope_kind: id ? "department" : "company", scope_id: id }]);
  }
  async function saveContacts(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    await execute(newCommand("PATCH", base, {
      display_name: String(data.get("display_name") ?? "").trim(),
      email: emptyToNull(data.get("email")), phone: emptyToNull(data.get("phone")),
    }, account.revision));
  }
  return <section className="restart-card" aria-label={`管理 ${account.username}`}>
    <h2>管理 {account.username}</h2>
    {account.identity_operation_id && <button onClick={() => void inspect(account.identity_operation_id!)}>查看身份处理状态</button>}
    <form onSubmit={saveContacts}><fieldset disabled={disabled}>
      <label>显示名<input name="display_name" defaultValue={account.display_name} required /></label>
      <label>联系邮箱<input name="email" type="email" defaultValue={account.email ?? ""} /></label>
      <label>联系电话<input name="phone" defaultValue={account.phone ?? ""} /></label>
      <button type="submit">保存账号信息</button>
    </fieldset></form>
    <fieldset disabled={disabled || Boolean(account.identity_operation_id)}><legend>账号状态</legend>
      {(["disable", "enable", "offboard"] as const).map(action => <button type="button" key={action}
        onClick={() => void execute(newCommand("POST", `${base}/status-events`, { action }, account.revision))}>
        {({ disable: "停用账号", enable: "恢复账号", offboard: "标记离职" })[action]}
      </button>)}
    </fieldset>
    {account.account_kind === "employee" && <>
      <form onSubmit={event => { event.preventDefault(); void execute(newCommand("PUT", `${base}/department-memberships`, { department_ids: [...memberships] }, account.revision)); }}>
        <fieldset disabled={disabled}><legend>直接所属部门</legend>
          {departments.map(d => <label className="restart-check" key={d.id}>
            <input type="checkbox" checked={memberships.has(d.id)} disabled={d.status !== "active" && !account.department_ids.includes(d.id)}
              onChange={event => setMemberships(current => { const next = new Set(current); if (event.target.checked) next.add(d.id); else next.delete(d.id); return next; })} />
            {d.name}{d.status !== "active" ? `（${labels[d.status]}，不产生访问权）` : ""}
          </label>)}
          <p>下级部门须单独选择。</p><button type="submit">保存部门关系</button>
        </fieldset>
      </form>
      <form onSubmit={event => { event.preventDefault(); void execute(newCommand("PUT", `${base}/role-assignments`, { assignments: roles }, account.revision)); }}>
        <fieldset disabled={disabled}><legend>管理角色，可兼任</legend>
          {(["system_admin", "company_knowledge_admin"] as const).map(role => <label className="restart-check" key={role}>
            <input type="checkbox" checked={hasRole(role, null)} onChange={() => toggleRole(role, null)} />{labels[role]}
          </label>)}
          {departments.map(d => <label className="restart-check" key={d.id}>
            <input type="checkbox" checked={hasRole("department_knowledge_admin", d.id)}
              disabled={d.status !== "active" && !account.role_assignments.some(r => r.scope_id === d.id)}
              onChange={() => toggleRole("department_knowledge_admin", d.id)} />
            {d.name}知识管理员{d.status !== "active" ? "（部门已停用，不产生审核资格）" : ""}
          </label>)}
          <button type="submit">保存管理角色</button>
        </fieldset>
      </form>
    </>}
  </section>;
}

function DepartmentEditor({ department, departments, execute, disabled }: {
  department?: Department; departments: Department[]; execute: Execute; disabled: boolean;
}) {
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    const body = { name: String(data.get("name") ?? "").trim(), parent_id: emptyToNull(data.get("parent_id")) };
    if (await execute(newCommand(department ? "PATCH" : "POST", department ? `/api/v1/admin/departments/${department.id}` : "/api/v1/admin/departments", body, department?.revision)) && !department) form.reset();
  }
  return <section className="restart-card"><h2>{department ? `管理部门 ${department.name}` : "建立部门"}</h2>
    <form onSubmit={submit}><fieldset disabled={disabled}>
      <label>部门名称<input name="name" defaultValue={department?.name ?? ""} required /></label>
      <label>上级部门<select name="parent_id" defaultValue={department?.parent_id ?? ""}>
        <option value="">无上级部门</option>
        {departments.filter(d => d.id !== department?.id).map(d => <option key={d.id} value={d.id}>{d.name}</option>)}
      </select></label>
      <button type="submit">{department ? "保存部门信息" : "建立部门"}</button>
    </fieldset></form>
    {department && <fieldset disabled={disabled}><legend>部门状态</legend>
      {(["deactivate", "reactivate", "archive"] as const).map(action => <button key={action}
        onClick={() => void execute(newCommand("POST", `/api/v1/admin/departments/${department.id}/status-events`, { action }, department.revision))}>
        {({ deactivate: "停用部门", reactivate: "恢复部门", archive: "归档部门" })[action]}
      </button>)}
    </fieldset>}
  </section>;
}

export function IdentityWorkbench({ client = restartClient, session = ensureSession, logout = signOut, onLockedChange }: {
  client?: RestartClient; session?: () => Promise<void>; logout?: () => Promise<void>; onLockedChange?: (locked: boolean) => void;
}) {
  const [me, setMe] = useState<Me | null>(null);
  const [accounts, setAccounts] = useState<Account[]>([]);
  const [departments, setDepartments] = useState<Department[]>([]);
  const [accountId, setAccountId] = useState("");
  const [departmentId, setDepartmentId] = useState("");
  const [view, setView] = useState<"accounts" | "departments">("accounts");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [unconfirmed, setUnconfirmed] = useState(false);
  const [operation, setOperation] = useState<Operation | null>(null);
  const [pane, setPane] = useState<WorkPane>("identity");
  const [scopeKey, setScopeKey] = useState("all");
  const [childLocked, setChildLocked] = useState(false);
  const childActivity = useCallback((locked: boolean) => setChildLocked(locked), []);
  const pending = useRef<Command | null>(null);
  const contextEpoch = useRef(0);
  const lifecycleEpoch = useRef(0);
  const load = useCallback(async () => {
    const started = ++contextEpoch.current;
    try {
    const identity = await client.me();
    if (started !== contextEpoch.current) return;
    setMe(identity);
    if (!identity.capabilities.includes("identity.admin")) {
      setAccounts([]); setDepartments([]); return;
    }
    const [users, depts] = await Promise.all([client.list<Account>("accounts"), client.list<Department>("departments")]);
    if (started === contextEpoch.current) { setAccounts(users); setDepartments(depts); }
    } catch (caught) { if (started === contextEpoch.current) throw caught; }
  }, [client]);
  const showError = useCallback((caught: unknown) => {
    const code = caught instanceof RestartApiError ? caught.code : "REQUEST_FAILED";
    if (isContextFailure(caught)) {
      contextEpoch.current += 1;
      lifecycleEpoch.current += 1;
      setMe(null); setAccounts([]); setDepartments([]); setOperation(null);
      pending.current = null; setUnconfirmed(false); setBusy(false); setChildLocked(false);
    }
    setError(recoveryErrors[code] ?? messages[code] ?? "操作未完成，请刷新核对当前状态。");
  }, []);
  useEffect(() => client.subscribeContextFailure(showError), [client, showError]);
  useEffect(() => {
    let active = true;
    void session().then(() => { if (active) return load(); }).catch(showError);
    return () => { active = false; contextEpoch.current += 1; lifecycleEpoch.current += 1; pending.current = null; };
  }, [load, session, showError]);
  const inspect = async (id: string) => {
    const started = lifecycleEpoch.current;
    try { const result = await client.operation(id); if (started !== lifecycleEpoch.current) return; setOperation(result); if (result.state === "applied") await load(); }
    catch (caught) { if (started === lifecycleEpoch.current) showError(caught); }
  };
  const execute: Execute = async command => {
    if (busy || (pending.current && pending.current.key !== command.key)) return false;
    pending.current = command;
    const started = lifecycleEpoch.current;
    setBusy(true); setError("");
    try {
      const result = await client.command(command);
      if (started !== lifecycleEpoch.current) return false;
      pending.current = null; setUnconfirmed(false); setOperation(result);
      if (result.state === "failed") { setError("原操作未完成，请核对结果后重新提交。"); return false; }
      try { await load(); } catch (caught) { showError(caught); }
      return true;
    } catch (caught) {
      if (started !== lifecycleEpoch.current) return false;
      const unknown = caught instanceof RestartApiError && caught.unconfirmed;
      if (unknown) { setUnconfirmed(true); setError("请求结果尚未确认，请重试原请求核对结果。"); }
      else { pending.current = null; setUnconfirmed(false); showError(caught); }
      return false;
    } finally { if (started === lifecycleEpoch.current) setBusy(false); }
  };
  const selectedAccount = accounts.find(a => a.id === accountId);
  const selectedDepartment = departments.find(d => d.id === departmentId);
  const disabled = busy || unconfirmed;
  const navigationLocked = disabled || childLocked;
  const panes = me ? workspacePanes(me) : [];
  const activePane = panes.find(value => value.id === pane)?.id ?? panes[0]?.id;
  const workScope = me?.work_scopes?.find(value => value.key === scopeKey) ?? me?.work_scopes?.[0];
  const contextKey = me && JSON.stringify([me.user_id, me.access_revision, me.context_revision, me.capabilities, me.role_assignments]);
  useEffect(() => { onLockedChange?.(navigationLocked); }, [navigationLocked, onLockedChange]);
  useEffect(() => () => onLockedChange?.(false), [onLockedChange]);
  return <main className="restart-app restart-workspace-layout">
    <aside className="restart-sidebar">
      <div className="restart-space-label"><span className="restart-space-avatar"><LayoutGrid aria-hidden="true" size={19} /></span><div><strong>{me?.account_kind === "customer" ? "客户工作台" : "企业工作空间"}</strong><span>WORKSPACE</span></div></div>
      {me && <nav aria-label="工作台功能">{navigationGroups.map(group => {
        const available = group.ids.flatMap(id => panes.filter(value => value.id === id));
        return available.length > 0 && <div className="restart-navigation-group" key={group.label}><p>{group.label}</p>{available.map(value => {
          const Icon = panePresentation[value.id].icon;
          return <button key={value.id} disabled={navigationLocked} aria-pressed={activePane === value.id} onClick={() => { setPane(value.id); setOperation(null); setError(""); }}><Icon aria-hidden="true" size={18} /><span>{value.label}</span>{activePane === value.id && <span className="restart-nav-indicator" aria-hidden="true" />}</button>;
        })}</div>;
      })}</nav>}
      <div className="restart-sidebar-bottom"><div className="restart-sidebar-guidance"><ShieldCheck aria-hidden="true" size={19} /><p>知识各有所属<br /><span>仅呈现你当前有权访问的内容</span></p></div>{me && <div className="restart-profile"><span className="restart-user-avatar">{(me.display_name || me.username).slice(0, 1).toLocaleUpperCase()}</span><div><strong>{me.display_name || me.username}</strong><span>{labels[me.account_kind]}工作空间</span></div></div>}</div>
    </aside>
    <div className="restart-work-area">
    <header className="restart-page-header"><div><span className="restart-eyebrow">工作台 <ArrowUpRight aria-hidden="true" size={12} /> {panes.find(value => value.id === activePane)?.label ?? "账号"}</span><h1>{panes.find(value => value.id === activePane)?.label ?? (me?.account_kind === "customer" ? "客户工作台" : "员工与治理工作台")}</h1><p>{activePane ? panePresentation[activePane].description : "正在读取你的知识工作空间。"}</p></div>
      <div className="restart-page-actions"><button disabled={navigationLocked} onClick={() => { setError(""); void load().catch(showError); }}><RefreshCw aria-hidden="true" size={15} />刷新</button><button className="restart-ghost" disabled={navigationLocked} onClick={() => { contextEpoch.current += 1; lifecycleEpoch.current += 1; setMe(null); setAccounts([]); setDepartments([]); setOperation(null); void logout(); }}><LogOut aria-hidden="true" size={15} />退出登录</button></div>
    </header>
    {error && <section role="alert" className="restart-alert">{error}
      {unconfirmed && <button disabled={busy} onClick={() => pending.current && void execute(pending.current)}>重试原请求</button>}
      {!me && <button onClick={() => void reauthenticate()}>重新登录</button>}
    </section>}
    {operation && <section role="status" className="restart-status">
      {operation.state === "applied" ? "操作已生效" : operation.state === "failed" ? "操作未完成" : "已受理，身份状态待核对"}
      <button onClick={() => void inspect(operation.operation_id)}>查询操作状态</button>
    </section>}
    {me && <>
      {navigationLocked && <p role="status">当前请求尚未结束，请先在本页核对原请求，再切换工作范围。</p>}
      {!["identity", "customers", "knowledge", "business", "agents"].includes(activePane ?? "") && Boolean(me.work_scopes?.length) && <label className="restart-scope">资料与审核工作范围<select value={workScope?.key} disabled={navigationLocked} onChange={event => setScopeKey(event.target.value)}>{me.work_scopes!.map(scope => <option key={scope.key} value={scope.key}>{scope.label}</option>)}</select><span>范围筛选沿用当前全部角色，具体操作仍逐项核验权限。</span></label>}
    </>}
    {!me ? <p className="restart-loading-state">{error ? "当前工作内容已撤下，请刷新核对账号与权限。" : "正在读取当前账号…"}</p> : !me.capabilities.includes("identity.admin") ? <section className="restart-account-summary"><CircleCheck aria-hidden="true" size={17} /><h2>当前账号</h2><p>{me.username} · {labels[me.account_kind]}</p></section> : activePane === "identity" && <>
      <nav aria-label="组织管理"><button aria-pressed={view === "accounts"} onClick={() => setView("accounts")}>账号</button><button aria-pressed={view === "departments"} onClick={() => setView("departments")}>部门</button></nav>
      <div className="restart-columns"><section>
        <h2>{view === "accounts" ? "账号列表" : "部门列表"}</h2>
        {view === "accounts" ? <ul>{accounts.map(a => <li key={a.id}><button onClick={() => setAccountId(a.id)}>{a.username}</button><span>{labels[a.account_kind]} · {labels[a.status]}</span></li>)}</ul> : <ul>{departments.map(d => <li key={d.id}><button onClick={() => setDepartmentId(d.id)}>{d.name}</button><span>{labels[d.status]}</span></li>)}</ul>}
        {view === "accounts" ? <CreateAccount execute={execute} disabled={disabled} /> : <DepartmentEditor departments={departments} execute={execute} disabled={disabled} />}
      </section><section>
        {view === "accounts" && selectedAccount && <AccountEditor key={`${selectedAccount.id}:${selectedAccount.revision}`} account={selectedAccount} departments={departments} execute={execute} disabled={disabled} inspect={inspect} />}
        {view === "departments" && selectedDepartment && <DepartmentEditor key={`${selectedDepartment.id}:${selectedDepartment.revision}`} department={selectedDepartment} departments={departments} execute={execute} disabled={disabled} />}
        {((view === "accounts" && !selectedAccount) || (view === "departments" && !selectedDepartment)) && <div className="restart-empty-panel"><span><FileText aria-hidden="true" size={30} strokeWidth={1.35} /></span><h3>{view === "accounts" ? "让每个账号，各得其所" : "让组织关系，清晰有序"}</h3><p>{view === "accounts" ? "选择一个账号，查看身份、部门和管理角色。" : "选择一个部门，查看层级和当前状态。"}</p><small>所有变更均按当前权限执行并留痕。</small></div>}
      </section></div>
    </>}
    {me && activePane === "knowledge" && <KnowledgeWorkbench key={`${contextKey}:knowledge`} allowWeb={me.capabilities.includes("web.search")} client={client} permissionFailure={showError} onLockedChange={childActivity} />}
    {me && activePane === "agents" && <AgentWorkbench key={`${contextKey}:agents`} client={client} permissionFailure={showError} onLockedChange={childActivity} />}
    {me && activePane === "business" && <BusinessWorkbench key={`${contextKey}:business`} me={me} client={client} permissionFailure={showError} onLockedChange={childActivity} />}
    {me && activePane && !["identity", "knowledge", "business", "agents"].includes(activePane) && <DomainWorkbench key={`${contextKey}:${activePane}:${workScope?.key ?? "all"}`} me={me} client={client} pane={activePane} workScope={workScope} permissionFailure={showError} onLockedChange={childActivity} />}
    </div>
  </main>;
}
