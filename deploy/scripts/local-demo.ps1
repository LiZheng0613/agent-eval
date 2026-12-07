<#
.SYNOPSIS
  本地 Windows 演示栈启停脚本（API / Mock / Worker / Cron / 前端预览）。

.DESCRIPTION
  本机未安装 Docker 时，用当前仓库的 venv 原生启动完整演示栈：
  - API       :8000
  - Mock LLM  :8001
  - Mock 被测  :8002
  - Mock 取数  :8003
  - 前端预览  :8080（vite preview，/api 代理到 8000）
  Worker QA/DEV 与 Cron 以独立隐藏进程运行。

.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File deploy/scripts/local-demo.ps1 start
  powershell -NoProfile -ExecutionPolicy Bypass -File deploy/scripts/local-demo.ps1 status
  powershell -NoProfile -ExecutionPolicy Bypass -File deploy/scripts/local-demo.ps1 stop
#>
[CmdletBinding()]
param(
    [ValidateSet("start", "stop", "status")]
    [string]$Action = "start"
)

$ErrorActionPreference = "Stop"

$Root = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$Backend = Join-Path $Root "backend"
$Frontend = Join-Path $Root "frontend"
$Python = Join-Path $Backend ".venv\Scripts\python.exe"
$LogDir = Join-Path $Root "logs\local"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

$AppEnv = @{
    PYTHONIOENCODING       = "utf-8"
    APP_ENV                = "dev"
    DEBUG                  = "false"
    LOG_LEVEL              = "INFO"
    LOG_DIR                = ""
    SSRF_ALLOWLIST_CIDRS   = "127.0.0.0/8,::1/128"
    SSRF_ALLOWLIST_HOSTS   = "localhost"
    DATABASE_URL           = "postgresql+asyncpg://agenteval_app:agenteval_app_local@127.0.0.1:5432/batch_test"
    REDIS_URL              = "redis://127.0.0.1:6379/1"
    DEFAULT_PROJECT_CODE   = "ask-bill-dev"
    MCP_ALLOW_DEV_BYPASS   = "true"
    TRACE_STORAGE_DIR      = "D:\data\traces"
}

