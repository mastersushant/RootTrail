<#
.SYNOPSIS
  Send a small alert storm to the local RootTrail intake (validation V8, T162). LOCAL ONLY.
.DESCRIPTION
  Posts Alertmanager webhooks straight to the RootTrail intake on the host, as the local
  Alertmanager would:
    - the same alert (DemoHighErrorRate, one fingerprint) -RepeatCount times (default 5), and
    - -RelatedCount related alerts of the same service (default 3: DemoHighLatency,
      DemoTargetDown, DemoHighSaturation), each with its own fingerprint,
  spread over -SpreadSeconds (default 60; at most 120, so everything arrives within 2 minutes).
  Each notification is its own webhook request (8 by default).

  Expected (quickstart V8): one investigation with 4 alert rows; the repeated alert is one row
  with notificationCount=5, the 3 related alerts have notificationCount=1. A related alert is a
  CORRELATED member while the investigation is queued or running, and a LATE member (one RCA
  version and one thread reply each) once it has completed; a fast local model can finish within
  the default spread, so use -SpreadSeconds 10 to keep all three CORRELATED.

  The intake bearer token is ALERTMANAGER_INTAKE_TOKEN from deploy/local/.env (the same value
  run-roottrail.ps1 writes to the local-alertmanager token file). It is sent only in the
  Authorization header and never printed. Run up.ps1, run-roottrail.ps1 and onboard-demo.ps1 first.
.PARAMETER DryRun
  Print the webhook bodies instead of sending them (no token needed).
.EXAMPLE
  pwsh deploy/local/scripts/alert-storm.ps1
  pwsh deploy/local/scripts/alert-storm.ps1 -SpreadSeconds 20
#>
param(
    [string]$IntakeUrl = 'http://127.0.0.1:8080',
    [string]$Source = 'local-alertmanager',
    [string]$Service = 'podinfo',
    [ValidateRange(1, 20)] [int]$RepeatCount = 5,
    [ValidateRange(0, 3)] [int]$RelatedCount = 3,
    [ValidateRange(0, 120)] [int]$SpreadSeconds = 60,
    [switch]$DryRun
)
. (Join-Path $PSScriptRoot '_common.ps1')

$uri = '{0}/api/v1/intake/alertmanager?source={1}' -f $IntakeUrl.TrimEnd('/'), [Uri]::EscapeDataString($Source)
$token = $null
if (-not $DryRun) {
    $token = (Read-EnvFile)['ALERTMANAGER_INTAKE_TOKEN']
    if (-not $token) {
        throw "ALERTMANAGER_INTAKE_TOKEN is not set in $script:EnvFile. Run deploy/local/scripts/up.ps1 first."
    }
}

function New-Fingerprint { return [Guid]::NewGuid().ToString('N').Substring(0, 16) }

# Labels as the local Prometheus rules produce them (prometheus/alerts.yml, prometheus.yml), so the
# demo service's routing rule (service=podinfo, alertname=~Demo.*) matches.
$baseLabels = [ordered]@{ job = 'podinfo'; service = $Service; namespace = 'demo'; cluster = 'kind-roottrail' }
$runId = 'storm-' + [Guid]::NewGuid().ToString('N').Substring(0, 8)
$startsAt = (Get-Date).ToUniversalTime().AddMinutes(-2)

$primary = [ordered]@{
    name = 'DemoHighErrorRate'; severity = 'critical'; fingerprint = (New-Fingerprint)
    summary = "High 5xx error rate on $Service"
}
$related = @(@(
    [ordered]@{ name = 'DemoHighLatency'; severity = 'warning'; summary = "High p95 latency on $Service" }
    [ordered]@{ name = 'DemoTargetDown'; severity = 'critical'; summary = "Scrape target of $Service is down" }
    [ordered]@{ name = 'DemoHighSaturation'; severity = 'warning'; summary = "CPU saturation on $Service" }
) | Select-Object -First $RelatedCount)
foreach ($alert in $related) { $alert.fingerprint = New-Fingerprint }

