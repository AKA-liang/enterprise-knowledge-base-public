# 企业知识库架构文档

更新时间：2026-10-29。面向开发、运维和技术交接；项目价值及使用场景见[项目介绍](PROJECT_OVERVIEW.md)。本文描述当前仓库实现，部署配置不等于运行状态，历史验收不等于生产验收。

## 1. 系统边界与总体结构

系统采用前后端分离的模块化后端，耗时处理由独立进程执行。业务状态与持久任务存入 PostgreSQL，原件及派生工件由受管文件存储保存。当前实现不依赖旧版 Celery、RabbitMQ、MinIO 或 Qdrant 服务；向量记录存于业务数据库，当前授权候选的向量匹配在应用内完成。

```mermaid
flowchart LR
    Web["React 工作台"] --> API["FastAPI 业务 API"]
    Agent["员工或客户智能体"] --> API
    Web --> IdP["OIDC / Keycloak"]
    IdP --> API
    API --> DB[("PostgreSQL：业务、任务、片段与向量")]
    API --> Store["受管原件与派生工件"]
    API --> Control["独立控制事实"]
    Worker["文件、问答、来源与治理后台进程"] --> DB
    Worker --> Store
    Worker --> Control
    Worker --> Scan["ClamAV 扫描"]
    Worker --> GPU["GPU：OCR、向量化、重排"]
    API --> GPU
    Worker --> LLM["已配置问答模型"]
    Sources["业务来源适配器"] --> Worker
```

图中 IdP 到 API 表示身份验证关系，不表示身份服务主动转发业务请求。业务 API 使用已验证身份构造当前访问上下文；GPU 和问答模型不承担账号授权。资料能被下载，不自动意味着允许送往外部处理服务。

应用入口为 [restart_main.py](../backend/app/restart_main.py)，实际应用组装在 [application.py](../backend/app/restart/application.py)。兼容入口 `app.main` 仅导入当前应用，没有恢复旧路由或旧后台调度。前端入口及工作台位于 [frontend/src/restart](../frontend/src/restart)。

## 2. 模块职责与接口

以下实现文件均位于 [backend/app/restart](../backend/app/restart)，表格用于接手定位，字段契约统一查阅 [OpenAPI](api/restart-openapi.yaml)。

| 模块 | 主要职责 | 实现入口 |
| --- | --- | --- |
| 应用与身份 | 路由组装、OIDC 验证、账号与组织、当前身份上下文 | `application.py`、`identity.py`、`security.py`、`context.py` |
| 资料与治理 | 当前版本、共享授权、审核、维护责任及生命周期 | `documents.py`、`approvals.py`、`version_reviews.py`、`personal_lifecycle.py` |
| 文件处理 | 上传接纳、受管存储、扫描、Office／PDF／图片解析 | `intake.py`、`file_store.py`、`file_worker.py`、`parsing.py` |
| 检索与问答 | 授权候选、BM25、GPU 融合排序、回答与引用 | `knowledge.py`、`gpu_retrieval.py`、`chat_worker.py`、`chat_model.py` |
| 向量与 GPU | 向量生成与验签、OCR 适配、远程计算 | `embeddings.py`、`embedding_worker.py`、`gpu_ocr.py`、`gpu_client.py` |
| 业务与来源 | 业务对象查询、字段权限、来源登记、更新及删除同步 | `business.py`、`sources.py`、`source_worker.py`、`source_poller.py` |
| 联网与智能体 | 联网查询和网页保存、任务限额、HTTP / MCP、受管副本 | `web.py`、`web_provider.py`、`agent.py`、`agent_routes.py`、`agent_cache.py` |
| 审计与恢复 | 安全审计、独立事实、保留与清除、备份及恢复 | `audit.py`、`control.py`、`retention.py`、`purge.py`、`backups.py`、`recovery.py` |

普通 API 位于 `/api/v1/`；HTTP 智能体入口 `/api/v1/agent/calls` 与 MCP 入口 `/api/v1/agent/mcp` 共用服务逻辑。MCP 使用无状态 Streamable HTTP，每次请求都携带实际账号身份。精确工具参数、错误信封、请求键和限额参见[智能体接入](AGENT_INTEGRATION.md)，不在本文件维护第二份接口定义。

前端使用 React、TypeScript、Vite 和 `oidc-client-ts`；后端使用 Python、FastAPI、SQLAlchemy，数据库迁移由 Alembic 管理。前端 `schema.d.ts` 从 OpenAPI 生成，不手工维护。开发环境和命令见[开发指南](../DEVELOPMENT.md)。

## 3. 数据关系与权限边界

