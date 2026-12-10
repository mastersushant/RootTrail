<#
.SYNOPSIS
  Start the RootTrail local dev stack and wait until every container is healthy.
.PARAMETER SkipBootstrap
  Do not run mattermost-bootstrap.ps1 (admin, team, channels, bot token).
.EXAMPLE
  pwsh deploy/local/scripts/up.ps1
#>
param([switch]$SkipBootstrap, [int]$TimeoutSeconds = 420)
. (Join-Path $PSScriptRoot '_common.ps1')

Initialize-DockerPath
Initialize-EnvFile

Write-Host 'Starting the stack (first run pulls ~4 GB of images)...'
Invoke-Compose up -d --wait --wait-timeout $TimeoutSeconds
Invoke-Compose ps -a --format 'table {{.Service}}\t{{.Status}}'

if (-not $SkipBootstrap) {
    & (Join-Path $PSScriptRoot 'mattermost-bootstrap.ps1')
}
Show-Urls
Write-Host 'Trigger a fault:  pwsh deploy/local/scripts/trigger-fault.ps1 -Mode errors -Minutes 3'
