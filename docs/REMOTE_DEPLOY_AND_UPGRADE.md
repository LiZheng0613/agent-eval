# 远程仓库发布与远程服务一键升级指南

本文对应 `billing-qa-bench` 多租户版本的远程演示、镜像发布与升级流程。
所有命令均在当前 Git worktree 根目录执行（Windows PowerShell 或 bash 均可）。

---

## 1. 当前演示环境

| 项 | 值 |
| :--- | :--- |
| 远程主机 | `42.192.113.96` |
| 部署目录 | `/opt/billing-qa-e2e` |
| 代码基线 | `8252c95` |
| 迁移 head | `d8e4a1f2c9b0` |
| 公网访问 | `http://42.192.113.96/`（远端 `.env.docker` 的 `WEB_BIND_HOST:WEB_PORT` 决定） |
| 健康检查 | `GET http://42.192.113.96/health` |

> 镜像版本由发布命令的 `--version` 指定，示例使用 `v1.2.0`；发布采用 API 蓝绿切换 + QA/DEV Worker 软排空。

如需仅本机安全访问，可走 SSH 隧道（远端前端端口为 80）：

```powershell
python C:\Users\l30013931\AppData\Local\Temp\opencode\tunnel.py 18080 80
# 然后访问 http://127.0.0.1:18080
```

演示账号由演示环境创建，**不要把生产密码写进仓库或镜像**；请向部署负责人获取。演示数据内置 `qa_viewer` / `qa_owner` / `qa_reviewer` / `qa_runner` 等角色样例（详见 [`DEMO_DATASET.md`](DEMO_DATASET.md)）。

---

## 2. 发布到远程 Git 仓库

当前仓库远端：

```text
origin  https://github.com/LiZheng0613/billing-qa-bench.git
```

发布到远程仓库前先确认分支与提交：

```bash
cd <当前 worktree>
git status

# 只提交代码/文档，不要提交 .env.docker
git add .
git commit -m "chore: release"

git push -u origin <branch>
```

发布标签（按实际发布版本创建）：

```bash
git tag -a v1.2.0 -m "release v1.2.0"
git push origin v1.2.0
```

注意事项：

- `.env.docker`、`backend/.env` 已在 `.gitignore` 中，禁止提交。
- GitHub 推送需要 PAT 或已配置的 SSH key；不要使用账号密码明文。
- 如需合并到 `master`，通过 Pull Request 审核后合并。
- 远程仓库只存代码与文档，不存演示数据库、Trace 文件、镜像 tar 包。

---

## 3. 远程服务手动部署 / 升级

远程目录结构：

```text
/opt/billing-qa-e2e
├── .env.docker            # 生产/demo 环境变量（不随源码覆盖）
├── docker-compose.yml
├── deploy/compose/        # demo / prod / external-db 叠加层
├── deploy/scripts/release.sh
├── backend/ frontend/
└── release-*.log          # 发布日志
```

### 3.1 源码构建 + 发布（首次/开发环境）

```bash
ssh -p 443 root@42.192.113.96
cd /opt/billing-qa-e2e
./deploy/scripts/release.sh deploy --version v1.2.0 --build --demo
```

- `--build` 会在远端重新构建 backend / frontend。
- `--demo` 启用内置 Mock LLM / Target / Capability，并写入演示数据。
- 首次冷构建约 1–3 分钟；发布脚本本身约 16–35 秒返回，旧 Worker 后台软排空。

### 3.2 预构建镜像发布（生产推荐）

生产不建议在发布脚本中构建镜像。CI 完成镜像构建/推送后，远端只做部署：

```bash
./deploy/scripts/release.sh deploy --version v1.2.0
```

部署脚本会在 25 秒内返回，旧 Worker 后台软排空。

### 3.3 回滚

```bash
./deploy/scripts/release.sh rollback --version v1.1.0 --demo
```

回滚同样走蓝绿 API + Worker 软排空；需要目标版本镜像已存在。

### 3.4 健康检查

