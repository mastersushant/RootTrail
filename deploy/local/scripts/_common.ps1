# Shared helpers for the RootTrail local stack scripts (dot-sourced). LOCAL ONLY.
$ErrorActionPreference = 'Stop'

$script:LocalDir    = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$script:ComposeFile = Join-Path $script:LocalDir 'compose.yaml'
$script:EnvFile     = Join-Path $script:LocalDir '.env'
$script:EnvExample  = Join-Path $script:LocalDir '.env.example'

function Initialize-DockerPath {
    if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
        $env:Path = [Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' +
                    [Environment]::GetEnvironmentVariable('Path', 'User')
    }
    if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
        throw 'docker not found on PATH. Install/start Docker Desktop.'
    }
}

function Initialize-EnvFile {
    if (-not (Test-Path $script:EnvFile)) {
        Copy-Item $script:EnvExample $script:EnvFile
        Write-Host "Created $script:EnvFile from .env.example (local-only credentials)."
    }
}

function Invoke-Compose {
    # Usage: Invoke-Compose up -d  (args passed straight to docker compose)
    & docker compose --project-directory $script:LocalDir -f $script:ComposeFile @args
    if ($LASTEXITCODE -ne 0) { throw "docker compose $($args -join ' ') failed (exit $LASTEXITCODE)" }
}

function Read-EnvFile {
    $map = [ordered]@{}
    if (Test-Path $script:EnvFile) {
        foreach ($line in Get-Content $script:EnvFile) {
            if ($line -match '^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$') { $map[$Matches[1]] = $Matches[2].Trim() }
        }
    }
    return $map
}

function Set-EnvValue([string]$Name, [string]$Value) {
    $lines = @()
    if (Test-Path $script:EnvFile) { $lines = @(Get-Content $script:EnvFile) }
    $found = $false
    $lines = foreach ($l in $lines) {
        if ($l -match "^\s*$([regex]::Escape($Name))\s*=") { $found = $true; "$Name=$Value" } else { $l }
    }
    if (-not $found) { $lines = @($lines) + "$Name=$Value" }
    # LF endings + no BOM so docker compose parses it cleanly
    [IO.File]::WriteAllText($script:EnvFile, (($lines -join "`n") + "`n"), (New-Object Text.UTF8Encoding $false))
}

function Show-Urls {
    $e = Read-EnvFile
    Write-Host ''
    Write-Host 'RootTrail local stack (127.0.0.1 only, LOCAL-ONLY credentials from deploy/local/.env):'
    @(
        [pscustomobject]@{ Service = 'Grafana';       Url = 'http://localhost:3000';  Credentials = "$($e.GRAFANA_ADMIN_USER) / $($e.GRAFANA_ADMIN_PASSWORD) (anonymous = Viewer)" }
        [pscustomobject]@{ Service = 'Prometheus';    Url = 'http://localhost:9090';  Credentials = 'none' }
        [pscustomobject]@{ Service = 'Alertmanager';  Url = 'http://localhost:9093';  Credentials = 'none' }
        [pscustomobject]@{ Service = 'Elasticsearch'; Url = 'http://localhost:9200';  Credentials = 'none (security disabled)' }
        [pscustomobject]@{ Service = 'Mattermost';    Url = 'http://localhost:8065';  Credentials = "$($e.MATTERMOST_ADMIN_USER) / $($e.MATTERMOST_ADMIN_PASSWORD)" }
        [pscustomobject]@{ Service = 'podinfo (demo)';Url = 'http://localhost:9898';  Credentials = 'none' }
        [pscustomobject]@{ Service = 'PostgreSQL';    Url = 'localhost:5432/roottrail'; Credentials = "postgres / roottrail_migrator / roottrail_app (passwords in .env)" }
    ) | Format-Table -AutoSize | Out-Host
}
