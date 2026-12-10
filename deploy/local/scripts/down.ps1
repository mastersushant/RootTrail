<#
.SYNOPSIS
  Stop the RootTrail local dev stack.
.PARAMETER Volumes
  Also delete all data volumes (Postgres, Elasticsearch, Prometheus, Grafana, Mattermost).
  The next up.ps1 starts from scratch; mattermost-bootstrap.ps1 then issues a new bot token.
#>
param([switch]$Volumes)
. (Join-Path $PSScriptRoot '_common.ps1')

Initialize-DockerPath
Initialize-EnvFile
docker rm -f roottrail-fault 2>$null | Out-Null
if ($Volumes) {
    Invoke-Compose --profile fault down --volumes --remove-orphans
    Set-EnvValue 'MATTERMOST_BOT_TOKEN' ''
    Write-Host 'Stack stopped and volumes removed.'
} else {
    Invoke-Compose --profile fault down --remove-orphans
    Write-Host 'Stack stopped (data volumes kept; use -Volumes to wipe).'
}
