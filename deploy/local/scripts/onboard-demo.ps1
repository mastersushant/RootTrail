<#
.SYNOPSIS
  Onboards (or updates) the demo service "podinfo" in the local RootTrail. LOCAL ONLY.

.DESCRIPTION
  Renders deploy/local/roottrail/demo-service.template.yaml with the rt-shadow channel id from
  deploy/local/.env and the demo Git repo path, writes it to %LOCALAPPDATA%\RootTrail\demo-service.yaml
  and applies it with `roottrail-worker job onboard --file ...`.

  The local stack has no SSO, so the API's OPERATOR-only POST /api/v1/services cannot be called.
  The onboard job applies the same ServiceWrite document through the same catalog service and
  onboarding rules, audited as the system actor; it refuses to run unless ROOTTRAIL_PROFILE is
  local or test. The service: Prometheus, Elasticsearch, Kubernetes (kind) and Git sources, a
  routing rule for the Demo* alerts of service=podinfo, SHADOW mode posting to rt-shadow.

.EXAMPLE
  pwsh deploy/local/scripts/onboard-demo.ps1
#>
[CmdletBinding()]
param()
. (Join-Path $PSScriptRoot '_roottrail.ps1')

$envMap = Set-RootTrailEnvironment
$template = Join-Path $script:LocalDir 'roottrail\demo-service.template.yaml'
$rendered = Join-Path $script:RtHome 'demo-service.yaml'
$content = Get-Content $template -Raw
$content = $content.Replace('${SHADOW_CHANNEL_ID}', (Require-EnvValue $envMap 'MATTERMOST_SHADOW_CHANNEL_ID'))
$content = $content.Replace('${GIT_REMOTE}', $script:GitRemote)
New-Item -ItemType Directory -Force $script:RtHome | Out-Null
[IO.File]::WriteAllText($rendered, $content)  # UTF-8 without BOM on PowerShell 5.1 and 7

Push-Location $script:RepoRoot
try {
    & uv run python -m roottrail_app.worker_main job onboard --file $rendered
    if ($LASTEXITCODE -ne 0) { throw "roottrail-worker job onboard failed (exit $LASTEXITCODE)" }
} finally {
    Pop-Location
}