```bash
# 默认 127.0.0.1:8080；如远端 .env.docker 改为 0.0.0.0:80，则替换端口
curl -fsS http://127.0.0.1:${WEB_PORT:-8080}/health
curl -fsS http://127.0.0.1:${WEB_PORT:-8080}/api/v1/ops/workers   # 需管理员 Token
```

---

## 4. 一键升级远程服务

脚本：`deploy/scripts/remote-upgrade.ps1`

### 4.1 一次性配置免密 SSH

```powershell
# Windows 生成密钥（已有可跳过）
ssh-keygen -t rsa -b 4096

# 把公钥安装到远端（会提示一次服务器密码）
type $env:USERPROFILE\.ssh\id_rsa.pub |
  ssh -p 443 root@42.192.113.96 "mkdir -p ~/.ssh && cat >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys"
```

验证：

```powershell
ssh -p 443 -i $env:USERPROFILE\.ssh\id_rsa root@42.192.113.96 "echo OK"
```

### 4.2 一键升级

```powershell
# 源码构建并发布（首次/代码变更）
.\deploy\scripts\remote-upgrade.ps1 -Version v1.2.0 -Build -Demo

# 使用 CI 预构建镜像（推荐，秒级）
.\deploy\scripts\remote-upgrade.ps1 -Version v1.2.0 -Demo

# 只校验源码包、上传、解包和 release.sh 语法，不重启服务
.\deploy\scripts\remote-upgrade.ps1 -NoDeploy
```

> `remote-upgrade.ps1` 使用 `git archive HEAD` 打包，因此必须先提交代码；未提交的 Compose 目录调整不会进入远端包。

脚本行为：

1. 校验 Git 工作区干净；
2. `git archive` 打包当前 HEAD（不含 `.env.docker`）；
3. `scp` 上传到远端部署目录；
4. 远端备份并恢复 `.env.docker` 与 `deploy/nginx/upstream_api.inc`，解包源码；
5. 执行 `bash -n deploy/scripts/release.sh`；
6. 执行 `release.sh deploy`；
7. `curl /health` 验证。

参数：

| 参数 | 默认 | 说明 |
| :--- | :--- | :--- |
| `-Version` | `demo-yyyyMMddHHmm` | 发布版本/镜像 tag |
| `-RemoteHost` | `42.192.113.96` | 服务器地址 |
| `-Port` | `443` | SSH 端口 |
| `-User` | `root` | SSH 用户 |
| `-RemoteDir` | `/opt/billing-qa-e2e` | 远端部署目录 |
| `-IdentityFile` | `~/.ssh/id_rsa` | 私钥 |
| `-Build` | 关闭 | 是否远端构建镜像 |
| `-Demo` | 开启 | 是否叠加 demo compose |
| `-HealthUrl` | `http://127.0.0.1/health` | 发布后健康检查地址 |
| `-NoDeploy` | 关闭 | 只校验不部署 |

### 4.3 生产建议

- 代码合并到主分支后由 CI 构建并推送镜像；
- 服务器只执行不带 `--build` 的 `release.sh deploy`；
- 发布前确保 `.env.docker` 中 `APP_ENV=prod`、`DEFAULT_PROJECT_CODE` 为空、
  `MCP_ALLOW_DEV_BYPASS=false`、`INLINE_WORKER_ENABLED=false`；
- 发布后检查 `/health`、`/api/v1/ops/workers`、任务终态与 Trace 落盘告警。

---

## 5. 常见问题

| 现象 | 处理 |
| :--- | :--- |
| `Permission denied (publickey)` | 重新执行 4.1 安装公钥 |
| 发布脚本超过 25s | 多为 `--build` 镜像导出耗时；改用预构建镜像，不带 `--build` |
| 旧 Worker 未退出 | 查看 `docker logs bqb-worker-dev-<old>`，确认 `in_flight=0` 后自动退出 |
| 端口 8080 外部不可达 | 默认仅绑定 `127.0.0.1`，使用 SSH 隧道；如需公网访问，在 `.env.docker` 调整 `WEB_BIND_HOST` / `WEB_PORT` 并确认云安全组 |
| 演示数据需要重置 | `docker compose ... run --rm --entrypoint /opt/venv/bin/python db-init -m billing_qa.db.init_db --demo --reset` |