| 数据组 | 关系及用途 |
| --- | --- |
| 身份与组织 | 用户通过 IdP subject 绑定身份；部门成员、治理角色和客户单位关系共同参与权限计算 |
| 资料与版本 | 一份资料关联多个不可变版本；版本绑定原件对象；资料指向当前有效版本及索引代次 |
| 接纳与候选 | 上传尝试、扫描回执、处理任务及候选版本记录接纳和审核过程，待审内容不覆盖当前发布内容 |
| 索引与向量 | 片段绑定索引代次和版本定位；向量绑定片段及来源摘要，通过签名和当前内容核验后使用 |
| 对话与引用 | 会话关联问答运行、回答段和实际引用；保存回答不生成额外资料访问权 |
| 业务来源 | 来源身份、同步状态与业务对象分别维护；业务对象授权独立于文档授权 |
| 智能体任务 | 任务关联实际主体、期限、下载授权及受管副本；到期、结束或失权后失效并清理 |
| 控制与审计 | 数据库审计和独立控制事实用于追踪操作及恢复核验；控制事实不能被普通数据库恢复忽略 |

当前模型以 `models.py`、`source_models.py`、`agent_models.py`、`web_models.py` 及迁移为准。阶段文档中的目标设计须结合当前实现和阶段验收阅读。

权限由当前事实决定：个人库默认仅本人可见；部门访问按有效直接成员关系计算，不从父子部门自动继承；系统管理员没有隐含的他人私有资料读取权。客户读取业务记录还受字段可见清单限制，访客仅访问已开放资料。

检索先筛选允许访问的有效资料，再读取并核验片段。外部处理前、回答提交与展示、引用和原件读取等关键步骤复核权限、版本、安全状态和处理策略。原件通过主体、用途、版本及期限绑定的受控接口读取，每次 Range 请求也复核，不暴露存储直链。撤权后不能通过历史回答或旧链接继续取得内容。

## 4. 关键处理链路

### 4.1 上传、解析与发布

```mermaid
flowchart TD
    Upload["分片上传与摘要核验"] --> Scan["ClamAV 扫描"]
    Scan -->|通过| Parse["解析或 GPU OCR"]
    Scan -->|感染或不可用| Stop["拒收、隔离或明确失败状态"]
    Parse --> Index["版本工件、片段与索引代次"]
    Index --> Gate["按资料及候选规则生效；共享按目标审核"]
    Gate --> Current["当前有效版本与授权范围"]
    Current --> Embed["后台补建合格片段向量"]
    Current --> Search["当前权限内检索"]
    Embed --> Search
```

接纳核对实际字节及摘要，扫描回执绑定原件对象。解析形成文本、表格、位置和质量标记；扫描 PDF／图片通过 OCR 获取文字及区域。低置信度区域保留原图定位，问答证据筛选排除不可靠内容。表格保留已保存值、公式和单元格位置，不把读取当作重新计算工作簿。

文件任务持久入库，并通过租约和执行令牌领取。过期任务重新领取后，旧结果不能覆盖新尝试或已撤回候选。解析完成、版本生效及共享审核是不同状态；待审、失败或被撤回内容不会直接成为普通读取入口。

### 4.2 向量补建与检索

`embedding_worker` 为合格资料补建向量，记录来源摘要与签名；查询时仍核验向量和当前片段、索引代次的绑定。已有文本检索不需要等待全部向量完成，接口会给出实际检索状态。

```mermaid
flowchart TD
    Query["用户问题"] --> Auth["当前权限、有效版本及内容核验"]
    Auth --> BM25["本地 BM25"]
    Auth --> Dense["合格向量与查询向量匹配"]
    BM25 --> Fusion["自然语言模式：RRF 候选融合"]
    Dense --> Fusion
    Fusion --> Rank["允许外发的候选重排"]
    Rank --> Evidence["检索结果或可靠问答证据"]
    Evidence --> Model["问答模型"]
    Model --> Check["提交与展示时复核"]
    Check --> Answer["回答段与实际使用的引用"]
```

该图描述已启用 GPU 的自然语言路径。文件名／关键词及未启用远程检索的模式走本地路径。BGE-M3 生成向量，应用在当前候选集合内计算相似度，RRF 合并词法与向量候选，再由 BGE-reranker-v2-m3 重排。受限资料保留本地排名，不因其他资料可外发而被一并发送。

GPU 不可用时检索可返回本地 BM25 结果并显式标注 `unavailable`；向量未齐为 `partial`，受处理策略限制可为 `restricted`，纯本地模式为 `local`。不能把这些状态写成完整语义检索成功。排序逻辑以 [gpu_retrieval.py](../backend/app/restart/gpu_retrieval.py) 为准。

