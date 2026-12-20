import type { Me } from "./api";

export type WorkPane = "identity" | "knowledge" | "business" | "documents" | "files" | "reviews" | "lifecycle" | "audit" | "customers" | "agents";

export function workspacePanes(me: Me): { id: WorkPane; label: string }[] {
  const has = (name: string) => me.capabilities.includes(name);
  const panes: { id: WorkPane; label: string }[] = [];
  if (has("identity.admin")) panes.push({ id: "identity", label: "组织与账号" });
  if (has("knowledge.search")) panes.push({ id: "knowledge", label: "搜索与问答" });
  if (has("agent.use")) panes.push({ id: "agents", label: "智能体接入" });
  if (has("business.read")) panes.push({ id: "business", label: has("business.manage") ? "业务记录与来源" : "业务记录" });
  if (has("documents.read")) panes.push({ id: "documents", label: me.account_kind === "customer" ? "客户资料" : "资料工作台" });
  if (has("files.upload")) panes.push({ id: "files", label: "上传与候选" });
  if (has("approvals.read")) panes.push({ id: "reviews", label: "发布与审核" });
  if (["personal_purge.results", "personal_purge.operations", "maintenance.handovers", "recovery.operations"].some(has)) panes.push({ id: "lifecycle", label: "接管与清除" });
  if (["audit.governance", "audit.operations", "security.events.read", "security.retention.manage"].some(has) || has("documents.worklist")) panes.push({ id: "audit", label: "日志与安全" });
  if (has("customer.admin") || has("customer.membership.read")) panes.push({ id: "customers", label: "客户单位归属" });
  return panes;
}
