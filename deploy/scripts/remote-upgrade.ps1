# ==============================================================================
# 一键构建、上传并升级远程 billing-qa-bench
#
# 前置（一次性）：
#   ssh-copy-id -p 443 <USER>@<REMOTE_HOST>
# 或在 Windows 上把 id_rsa.pub 追加到远端 ~/.ssh/authorized_keys。
#
# 用法（R2 FINAL-07：RemoteHost / User 为必填，不再内置任何公网地址；Demo 默认关闭）：
#   .\deploy\scripts\remote-upgrade.ps1 -RemoteHost 10.0.0.8 -User deploy -Version v2.0.0-rc5 -Build
#   .\deploy\scripts\remote-upgrade.ps1 -RemoteHost 10.0.0.8 -User deploy -Version v2.0.0-rc5 -Demo   # 演示模式（严禁公网暴露）
#   .\deploy\scripts\remote-upgrade.ps1 -RemoteHost 10.0.0.8 -User deploy -NoDeploy                   # 仅校验上传/解包/脚本语法
#
# 说明：
#   - 仅打包当前 Git HEAD 的已跟踪文件，不会上传 .env.docker。
#   - 远端 .env.docker 与 nginx upstream 在解包前备份到私有目录（umask 077 / 0700），
#     源码包先解压到临时目录并校验关键文件后再切换，升级成功后清理备份；失败时保留供恢复。
#   - 建议使用非 root 的部署账号（需在 docker 组），避免以 root 运行容器与脚本。
#   - 生产建议 CI 预构建镜像后使用不带 -Build 的方式。
# ==============================================================================
[CmdletBinding()]
param(
    [string]$Version = ("demo-" + (Get-Date -Format "yyyyMMddHHmm")),
    [Parameter(Mandatory = $true)]
    [string]$RemoteHost,
    [int]$Port = 443,
    [Parameter(Mandatory = $true)]
    [string]$User,
    [string]$RemoteDir = "/opt/billing-qa-e2e",
    [string]$IdentityFile = (Join-Path $HOME ".ssh\id_rsa"),
    [switch]$Build,
    [bool]$Demo = $false,
    [string]$HealthUrl = "http://127.0.0.1/health",
    [switch]$NoDeploy
)

$ErrorActionPreference = "Stop"

if ($Demo) {
    Write-Warning "[SECURITY] -Demo 会创建固定口令演示账号并无鉴权 Mock 服务，严禁将该部署直接暴露到公网。"
}
if ($User -eq "root") {
    Write-Warning "[SECURITY] 正在以 root 执行远端升级，建议改用加入 docker 组的非特权部署账号。"
}

foreach ($cmd in @("git", "ssh", "scp")) {
    if (-not (Get-Command $cmd -ErrorAction SilentlyContinue)) {
        throw "缺少命令: $cmd"
    }
}
if (-not (Test-Path $IdentityFile)) {
    throw "SSH 私钥不存在: $IdentityFile。请先配置免密登录。"
}

$root = (& git rev-parse --show-toplevel 2>$null)
if ($LASTEXITCODE -ne 0 -or -not $root) {
    throw "当前目录不在 Git 仓库内。"
}
$dirty = & git status --porcelain
if ($dirty) {
    throw "工作区不干净，请先提交或暂存后再执行一键升级：`n$dirty"
}
$commit = (& git rev-parse --short HEAD).Trim()
Write-Host "[INFO] 仓库: $root"
Write-Host "[INFO] 版本: $Version (HEAD $commit)"

$archive = Join-Path $env:TEMP ("bqb-" + $Version + ".tar.gz")
if (Test-Path $archive) {
    Remove-Item $archive -Force
}
& git -c core.autocrlf=false archive --format=tar.gz -o $archive HEAD
if ($LASTEXITCODE -ne 0) {
    throw "git archive 失败"
}
Write-Host "[INFO] 源码包: $archive ($((Get-Item $archive).Length) bytes)"

$remoteArchive = "${RemoteDir}/src.tar.gz"
& scp -P $Port -i $IdentityFile -o StrictHostKeyChecking=accept-new `
    -o ConnectTimeout=20 $archive "${User}@${RemoteHost}:${remoteArchive}"
if ($LASTEXITCODE -ne 0) {
    throw "scp 上传失败"
}

$buildArg = if ($Build) { "--build" } else { "" }
$demoArg = if ($Demo) { "--demo" } else { "" }
$deployLine = if ($NoDeploy) {
    "echo VALIDATED_ONLY"
} else {
    "./deploy/scripts/release.sh deploy --version `"$Version`" $buildArg $demoArg"
}

