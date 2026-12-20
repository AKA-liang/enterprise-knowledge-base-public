# 开发指南

使用 Python 3.12、Node.js 24、pnpm 11.9.0 和 PowerShell 7。以下命令在仓库根目录执行。

## 选择验证方式

- 只想确认源码可用时，先安装依赖，再运行下方的本地检查。无需创建管理员或连接业务数据库。
- 要搭建独立实例时，再准备 PostgreSQL、身份认证和数据目录，按顺序初始化和启动。

## 环境与配置

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e "backend[dev,restart-files]" -i https://pypi.tuna.tsinghua.edu.cn/simple
pnpm.cmd install --frozen-lockfile --registry https://registry.npmmirror.com
if (-not (Test-Path -LiteralPath .env.restart)) { Copy-Item -LiteralPath .env.restart.example -Destination .env.restart }
```

## 本地检查

在根目录使用 PowerShell 运行。默认测试不要求生产账号。要包含数据库迁移和并发回归，请先按下方说明设置独立测试库。查看 pytest 最后一行的通过和跳过数量。

```powershell
$env:PYTHONPATH = Join-Path (Get-Location) backend
.\.venv\Scripts\python.exe -m ruff check backend/app backend/scripts backend/restart_tests
.\.venv\Scripts\python.exe -m ruff format --check backend/app backend/scripts backend/restart_tests
.\.venv\Scripts\python.exe -m pytest -rs backend/restart_tests
pnpm web:lint
pnpm web:test
pnpm web:build
```

## 初始化独立实例

先编辑 `.env.restart`，填写独立 PostgreSQL 连接、数据目录、实例参数、OIDC 和签名密钥。SQLite 仅供显式测试环境使用。将下方两个占位符替换为管理员用户名和已核实的身份标识。请勿提交真实配置。

```powershell
$env:PYTHONPATH = Join-Path (Get-Location) backend
.\.venv\Scripts\python.exe -m app.restart.cli init
.\.venv\Scripts\python.exe -m app.restart.cli bootstrap --username YOUR_ADMIN --subject YOUR_VERIFIED_OIDC_SUBJECT
```

## 启动服务

在仓库根目录的两个终端分别运行 `pnpm api:dev` 和 `pnpm web:dev`。API 默认监听 `127.0.0.1:18083`，网页地址以第二个终端的输出为准。先用测试资料核对上传、检索、引用和访问权限。

需要容器时，参考 compose.yaml 与 .env.restart.runtime.example。请先完成数据库初始化。首次尝试请使用隔离环境和模拟资料。

## 数据库迁移和并发问答回归

运行上述后端测试前，将 `RESTART_TEST_POSTGRES_URL` 指向独立的 PostgreSQL 17 测试库，库名以 `rag_restart_test` 开头。测试账号需能创建和删除隔离的测试模式。未设置连接时，相关用例会跳过。不要使用业务库。

- 迁移到当前版本后，核对应用表名与模型定义，并保留 Alembic 版本表。业务数据表在独立模式中核对。
- 同一用户同时提交相同问题和相同请求编号时，两个响应应返回同一任务，后台只调用一次模型。用原编号改问其他问题应返回冲突。用户权限变化后，旧权限不能继续使用。

## 如何读懂 Restart CI

从 [工作流](.github/workflows/restart-ci.yml) 的具体提交进入 **backend** 和 **frontend**。后端先检查 Ruff 规则和格式，再连接一次性 PostgreSQL 17，运行整个 `backend/restart_tests`。前端在 Node.js 24 上按锁文件安装依赖，重新生成接口类型并核对差异，然后检查代码、运行测试、打包。如果类型检查步骤报差异，先在根目录执行 `pnpm types:generate`，核对接口定义和生成文件后一起提交。

应用的 HTTP 请求继续使用 httpx。Starlette 的测试客户端使用开发依赖 httpx2。旧虚拟环境若出现 TestClient 弃用提示，重新安装上面的开发依赖并执行 `python -m pip check`，不要卸载应用的 httpx。

查看后端日志末尾的 `SKIPPED` 行，或下载本次运行的 `restart-backend-results`，在 `backend.xml` 内按测试名查找 `skipped`、`failure` 和 `error`。安装失败或测试进程提前中断时可能没有报告，需要回看第一个失败步骤。默认 CI 应实际运行下方的 MCP 用例。只有下一节列出的五项需要额外服务或资料授权。若还有大量 PostgreSQL 跳过，先检查测试库连接和服务健康状态。

### 在本机验证官方 MCP 客户端

在新 PowerShell 窗口中完成上面的后端安装，设置指向一次性数据库的 `RESTART_TEST_POSTGRES_URL`（驱动前缀为 `postgresql+psycopg://`）。以下命令从仓库根目录运行，独立安装客户端，以免 SDK 依赖改变应用运行环境。安装依赖需要访问包源。验收只使用回环 HTTP、合成文本和本机测试数据源，无需模型密钥。

