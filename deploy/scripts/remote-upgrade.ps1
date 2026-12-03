# ==============================================================================
# 一键构建、上传并升级远程 billing-qa-bench
#
# 前置（一次性）：
#   ssh-copy-id -p 443 root@<REMOTE_HOST>
# 或在 Windows 上把 id_rsa.pub 追加到远端 /root/.ssh/authorized_keys。
#
# 用法：
#   .\deploy\scripts\remote-upgrade.ps1 -Version v2.0.0-rc5 -Build -Demo
#   .\deploy\scripts\remote-upgrade.ps1 -Version v2.0.0-rc5 -Demo       # 使用预构建镜像
#   .\deploy\scripts\remote-upgrade.ps1 -NoDeploy                     # 仅校验上传/解包/脚本语法
#
# 说明：
#   - 仅打包当前 Git HEAD 的已跟踪文件，不会上传 .env.docker。
#   - 远端 .env.docker 在解包前备份、解包后恢复。
#   - 生产建议 CI 预构建镜像后使用不带 -Build 的方式，部署临界路径约 16.6s。
# ==============================================================================
[CmdletBinding()]
param(
    [string]$Version = ("demo-" + (Get-Date -Format "yyyyMMddHHmm")),
    [string]$RemoteHost = "42.192.113.96",
    [int]$Port = 443,
    [string]$User = "root",
    [string]$RemoteDir = "/opt/billing-qa-e2e",
    [string]$IdentityFile = (Join-Path $HOME ".ssh\id_rsa"),
    [switch]$Build,
    [bool]$Demo = $true,
    [string]$HealthUrl = "http://127.0.0.1/health",
    [switch]$NoDeploy
)

$ErrorActionPreference = "Stop"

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
cd "$RemoteDir"
cp .env.docker /tmp/bqb-env.backup
cp deploy/nginx/upstream_api.inc /tmp/bqb-upstream.backup
tar xzf src.tar.gz --warning=no-timestamp
rm -f src.tar.gz
cp /tmp/bqb-env.backup .env.docker
cp /tmp/bqb-upstream.backup deploy/nginx/upstream_api.inc
chmod 600 .env.docker
bash -n deploy/scripts/release.sh
$deployLine
curl -fsS "$HealthUrl"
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