$remoteScript = @"
set -euo pipefail
umask 077
cd "$RemoteDir"
# R2 FINAL-33：备份放入 0700 私有目录、文件 0600，不再落到公共 /tmp
mkdir -p .upgrade_backup && chmod 700 .upgrade_backup
if [ -f .env.docker ]; then cp .env.docker .upgrade_backup/env.docker; chmod 600 .upgrade_backup/env.docker; fi
if [ -f deploy/nginx/upstream_api.inc ]; then cp deploy/nginx/upstream_api.inc .upgrade_backup/upstream_api.inc; fi
# deploy/ 下的运行期产物（数据库备份、发布历史）不在 git 跟踪内，切换前先挪出
if [ -d deploy/backups ]; then mv deploy/backups .upgrade_backup/backups; fi
if [ -f deploy/.release-history ]; then mv deploy/.release-history .upgrade_backup/.release-history; fi
# 先校验源码包完整性，再解压到临时目录并检查关键文件，避免中途失败留下半残源码树
gzip -t src.tar.gz
rm -rf .upgrade_tmp && mkdir .upgrade_tmp && chmod 700 .upgrade_tmp
tar xzf src.tar.gz -C .upgrade_tmp --warning=no-timestamp
test -f .upgrade_tmp/docker-compose.yml
test -f .upgrade_tmp/deploy/scripts/release.sh
test -d .upgrade_tmp/backend
bash -n .upgrade_tmp/deploy/scripts/release.sh
# 校验通过后按顶层条目逐个两阶段切换：旧树先移入 .upgrade_backup/old，
# 新树再 mv 到位；任一步失败由 EXIT trap 反向回滚，避免留下半新半旧源码树。
SWITCH_OK=0
rollback_switch() {
    local rc=`$?
    if [ "`${SWITCH_OK}" = "1" ]; then
        return 0
    fi
    echo "[ERROR] 源码切换失败（exit=`${rc}），开始回滚已切换条目..." >&2
    if [ -d .upgrade_backup/old ]; then
        for old in .upgrade_backup/old/* .upgrade_backup/old/.[!.]*; do
            [ -e "`${old}" ] || continue
            entry=`$(basename "`${old}")
            rm -rf "./`${entry}"
            mv "`${old}" "./`${entry}" || echo "[ERROR] 回滚 `${entry} 失败，请手工从 .upgrade_backup/old 恢复" >&2
        done
    fi
    return 0
}
trap 'rollback_switch' EXIT
mkdir -p .upgrade_backup/old
( cd .upgrade_tmp && find . -mindepth 1 -maxdepth 1 -printf '%f\n' ) | while read -r entry; do
    case "`$entry" in
        .env.docker|src.tar.gz|remote-upgrade.sh|.upgrade_backup|.upgrade_tmp) continue ;;
    esac
    if [ -e "./`$entry" ]; then
        mv "./`$entry" ".upgrade_backup/old/`$entry"
    fi
    mv ".upgrade_tmp/`$entry" "./`$entry"
done
SWITCH_OK=1
trap - EXIT
rm -rf .upgrade_backup/old .upgrade_tmp
rm -f src.tar.gz
# 恢复运行期配置与产物（nginx upstream 若被源码包覆盖则还原，保持 bind mount 文件内容一致）
if [ -f .upgrade_backup/env.docker ]; then cp .upgrade_backup/env.docker .env.docker; chmod 600 .env.docker; fi
if [ -f .upgrade_backup/upstream_api.inc ]; then cp .upgrade_backup/upstream_api.inc deploy/nginx/upstream_api.inc; fi
if [ -d .upgrade_backup/backups ]; then mv .upgrade_backup/backups deploy/backups; fi
if [ -f .upgrade_backup/.release-history ]; then mv .upgrade_backup/.release-history deploy/.release-history; fi
chmod +x deploy/scripts/*.sh 2>/dev/null || true
$deployLine
curl -fsS "$HealthUrl"
# 升级与健康检查均成功后清理临时备份（失败时 set -e 直接退出，备份保留供恢复）
rm -rf .upgrade_backup
"@

# 通过 scp 上传脚本再执行，避免 PowerShell 管道编码/BOM 导致远端 bash 失败。
$remoteScriptFile = Join-Path $env:TEMP ("bqb-remote-" + $Version + ".sh")
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[System.IO.File]::WriteAllText($remoteScriptFile, ($remoteScript -replace "`r`n", "`n"), $utf8NoBom)
& scp -P $Port -i $IdentityFile -o StrictHostKeyChecking=accept-new `
    -o ConnectTimeout=20 $remoteScriptFile "${User}@${RemoteHost}:${RemoteDir}/remote-upgrade.sh"
if ($LASTEXITCODE -ne 0) {
    throw "scp 上传远端脚本失败"
}

Write-Host "[INFO] 远端解包并执行..."
$remoteOutput = & ssh -p $Port -i $IdentityFile -o StrictHostKeyChecking=accept-new `
    -o ConnectTimeout=20 "${User}@${RemoteHost}" "bash ${RemoteDir}/remote-upgrade.sh" 2>&1
$remoteCode = $LASTEXITCODE
$remoteOutput | ForEach-Object { Write-Host $_ }
if ($remoteCode -ne 0) {
    throw "远端执行失败（exit=$remoteCode），请查看上面的日志。"
}

Write-Host "[INFO] 完成：$Version"