```powershell
$env:PYTHONPATH = Join-Path $PWD backend
$client = Join-Path $env:TEMP ("restart-mcp-" + [guid]::NewGuid())
.\.venv\Scripts\python.exe -m venv $client
$env:RESTART_AGENT_CLIENT_PYTHON = Join-Path $client 'Scripts/python.exe'
& $env:RESTART_AGENT_CLIENT_PYTHON -m pip install "./backend[restart-agent-client-test]"
$env:RESTART_RUN_AGENT_CLIENT = '1'
.\.venv\Scripts\python.exe -m pytest -rs backend/restart_tests/test_agent_real.py::test_official_mcp_client_actual_http_upload_native_read_and_cleanup
```

应看到 `1 passed`。检查本次生成的 `tmp/restart-verification/e/official-mcp-client.json`，核对 SDK 1.26.0、上传、检索、原文读取、网页查询和结束任务，以及 `cleanup_complete`。可用 `RESTART_E_REPORT_DIR` 指定独立报告目录。若提示找不到客户端，先验证上述解释器路径和安装结果。若连接超时，检查代理是否绕过 `127.0.0.1` 与 `localhost`。保留此窗口中的环境变量运行全套后端测试即可复现 CI 的选择范围。

### 五项按需验收

以下测试默认跳过。真实服务的成功率、计费、文档权限与恢复结果需在获准的独立环境中另行验收。不要把真实配置、调用记录、文档清单或报告放进公共仓库或 CI 附件。

| 测试文件和用例关键词 | 验收内容 | 额外条件 |
| --- | --- | --- |
| `test_agent_real.py` · `retained_model` | 同时引用内部资料和网页，保存后再问答 | 真实模型 |
| `test_business_real.py` · `real_model` | 检查 HTTP 测试数据源的授权与答案引用 | 真实模型 |
| `test_knowledge_real.py` · `real_parser` | 多格式解析、公式保存值、图片表格和多页定位 | LibreOffice、中文字体和 OCR，无需模型 |
| `test_knowledge_real.py` · `real_file_search` | 从文档导入到检索、问答、引用和原文核对 | 同上，另需真实模型 |
| `test_local_acceptance.py` · `real_project_docs` | 项目文档入库、私有边界、回答质量、检索负载和加密恢复 | 真实模型、允许处理的项目资料、独立测试库 |

- 模型连接由 `RESTART_CHAT_BASE_URL`、`RESTART_CHAT_MODEL`、`RESTART_CHAT_API_KEY` 提供。仅使用已授权的地址和预算。单独运行解析用例时只需配置解析服务，避免为了单测解析而启用全套模型调用。
- 解析需要 `RESTART_OFFICE_EXECUTABLE` 指向 LibreOffice 的可执行文件，测试夹具读取 `C:/Windows/Fonts/msyh.ttc`。配置 `RESTART_OCR_MODE=spark`、`RESTART_OCR_BASE_URL` 和 `RESTART_OCR_API_KEY`。OCR 会处理生成的图片，必须核对服务边界。应用配置可由私有 `.env.restart` 提供，测试开关必须在启动 pytest 前写入进程环境。
- 前四项共用 `RESTART_RUN_REAL_COMPONENTS=1`。获准后仅运行目标用例。例如只检查解析时，在专用窗口运行以下命令，完成后清除开关。不要直接运行整个文件。

```powershell
$env:RESTART_RUN_REAL_COMPONENTS = '1'
try {
    .\.venv\Scripts\python.exe -m pytest -rs backend/restart_tests/test_knowledge_real.py::test_real_parser_format_matrix_and_original_saved_values
} finally {
    Remove-Item Env:RESTART_RUN_REAL_COMPONENTS
}
```

项目文档验收另用 `RESTART_RUN_PROJECT_ACCEPTANCE=1`。先检查 [取材范围](backend/restart_tests/project_corpus.py)。它包括仓库介绍文档、`docs/` 下的 Markdown 和指定接口文件，也会收集未被忽略的新文件。务必先在干净副本里核对 `git ls-files --cached --others --exclude-standard -- "*.md" docs/api/restart-openapi.yaml`。模型可能收到原文片段，调用次数未固定。只有确认资料范围、接收方和费用后，才在单独进程设置开关，运行 `python -m pytest -rs backend/restart_tests/test_local_acceptance.py::test_real_project_docs_private_quality_search_and_encrypted_recovery`（使用应用虚拟环境）。完成后关闭该进程，按授权范围保存或清理报告和测试库。

## 可选计算服务

默认无需访问外部 GPU。scripts/spark 下的 SSH 别名、主机、端口和服务目录均为示例。请按授权环境配置，核对主机指纹，并设置 RESTART_OCR_API_KEY 和 RESTART_RETRIEVAL_API_KEY 环境变量。configure_local.py 从本地私有配置或这两个环境变量读取凭据。需要跳板连接时使用 --transport tunnel，直连使用 --transport direct。
