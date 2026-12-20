# HTTP 与 MCP 智能体接入

实际工具与字段以 [OpenAPI](api/restart-openapi.yaml) 和运行时 tools/list 为准。

## 身份与入口

注册的自有客户端使用实际员工或登录客户的 OIDC Bearer 令牌，issuer/audience 必须对应当前部署，签名中的 azp/client_id 必须属于配置的 `RESTART_AGENT_CLIENT_IDS`。不要在参数里放 user_id、角色或自报 caller_ref。员工代上传属于本人，客户只有原始资料/业务读取，访客没有 agent 入口。

工作台“智能体接入”可读取本人任务、限额和当前工具清单，并结束本人任务。HTTP 入口 `/api/v1/agent/calls` 与 MCP 入口 `/api/v1/agent/mcp` 调用同一服务。MCP 是无状态 Streamable HTTP：每个 POST 带有效身份，Accept 同时接受 `application/json, text/event-stream`，初始化后带协商的 MCP-Protocol-Version。不发放 MCP 会话 ID；GET 返回 405（不提供可选 SSE 监听），通知返回 202 空体。

未认证的 MCP 请求返回 401 和资源元数据地址：`/.well-known/oauth-protected-resource/api/v1/agent/mcp`。配置 canonical `RESTART_AGENT_PUBLIC_BASE_URL`；授权登录/发令牌由既有 IdP 完成，知识库不增加长期服务身份。

## 一次读取任务

1. 调 `start_task`，默认 `web_enabled=false`。创建后最长 30 分钟，不因重复读或重试延长。
2. 调 `search_documents` 或 `query_records`，取得当前权限内的片段/原值及明确来源引用；不推断全库总数，不绕过字段白名单、处理限制和当前版本。
3. 需要原件时用具体 document_id/version_id 调 `read_file`，取得受控相对 content_url、摘要和截止时间。用同一实际账号的有效认证请求该 URL；每次及 Range 都重验当前资格，链接最长 5 分钟且不超过任务期限。
4. 完成后调 `finish_task`，读取逐副本回执。`cleanup_complete=false` 表示入口已停止使用而物理清理未完成；由显式清理 worker 重试，也可从工作台重试。重试未知结果继续原 request_key；已确认清理失败后再发新命令。

HTTP 创建任务示例（ID/令牌由当前环境取得；示例不含凭据）：

```json
{
  "name": "start_task",
  "arguments": {"web_enabled": false},
  "request_key": "stable-client-task-key-001"
}
```

同一任务检索：

```json
{
  "name": "search_documents",
  "arguments": {
    "task_id": "00000000-0000-0000-0000-000000000001",
    "search": {"query": "员工直接输入的问题", "match_mode": "natural"}
  }
}
```

MCP 工具参数位于 `tools/call.params.arguments`，写入/下载链接/联网工具的稳定 request_key 也放在 arguments 内，服务端提取后按公开工具 schema 校验。普通 HTTP 则把 request_key 放在 AgentInvocation 顶层，如上例。工具错误用 MCP `isError` 和结构化安全错误返回；HTTP 工具使用对应 HTTP 错误信封。具体错误不自动触发改身份、换键或重复付费调用。

## 代上传与主动联网

员工 `start_upload` → `upload_part` → `complete_upload` 沿用统一接纳。分片为 Base64，附实际 SHA256，遵守服务配置的分片/64 MiB 原件上限；提交不等于生效，后续仍要扫描、解析及必要审核。上传只绑定当前本人任务，不借用普通上传或其他任务的 ID。

只有用户明确选择后创建 `web_enabled=true` 的员工任务，才允许 `web_search`。search.question 是用户当次原问题，search.keywords 可选且只能来自用户明确输入；实际出站为关键词连接或原问题，不携带内部片段、会话历史或模型扩写。联网服务独立配置，不能复用原件下载令牌或自动借用聊天模型密钥。网络结果是摘要并带 URL/时间，不能冒充完整原件。

网页完整保存由工作台独立确认留存后执行，可信适配器重新获取完整、允许留存的正文进入本人私有库及统一扫描/解析。不完整、受限、摘要或来源失败均不会记保存成功。保存副本不随原网页更新，普通共享仍须原审核流程。

## 限额与验收边界

开发起始限额为每个实际账号每分钟 60 次工具调用、最多 3 个未结束任务；超限返回 429。处理限制不允许把下载权直接当作外部处理许可。任务副本与资料原件、独立事实和备份分开，结束/到期/实际失权失效并清理受管副本；个人特殊清除不等 TTL，恢复备份也不重开旧任务或链接。
