# 开发指南

使用 Python 3.12、Node.js 24、pnpm 11.9.0 和 PowerShell 7。以下命令在仓库根目录执行。

## 环境与配置

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e "backend[dev,restart-files]" -i https://pypi.tuna.tsinghua.edu.cn/simple
pnpm.cmd install --frozen-lockfile --registry https://registry.npmmirror.com
if (-not (Test-Path -LiteralPath .env.restart)) { Copy-Item -LiteralPath .env.restart.example -Destination .env.restart }
```

后端使用 PostgreSQL；SQLite 仅允许显式 test 环境。第一次创建独立新版实例时，由管理员明确设置连接、实例、签名密钥和真实身份参数，再显式初始化：

```powershell
$env:PYTHONPATH = Join-Path (Get-Location) backend
.\.venv\Scripts\python.exe -m app.restart.cli init
.\.venv\Scripts\python.exe -m app.restart.cli bootstrap --username YOUR_ADMIN --subject YOUR_VERIFIED_OIDC_SUBJECT
```

在 .env.restart 中配置独立的数据目录、OIDC 和密钥。使用本地服务前核对地址和权限。不要提交任何真实配置。

## 启动与测试

分别运行 pnpm api:dev 和 pnpm web:dev，使用前端输出的本地地址。测试命令如下。

~~~powershell
.\.venv\Scripts\python.exe -m pytest backend/restart_tests
pnpm web:lint
pnpm web:test
pnpm web:build
~~~

需要容器时，参考 compose.yaml 与 .env.restart.runtime.example。请先完成数据库初始化。首次尝试请使用隔离环境和模拟资料。

### 数据库迁移和并发问答回归

运行上述后端测试前，将 `RESTART_TEST_POSTGRES_URL` 指向独立的 PostgreSQL 17 测试库，库名以 `rag_restart_test` 开头。测试账号需能创建和删除隔离的测试模式。未设置连接时，相关用例会跳过。不要使用业务库。

- 迁移到当前版本后，核对应用表名与模型定义，并保留 Alembic 版本表。业务数据表在独立模式中核对。
- 同一用户同时提交相同问题和相同请求编号时，两个响应应返回同一任务，后台只调用一次模型。用原编号改问其他问题应返回冲突。用户权限变化后，旧权限不能继续使用。

## 可选计算服务

默认无需访问外部 GPU。scripts/spark 下的 SSH 别名、主机、端口和服务目录均为示例。请按授权环境配置，核对主机指纹，并设置 RESTART_OCR_API_KEY 和 RESTART_RETRIEVAL_API_KEY 环境变量。configure_local.py 从本地私有配置或这两个环境变量读取凭据。需要跳板连接时使用 --transport tunnel，直连使用 --transport direct。
