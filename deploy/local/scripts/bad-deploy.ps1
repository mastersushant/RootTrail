<#
.SYNOPSIS
  Record a "bad deploy" of the demo service and roll it out (validation V1, V4). LOCAL ONLY.
.DESCRIPTION
  1. Commits a deploy change to the local demo Git repo (created with an initial deploy history if it
     does not exist yet; kind-demo.ps1, T097b, extends the same repo), so the change connector has a
     change to cite.
  2. Recreates the podinfo container with the change applied: --random-delay (1-3 s per request)
     and --random-error (some requests fail), plus a UI message naming the commit, via a temporary
     compose override.
  3. By default waits until DemoHighLatency or DemoHighErrorRate is FIRING in Prometheus and
     Alertmanager (the delay fires DemoHighLatency reliably within ~2 minutes).
  -Revert commits a rollback and recreates podinfo from compose.yaml as it is.
  Idempotent: a second run while the bad deploy is live changes nothing; -Revert without a live bad
  deploy only makes sure podinfo runs the compose.yaml configuration.
.PARAMETER RepoPath
  The demo Git repo (default: $env:ROOTTRAIL_DEMO_REPO, else %LOCALAPPDATA%\RootTrail\demo-repo; kept
  outside the RootTrail working tree).
.EXAMPLE
  pwsh deploy/local/scripts/bad-deploy.ps1
  pwsh deploy/local/scripts/bad-deploy.ps1 -Revert
#>
param(
    [string]$RepoPath = $(if ($env:ROOTTRAIL_DEMO_REPO) { $env:ROOTTRAIL_DEMO_REPO } else { Join-Path $env:LOCALAPPDATA 'RootTrail\demo-repo' }),
    [switch]$Revert,
    [switch]$NoWait,
    [int]$WaitSeconds = 300
)
. (Join-Path $PSScriptRoot '_common.ps1')
Initialize-DockerPath
Initialize-EnvFile
if (-not (Get-Command git -ErrorAction SilentlyContinue)) { throw 'git not found on PATH.' }

$alertNames   = @('DemoHighLatency', 'DemoHighErrorRate')
$manifestRel  = 'deploy/podinfo.yaml'
$manifestPath = Join-Path $RepoPath $manifestRel

function Invoke-Git {
    $out = & git -C $RepoPath @args 2>&1
    if ($LASTEXITCODE -ne 0) { throw "git $($args -join ' ') failed: $out" }
    return $out
}

function Write-Manifest([bool]$RandomError, [string]$Note) {
    $content = @(
        '# Demo deployment of podinfo (RootTrail local validation repo). LOCAL ONLY.'
        'service: podinfo'
        'namespace: demo'
        'image: ghcr.io/stefanprodan/podinfo:6.7.1'
        'replicas: 1'
        "randomError: $($RandomError.ToString().ToLowerInvariant())"
        "note: $Note"
    ) -join "`n"
    [IO.File]::WriteAllText($manifestPath, $content + "`n", (New-Object Text.UTF8Encoding $false))
}

function Initialize-DemoRepo {
    if (Test-Path (Join-Path $RepoPath '.git')) { return }
    Write-Host "Creating the demo Git repo at $RepoPath ..."
    New-Item -ItemType Directory -Force (Join-Path $RepoPath 'deploy') | Out-Null
    Invoke-Git init -q -b main | Out-Null
    Invoke-Git config user.name 'RootTrail Demo' | Out-Null
    Invoke-Git config user.email 'demo@roottrail.local' | Out-Null
    Write-Manifest $false 'initial deployment'
    Invoke-Git add $manifestRel | Out-Null
    Invoke-Git commit -q -m 'deploy(podinfo): initial deployment 6.7.1' | Out-Null
}

function Test-BadDeployLive {
    $text = if (Test-Path $manifestPath) { Get-Content -Raw $manifestPath } else { '' }
    return $text -match '(?m)^randomError: true$'
}

function Test-PodinfoFaulty {
    $id = (& docker compose --project-directory $script:LocalDir -f $script:ComposeFile ps -q podinfo 2>$null | Select-Object -First 1)
    if (-not $id) { return $false }
    $cmd = (& docker inspect --format '{{json .Config.Cmd}}' $id 2>$null) -join ''
    return $cmd -match 'random-error'
}

