<#
.SYNOPSIS
  Runs RootTrail (roottrail-api on :8080 and roottrail-worker) on the host against the local stack.
  LOCAL ONLY.

.DESCRIPTION
  1. Generates the local key files under %LOCALAPPDATA%\RootTrail\secrets if missing (redaction and
     callback HMAC keys) and refreshes the Mattermost bot token and Alertmanager intake token files
     from deploy/local/.env. Secret values are never printed.
  2. Sets ROOTTRAIL_PROFILE=local and the ROOTTRAIL__* settings (Postgres, alert source, the four
     connections, the Ollama model with reasoning off, Mattermost) and runs one investigation at
     a time (ROOTTRAIL__INVESTIGATION__MAX_CONCURRENT=1: one local model serves every role).
  3. Applies the migrations (roottrail-worker job migrate, as roottrail_migrator).
  4. Starts the API and the worker as two background processes, logging to
     %LOCALAPPDATA%\RootTrail\logs\{api,worker}.log, and waits until both are ready.

  Prerequisites: deploy/local/scripts/up.ps1 (stack + Mattermost bootstrap), kind-demo.ps1
  (Kubernetes + Git sources), Ollama serving the model (`ollama pull qwen3:8b`, fits a 12 GB GPU; set ROOTTRAIL_OLLAMA_MODEL to use another), `uv sync` done.

.EXAMPLE
  pwsh deploy/local/scripts/run-roottrail.ps1           # start
  pwsh deploy/local/scripts/run-roottrail.ps1 -Stop     # stop both processes
#>
[CmdletBinding()]
param(
    [switch]$Stop,
    [switch]$SkipMigrate,
    [int]$ReadyTimeoutSeconds = 90
)
. (Join-Path $PSScriptRoot '_roottrail.ps1')

function Test-RootTrailProcess([int]$Id, [string]$Module) {
    # A pid can be reused after a reboot or crash: only a live process started by this script
    # (`uv run python -m <module>`) counts, never whatever now holds the pid.
    $process = Get-CimInstance Win32_Process -Filter "ProcessId = $Id" -ErrorAction SilentlyContinue
    return [bool]($process -and $process.CommandLine -and $process.CommandLine.Contains($Module))
}

function Stop-RootTrail {
    if (-not (Test-Path $script:PidFile)) { Write-Host 'RootTrail is not running (no pid file).'; return }
    $pids = Get-Content $script:PidFile -Raw | ConvertFrom-Json
    $modules = @{ api = 'roottrail_app.api_main'; worker = 'roottrail_app.worker_main' }
    foreach ($name in 'api', 'worker') {
        $id = $pids.$name
        if (-not $id) { continue }
        if (Test-RootTrailProcess $id $modules[$name]) {
            # uv starts python as a child process: end the whole tree.
            & taskkill /PID $id /T /F | Out-Null
            Write-Host "Stopped roottrail-$name (pid $id)."
        } else {
            Write-Host "roottrail-$name (pid $id) is not running or the pid now belongs to another process; not killed."
        }
    }
    Remove-Item $script:PidFile -Force
    Write-Host "Removed $script:PidFile."
}

function Wait-Ready([string]$Name, [string]$Url, [System.Diagnostics.Process]$Process, [string]$Log) {
    $deadline = (Get-Date).AddSeconds($ReadyTimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        if ($Process.HasExited) { throw "roottrail-$Name exited (code $($Process.ExitCode)); see $Log" }
        try {
            $response = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 3
            if ($response.StatusCode -eq 200) { Write-Host "roottrail-$Name ready: $Url"; return }
        } catch { Start-Sleep -Milliseconds 500 }
    }
    throw "roottrail-$Name not ready after $ReadyTimeoutSeconds s; see $Log"
}

if ($Stop) { Stop-RootTrail; return }
if (Test-Path $script:PidFile) { throw "RootTrail seems to be running ($script:PidFile). Run with -Stop first." }

New-Item -ItemType Directory -Force $script:LogDir, $script:RunDir | Out-Null
foreach ($required in $script:Kubeconfig, $script:DemoRepo) {
    if (-not (Test-Path $required)) { Write-Warning "$required not found: run deploy/local/scripts/kind-demo.ps1 first." }
}
[void](Set-RootTrailEnvironment)
Push-Location $script:RepoRoot
try {
    if (-not $SkipMigrate) {
        & uv run python -m roottrail_app.worker_main job migrate
        if ($LASTEXITCODE -ne 0) { throw "roottrail-worker job migrate failed (exit $LASTEXITCODE)" }
    }
    $started = @{}
    foreach ($name in 'api', 'worker') {
        $module = if ($name -eq 'api') { 'roottrail_app.api_main' } else { 'roottrail_app.worker_main' }
        $log = Join-Path $script:LogDir "$name.log"
        $process = Start-Process -FilePath 'uv' -ArgumentList 'run', 'python', '-m', $module `
            -WorkingDirectory $script:RepoRoot -WindowStyle Hidden -PassThru `
            -RedirectStandardOutput $log -RedirectStandardError (Join-Path $script:LogDir "$name.err.log")
        $started[$name] = $process
        Write-Host "Started roottrail-$name (pid $($process.Id)), log $log"
    }
    @{ api = $started.api.Id; worker = $started.worker.Id } | ConvertTo-Json | Set-Content $script:PidFile
    Wait-Ready 'api' 'http://127.0.0.1:8080/health/ready' $started.api (Join-Path $script:LogDir 'api.err.log')
    Wait-Ready 'worker' 'http://127.0.0.1:9464/health/ready' $started.worker (Join-Path $script:LogDir 'worker.err.log')
} finally {
    Pop-Location
}
Write-Host ''
Write-Host 'RootTrail is running. Next: pwsh deploy/local/scripts/onboard-demo.ps1 (once), then'
Write-Host '  pwsh deploy/local/scripts/trigger-fault.ps1 -Mode errors -Minutes 3'
Write-Host 'and watch the rt-shadow channel in Mattermost (http://127.0.0.1:8065).'
Write-Host "Stop with: pwsh deploy/local/scripts/run-roottrail.ps1 -Stop"