function New-Webhook($Alert, [int]$Offset) {
    $labels = [ordered]@{ alertname = $Alert.name }
    foreach ($k in $baseLabels.Keys) { $labels[$k] = $baseLabels[$k] }
    $labels.severity = $Alert.severity
    return [ordered]@{
        version           = '4'
        groupKey          = "{}:{alertname=`"$($Alert.name)`", service=`"$Service`"}"
        truncatedAlerts   = 0
        status            = 'firing'
        receiver          = 'roottrail-intake'
        groupLabels       = [ordered]@{ alertname = $Alert.name; service = $Service }
        commonLabels      = $labels
        commonAnnotations = [ordered]@{}
        externalURL       = 'http://alertmanager:9093'
        alerts            = @(
            [ordered]@{
                status       = 'firing'
                labels       = $labels
                annotations  = [ordered]@{ summary = $Alert.summary; description = "alert-storm.ps1 run $runId" }
                startsAt     = $startsAt.AddSeconds($Offset).ToString('o')
                endsAt       = '0001-01-01T00:00:00Z'
                generatorURL = 'http://prometheus:9090/graph'
                fingerprint  = $Alert.fingerprint
            }
        )
    }
}

# Schedule: the repeated alert first, then the related ones interleaved with the repeats.
$sends = [Collections.Generic.List[object]]::new()
$sends.Add($primary)
$r = 0
for ($i = 1; $i -lt $RepeatCount; $i++) {
    if ($r -lt $related.Count) { $sends.Add($related[$r]); $r++ }
    $sends.Add($primary)
}
while ($r -lt $related.Count) { $sends.Add($related[$r]); $r++ }
$gap = if ($sends.Count -gt 1) { $SpreadSeconds / ($sends.Count - 1) } else { 0 }

Write-Host ("Alert storm {0}: {1} notifications ({2}x {3} + {4} related) to {5} over {6}s." -f `
        $runId, $sends.Count, $RepeatCount, $primary.name, $related.Count, $uri, $SpreadSeconds)
$investigations = [ordered]@{}
for ($n = 0; $n -lt $sends.Count; $n++) {
    if ($n -gt 0 -and $gap -gt 0) { Start-Sleep -Milliseconds ([int]($gap * 1000)) }
    $alert = $sends[$n]
    $offset = if ($alert -eq $primary) { 0 } else { 10 * ([array]::IndexOf($related, $alert) + 1) }
    $body = New-Webhook $alert $offset | ConvertTo-Json -Depth 10 -Compress
    $label = '[{0}/{1}] {2} ({3})' -f ($n + 1), $sends.Count, $alert.name, $alert.fingerprint
    if ($DryRun) {
        Write-Host $label
        Write-Host $body
        continue
    }
    try {
        $reply = Invoke-RestMethod -Method Post -Uri $uri -ContentType 'application/json' -Body $body `
            -Headers @{ Authorization = "Bearer $token" } -TimeoutSec 15
    } catch {
        $status = if ($_.Exception.Response) { [int]$_.Exception.Response.StatusCode } else { 'no response' }
        throw "$label failed ($status). Is RootTrail running on $IntakeUrl (run-roottrail.ps1)?"
    }
    foreach ($result in @($reply.alerts)) {
        Write-Host ("{0} -> {1}{2}" -f $label, $result.disposition, $(if ($result.investigationId) { " investigation $($result.investigationId)" } else { '' }))
        if ($result.investigationId) { $investigations[[string]$result.investigationId] = $true }
    }
}
if ($DryRun) { return }

Write-Host ''
Write-Host ("Investigations touched: {0}" -f $(if ($investigations.Count) { $investigations.Keys -join ', ' } else { 'none' }))
Write-Host 'Check: the queue at /queue in the UI (GET /api/v1/queue), and each investigation''s alerts'
Write-Host "(GET /api/v1/investigations/<id>): $($primary.name) once with notificationCount=$RepeatCount, the related alerts CORRELATED (LATE if they arrived after it completed)."