function Test-Port([int]$Port) {
    return [bool](Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
}

function Start-Hidden([string]$Name, [string]$File, [string[]]$Arguments, [hashtable]$ExtraEnv = @{}) {
    $envMap = @{}
    foreach ($key in $AppEnv.Keys) { $envMap[$key] = $AppEnv[$key] }
    foreach ($key in $ExtraEnv.Keys) { $envMap[$key] = $ExtraEnv[$key] }
    $out = Join-Path $LogDir "$Name.out.log"
    $err = Join-Path $LogDir "$Name.err.log"
    $proc = Start-Process -FilePath $File -ArgumentList $Arguments `
        -WorkingDirectory $Backend -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput $out -RedirectStandardError $err `
        -Environment $envMap
    Write-Host ("[start] {0,-14} pid={1} log={2}" -f $Name, $proc.Id, $out)
}

function Start-Frontend {
    if (Test-Port 8080) {
        Write-Host "[skip ] frontend       :8080 already listening"
        return
    }
    $dist = Join-Path $Frontend "dist\index.html"
    if (-not (Test-Path $dist)) {
        Write-Host "[build] frontend dist missing, running npm run build ..."
        Push-Location $Frontend
        try {
            & npm.cmd run build
            if ($LASTEXITCODE -ne 0) { throw "frontend build failed: $LASTEXITCODE" }
        } finally {
            Pop-Location
        }
    }
    $out = Join-Path $LogDir "frontend.out.log"
    $err = Join-Path $LogDir "frontend.err.log"
    $proc = Start-Process -FilePath "npm.cmd" `
        -ArgumentList @("run", "preview", "--", "--host", "0.0.0.0", "--port", "8080") `
        -WorkingDirectory $Frontend -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput $out -RedirectStandardError $err
    Write-Host ("[start] {0,-14} pid={1} log={2}" -f "frontend", $proc.Id, $out)
}

function Start-Stack {
    if (-not (Test-Path $Python)) { throw "venv python missing: $Python" }

    if (-not (Test-Port 8001)) {
        Start-Hidden "mock-llm" $Python @("-m", "uvicorn", "mock_servers.llm_api:app", "--host", "127.0.0.1", "--port", "8001", "--log-level", "warning")
    } else { Write-Host "[skip ] mock-llm       :8001 already listening" }

    if (-not (Test-Port 8002)) {
        Start-Hidden "mock-target" $Python @("-m", "uvicorn", "mock_servers.target_api:app", "--host", "127.0.0.1", "--port", "8002", "--log-level", "warning")
    } else { Write-Host "[skip ] mock-target    :8002 already listening" }

    if (-not (Test-Port 8003)) {
        Start-Hidden "mock-capability" $Python @("-m", "uvicorn", "mock_servers.capability_api:app", "--host", "127.0.0.1", "--port", "8003", "--log-level", "warning")
    } else { Write-Host "[skip ] mock-capability:8003 already listening" }

    if (-not (Test-Port 8000)) {
        Start-Hidden "api" $Python @("-m", "uvicorn", "agent_eval.main:app", "--host", "0.0.0.0", "--port", "8000", "--log-level", "info")
    } else { Write-Host "[skip ] api            :8000 already listening" }

    $workerRunning = Get-CimInstance Win32_Process |
        Where-Object { $_.CommandLine -match "agent_eval\.worker_main" }
    if (-not $workerRunning) {
        Start-Hidden "worker-qa" $Python @("-m", "agent_eval.worker_main") @{ WORKER_STAGE_FILTER = "QA" }
        Start-Hidden "worker-dev" $Python @("-m", "agent_eval.worker_main") @{ WORKER_STAGE_FILTER = "DEV" }
    } else {
        Write-Host "[skip ] workers        already running"
    }

    $cronRunning = Get-CimInstance Win32_Process |
        Where-Object { $_.CommandLine -match "agent_eval\.cron_main" }
    if (-not $cronRunning) {
        Start-Hidden "cron" $Python @("-m", "agent_eval.cron_main")
    } else {
        Write-Host "[skip ] cron           already running"
    }

    Start-Frontend
}

function Stop-Stack {
    $ports = @(8000, 8001, 8002, 8003, 8080)
    foreach ($port in $ports) {
        $conns = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
        foreach ($conn in $conns) {
            try {
                Stop-Process -Id $conn.OwningProcess -Force
                Write-Host "[stop ] port $port pid=$($conn.OwningProcess)"
            } catch {
                Write-Warning "port $port stop failed: $($_.Exception.Message)"
            }
        }
    }
    Get-CimInstance Win32_Process |
        Where-Object { $_.CommandLine -match "agent_eval\.(worker_main|cron_main)" } |
        ForEach-Object {
            try {
                Stop-Process -Id $_.ProcessId -Force
                Write-Host "[stop ] $($_.Name) pid=$($_.ProcessId)"
            } catch {
                Write-Warning "stop pid $($_.ProcessId) failed: $($_.Exception.Message)"
            }
        }
}

function Get-Status {
    foreach ($port in @(8000, 8001, 8002, 8003, 8080)) {
        $conn = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($conn) {
            $proc = Get-Process -Id $conn.OwningProcess -ErrorAction SilentlyContinue
            Write-Host ("[up  ] {0,-5} pid={1,-8} {2}" -f $port, $conn.OwningProcess, $proc.ProcessName)
        } else {
            Write-Host ("[down] {0}" -f $port)
        }
    }
    $workers = Get-CimInstance Win32_Process |
        Where-Object { $_.CommandLine -match "agent_eval\.(worker_main|cron_main)" }
    Write-Host ("[proc] worker/cron count={0}" -f @($workers).Count)
    foreach ($worker in $workers) {
        $stage = if ($worker.CommandLine -match "cron_main") { "cron" } else { "worker" }
        Write-Host ("       {0} pid={1}" -f $stage, $worker.ProcessId)
    }
}

switch ($Action) {
    "start"  { Start-Stack; Start-Sleep -Seconds 3; Get-Status }
    "stop"   { Stop-Stack; Get-Status }
    "status" { Get-Status }
}
