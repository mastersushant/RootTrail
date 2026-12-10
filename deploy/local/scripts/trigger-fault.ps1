<#
.SYNOPSIS
  Inject a fault into the demo workload (podinfo) and wait until the alert fires.
.DESCRIPTION
  -Mode errors   : 4 workers hammer /status/500 for -Minutes      -> DemoHighErrorRate
  -Mode latency  : 4 workers call /delay/2 for -Minutes          -> DemoHighLatency
  -Mode down     : stop the podinfo container for -Minutes       -> DemoTargetDown
  The fault runs in the background (container "roottrail-fault" or a hidden restart timer).
  By default the script then polls Prometheus until the alert is FIRING and Alertmanager has it.
.PARAMETER Stop
  End any running fault now (removes roottrail-fault, starts podinfo).
.EXAMPLE
  pwsh deploy/local/scripts/trigger-fault.ps1 -Mode errors -Minutes 3
#>
param(
    [ValidateSet('errors', 'latency', 'down')] [string]$Mode = 'errors',
    [ValidateRange(1, 60)] [int]$Minutes = 3,
    [int]$Concurrency = 4,
    [switch]$NoWait,
    [int]$WaitSeconds = 240,
    [switch]$Stop
)
. (Join-Path $PSScriptRoot '_common.ps1')
Initialize-DockerPath
Initialize-EnvFile

if ($Stop) {
    docker rm -f roottrail-fault 2>$null | Out-Null
    Invoke-Compose start podinfo
    Write-Host 'Fault stopped; podinfo running. Alerts resolve after ~1-2 minutes.'
    return
}

$alertName = @{ errors = 'DemoHighErrorRate'; latency = 'DemoHighLatency'; down = 'DemoTargetDown' }[$Mode]

docker rm -f roottrail-fault 2>$null | Out-Null
if ($Mode -eq 'down') {
    Invoke-Compose stop podinfo
    $self = (Get-Process -Id $PID).Path
    $restart = "Start-Sleep -Seconds $($Minutes * 60); docker compose --project-directory '$script:LocalDir' -f '$script:ComposeFile' start podinfo"
    Start-Process -FilePath $self -ArgumentList '-NoProfile', '-Command', $restart -WindowStyle Hidden
    Write-Host "podinfo stopped; it is restarted automatically in $Minutes minute(s) (or run -Stop)."
} else {
    $env:FAULT_MODE = $Mode; $env:FAULT_MINUTES = "$Minutes"; $env:FAULT_CONCURRENCY = "$Concurrency"
    Invoke-Compose --profile fault run -d --rm --no-deps --name roottrail-fault faultgen | Out-Null
    Write-Host "Fault '$Mode' running for $Minutes minute(s) in container roottrail-fault."
}
Write-Host "Expected alert: $alertName  (Prometheus http://localhost:9090/alerts, Alertmanager http://localhost:9093)"
if ($NoWait) { return }

$deadline = (Get-Date).AddSeconds($WaitSeconds)
$start = Get-Date
$state = 'inactive'
while ((Get-Date) -lt $deadline) {
    Start-Sleep -Seconds 10
    try {
        $rules = Invoke-RestMethod -Uri 'http://127.0.0.1:9090/api/v1/alerts' -TimeoutSec 5
        $a = $rules.data.alerts | Where-Object { $_.labels.alertname -eq $alertName } | Select-Object -First 1
        $state = if ($a) { $a.state } else { 'inactive' }
        $am = @(Invoke-RestMethod -Uri "http://127.0.0.1:9093/api/v2/alerts?filter=alertname%3D%22$alertName%22" -TimeoutSec 5)
        $inAm = @($am | Where-Object { $_.status.state -eq 'active' }).Count
    } catch { $state = "error: $($_.Exception.Message)"; $inAm = 0 }
    $elapsed = [int]((Get-Date) - $start).TotalSeconds
    Write-Host ("[{0,3}s] Prometheus {1}: {2}; Alertmanager active: {3}" -f $elapsed, $alertName, $state, $inAm)
    if ($state -eq 'firing' -and $inAm -gt 0) {
        Write-Host "$alertName is FIRING and in Alertmanager after ${elapsed}s. Alertmanager now posts it to the RootTrail intake (fails until RootTrail runs on :8080)."
        return
    }
}
Write-Warning "$alertName did not reach FIRING within $WaitSeconds s (last state: $state)."
exit 1