function Start-FaultyPodinfo([string]$Sha) {
    $override = Join-Path ([IO.Path]::GetTempPath()) 'roottrail-bad-deploy.override.yaml'
    $yaml = @(
        'services:'
        '  podinfo:'
        "    command: [""./podinfo"", ""--port=9898"", ""--level=debug"", ""--random-delay"", ""--random-delay-min=1"", ""--random-delay-max=3"", ""--random-error"", ""--ui-message=deploy $Sha""]"
    ) -join "`n"
    [IO.File]::WriteAllText($override, $yaml + "`n", (New-Object Text.UTF8Encoding $false))
    & docker compose --project-directory $script:LocalDir -f $script:ComposeFile -f $override up -d --no-deps --force-recreate podinfo
    if ($LASTEXITCODE -ne 0) { throw 'recreating podinfo with the bad deploy failed' }
}

Initialize-DemoRepo

if ($Revert) {
    if (Test-BadDeployLive) {
        Write-Manifest $false 'rollback of the bad deploy'
        Invoke-Git add $manifestRel | Out-Null
        Invoke-Git commit -q -m 'revert(podinfo): roll back the error-handling change' | Out-Null
        Write-Host "Rollback committed: $((Invoke-Git rev-parse --short HEAD) -join '')"
    } else { Write-Host 'No bad deploy recorded in the demo repo.' }
    Invoke-Compose up -d --no-deps --force-recreate podinfo
    Write-Host 'podinfo runs the compose.yaml configuration again; the alert resolves after ~1-2 minutes.'
    return
}

if ((Test-BadDeployLive) -and (Test-PodinfoFaulty)) {
    Write-Host "Bad deploy already live: $((Invoke-Git log -1 --format='%h %s') -join '')"
} else {
    if (-not (Test-BadDeployLive)) {
        Write-Manifest $true 'new error-handling path in the info handler'
        Invoke-Git add $manifestRel | Out-Null
        Invoke-Git commit -q -m 'deploy(podinfo): enable the new error-handling path' | Out-Null
    }
    $sha = (Invoke-Git rev-parse --short HEAD) -join ''
    Start-FaultyPodinfo $sha
    Write-Host "Bad deploy $sha committed in $RepoPath and rolled out to podinfo (random errors)."
}
Write-Host "Expected alert: $($alertNames -join ' or '). Roll back with: pwsh deploy/local/scripts/bad-deploy.ps1 -Revert"
if ($NoWait) { return }

$deadline = (Get-Date).AddSeconds($WaitSeconds)
$start = Get-Date
$state = 'inactive'
while ((Get-Date) -lt $deadline) {
    Start-Sleep -Seconds 10
    $elapsed = [int]((Get-Date) - $start).TotalSeconds
    try {
        $rules = Invoke-RestMethod -Uri 'http://127.0.0.1:9090/api/v1/alerts' -TimeoutSec 5
        $states = foreach ($name in $alertNames) {
            $a = $rules.data.alerts | Where-Object { $_.labels.alertname -eq $name } | Select-Object -First 1
            $s = if ($a) { $a.state } else { 'inactive' }
            $inAm = 0
            if ($s -eq 'firing') {
                $am = @(Invoke-RestMethod -Uri "http://127.0.0.1:9093/api/v2/alerts?filter=alertname%3D%22$name%22" -TimeoutSec 5)
                $inAm = @($am | Where-Object { $_.status.state -eq 'active' }).Count
            }
            [pscustomobject]@{ Name = $name; State = $s; InAm = $inAm }
        }
    } catch { $states = @(); $state = "error: $($_.Exception.Message)" }
    if ($states) { $state = ($states | ForEach-Object { "$($_.Name)=$($_.State)" }) -join ', ' }
    Write-Host ("[{0,3}s] {1}" -f $elapsed, $state)
    $fired = $states | Where-Object { $_.State -eq 'firing' -and $_.InAm -gt 0 } | Select-Object -First 1
    if ($fired) {
        Write-Host "$($fired.Name) is FIRING and in Alertmanager after ${elapsed}s."
        return
    }
}
Write-Warning "No bad-deploy alert reached FIRING within $WaitSeconds s (last: $state)."
exit 1