### 4.3 问答、联网和智能体

问答运行持久入库，由 `chat_worker` 领取、构造证据计划、调用显式配置的模型并保存回答与引用。发出请求和提交结果时检查精确证据计划；证据不足明确拒答。外部模型结果未知时，过期任务标记 `MODEL_RESULT_UNCONFIRMED`，不自动重发可能重复计费的请求。

员工主动启用的联网请求使用用户当次问题或明确关键词，不自动携带内部片段和会话历史。网络摘要与内部来源分开表示；完整网页保存须另行确认并经允许留存的适配流程进入本人资料库。真实供应商适配仍须单独验收。

智能体先建立任务，再检索文档或业务原值；需要原件时获取受控链接，完成后结束任务并查看清理回执。任务结束与物理副本清理完成是两个事实。受管缓存 worker 负责后续清理，不能据此保证外部产品自行保存的内容已删除。

## 5. 部署与后台任务

| 部署形态 | 配置和特点 |
| --- | --- |
| 本机试用栈 | [compose.local.yaml](../compose.local.yaml)：PostgreSQL、Keycloak、ClamAV、API、Web 和后台进程，使用命名卷；默认入口绑定回环地址 |
| 本机局域网叠加 | [compose.local.lan.yaml](../compose.local.lan.yaml)：增加指定局域网地址的页面／登录绑定；实际使用见试用文档 |
| 通用运行模板 | [compose.yaml](../compose.yaml)：API、Web 和 `workers` profile，挂载显式数据目录；数据库、身份和扫描服务需另行配置，不是开箱即用生产环境 |
| GPU 计算服务 | 独立部署的 OCR、向量化和重排，通过受管连接供业务服务调用；知识库身份、原件和数据库仍在业务侧 |

本机默认配置启用 12 个服务，`source-poller` 额外受 `external-sources` profile 控制；这是配置数量，不是本轮运行盘点。通用模板的后台进程则均由 `workers` profile 控制。API 进程本身不会代替这些独立 worker 执行所有后台工作。

| 后台进程 | 任务 |
| --- | --- |
| `files` | 接纳后的扫描、解析及文件处理阶段 |
| `chat` | 有证据约束的模型问答 |
| `embeddings` | 向量补建与核验 |
| `sources` / `source-poller` | 来源事件处理／外部来源轮询 |
| `retention` / `purge` | 保留策略处理／特殊清除 |
| `agent-cache` | 任务副本到期、结束或失权后的清理 |

运行和初始化按[开发指南](../DEVELOPMENT.md)执行。已有试用环境可在项目根目录用 `pnpm.cmd docker:status` 和 `pnpm.cmd docker:doctor` 读取状态；健康检查不能替代真实推理、上传发布或权限业务验收。

当前服务拆分解决职责和耗时处理隔离，不构成已经验证的水平扩容或高可用承诺。

## 6. 故障处理、安全与恢复

| 场景 | 当前处理原则 |
| --- | --- |
| 扫描／解析失败 | 保留明确阶段和失败状态，按既有候选及重试流程处理；不能跳过扫描记为成功 |
| GPU 不可用或繁忙 | 检索显式降级；繁忙重试有界并重新核验授权；向量补建由后台继续推进 |
| 控制事实暂时不可用 | 请求可能返回 `503 CONTROL_FACTS_UNAVAILABLE`；持续轮询 worker 安全延后后重新核验，单次执行和其他错误不被吞掉 |
| 权限或版本变化 | 不沿用旧证据授权，拒绝过期结果或重新取得当前上下文 |
| 模型结果未知 | 保留原运行失败状态，不自动重复发送 |
| 原件或索引校验不符 | 拒绝使用未经核验内容，不静默生成答案 |

独立控制事实、签名及数据库水位用于检查恢复是否遗漏清除、安全和授权变化，不能据此承诺全系统不可回滚或不可篡改。审计记录与正文数据分开管理，外部长期保护仍属于正式运行验收。

新全量备份使用 AES-256-GCM 和独立可轮换密钥，恢复核对清单、签名及原字节摘要。密钥与备份分离；应用运行时的数据库、原件和索引仍依赖主机磁盘加密及目录权限，备份加密不代替运行数据保护。

恢复先进入独立空目标，重放当前控制事实并核验工件、身份后才开放；旧智能体任务不恢复。开放恢复目标会封锁旧实例，因此演练须使用独立副本。具体操作和已知限制见[安全与恢复](LOCAL_SECURITY_AND_RECOVERY.md)，本文不提供针对当前实例的直接恢复命令。
