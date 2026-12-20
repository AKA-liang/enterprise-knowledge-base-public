# 本地安全、备份密钥与恢复

## 备份与密钥

新建全量备份将数据库、原件与原生工件逐文件加密，使用随机 12 字节 nonce；认证上下文绑定实例、备份、文件引用和密钥 ID，防止密文跨位置替换。清单保留大小/摘要和独立事实签名，不保存明文正文或密钥。解密后仍核对原字节摘要及恢复前的当前事实。

实现使用 [cryptography AESGCM](https://cryptography.io/en/latest/hazmat/primitives/aead/#cryptography.hazmat.primitives.ciphers.aead.AESGCM)。不截断认证标签，不重复使用固定 nonce，不自动回退到明文。算法提供的保护依赖密钥保密；密钥与备份一起泄露不能由加密补救。

```powershell
$env:PYTHONPATH = Join-Path (Get-Location) backend
.\.venv\Scripts\python.exe -m app.restart.backup_keys init
.\.venv\Scripts\python.exe -m app.restart.backup_keys status
.\.venv\Scripts\python.exe -m app.restart.backup_keys rotate
```

默认独立密钥文件在 `secrets/restart-backup/<instance_id>.json`；也可在明确的本地配置中指定 `RESTART_BACKUP_KEYRING_FILE`。本轮不改现有 `.env.restart`。本地个人库为其独立运行目录显式指定密钥位置，并在首次初始化时创建。

命令只输出算法和密钥 ID，不输出密钥。初始化拒绝覆盖已有文件；轮换保留所有旧密钥，旧包不重写，新包使用新活动密钥。达到 64 个保留密钥后明确拒绝继续轮换，须核对备份库存及保留策略，不自动删除旧密钥。请把恢复所需密钥保存在与备份分离、受控的位置；跨设备恢复安排另行验收。

密钥文件及其专用目录须为普通路径，不接受链接、硬链接或与资料/备份/事实目录重叠。

## 恢复演练

恢复必须先到独立空目标，重放当前清除/安全/授权等事实并核验工件，再核对身份并开放。旧智能体任务不恢复。开放恢复目标会封锁旧实例，演练只使用独立验收副本，不能对当前个人库或主实例直接试开恢复。
