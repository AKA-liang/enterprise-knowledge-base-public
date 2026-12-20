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
.\.venv\Scripts\python.exe -m pytest backend/restart_tests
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

## 可选计算服务

默认无需访问外部 GPU。scripts/spark 下的 SSH 别名、主机、端口和服务目录均为示例。请按授权环境配置，核对主机指纹，并设置 RESTART_OCR_API_KEY 和 RESTART_RETRIEVAL_API_KEY 环境变量。configure_local.py 从本地私有配置或这两个环境变量读取凭据。需要跳板连接时使用 --transport tunnel，直连使用 --transport direct。
