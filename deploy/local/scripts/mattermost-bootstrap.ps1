<#
.SYNOPSIS
  Idempotently bootstrap the local Mattermost for RootTrail (LOCAL ONLY).
.DESCRIPTION
  - system admin  MATTERMOST_ADMIN_USER (created with mmctl --local inside the container)
  - team          roottrail
  - channels      rt-shadow (private), incidents (public)
  - bot           roottrail-bot, member of the team and both channels
  - bot role      system_user_access_token + create_post_ephemeral (ephemeral Confirm posts)
  - bot token     written to deploy/local/.env as MATTERMOST_BOT_TOKEN (plus bot/team/channel ids)
  Safe to re-run: existing objects are reused; a new token is issued only if the one in .env
  no longer works.
#>
param([string]$BaseUrl = 'http://127.0.0.1:8065')
. (Join-Path $PSScriptRoot '_common.ps1')
Initialize-DockerPath
Initialize-EnvFile
$cfg = Read-EnvFile
$adminUser  = $cfg.MATTERMOST_ADMIN_USER
$adminEmail = $cfg.MATTERMOST_ADMIN_EMAIL
$adminPass  = $cfg.MATTERMOST_ADMIN_PASSWORD
if (-not $adminUser -or -not $adminPass) { throw 'MATTERMOST_ADMIN_USER / MATTERMOST_ADMIN_PASSWORD missing in .env' }

function Wait-Mattermost {
    for ($i = 0; $i -lt 60; $i++) {
        try { $p = Invoke-RestMethod "$BaseUrl/api/v4/system/ping" -TimeoutSec 5; if ($p.status -eq 'OK') { return } } catch {}
        Start-Sleep -Seconds 5
    }
    throw "Mattermost not reachable at $BaseUrl"
}

$script:Headers = @{}
function Invoke-Mm([string]$Method, [string]$Path, $Body = $null, [switch]$AllowNotFound) {
    $p = @{ Method = $Method; Uri = "$BaseUrl/api/v4$Path"; Headers = $script:Headers; ContentType = 'application/json'; TimeoutSec = 30 }
    if ($null -ne $Body) { $p.Body = ($Body | ConvertTo-Json -Depth 5 -Compress) }
    try { return Invoke-RestMethod @p }
    catch {
        $code = $null
        if ($_.Exception.Response) { $code = [int]$_.Exception.Response.StatusCode }
        if ($AllowNotFound -and ($code -eq 404 -or $code -eq 403)) { return $null }
        throw "Mattermost $Method $Path failed ($code): $($_.ErrorDetails.Message)"
    }
}

Wait-Mattermost

# 1. System admin (mmctl local mode avoids the first-user chicken-and-egg problem).
$exists = docker compose --project-directory $script:LocalDir -f $script:ComposeFile exec -T mattermost `
    mmctl --local user search $adminUser 2>&1 | Out-String
if ($exists -notmatch [regex]::Escape("username: $adminUser")) {
    Write-Host "Creating system admin '$adminUser'..."
    docker compose --project-directory $script:LocalDir -f $script:ComposeFile exec -T mattermost `
        mmctl --local user create --email $adminEmail --username $adminUser --password $adminPass --system-admin --email-verified
    if ($LASTEXITCODE -ne 0) { throw 'mmctl user create failed' }
} else { Write-Host "Admin '$adminUser' exists." }

# 2. Log in as admin.
$login = Invoke-WebRequest -UseBasicParsing -Method Post -Uri "$BaseUrl/api/v4/users/login" -ContentType 'application/json' `
    -Body (@{ login_id = $adminUser; password = $adminPass } | ConvertTo-Json)
$session = "$($login.Headers['Token'])"
$script:Headers = @{ Authorization = "Bearer $session" }
$admin = Invoke-Mm GET '/users/me'

# 3. Team.
$team = Invoke-Mm GET '/teams/name/roottrail' -AllowNotFound
if (-not $team) {
    Write-Host 'Creating team roottrail...'
    $team = Invoke-Mm POST '/teams' @{ name = 'roottrail'; display_name = 'RootTrail'; type = 'I' }
} else { Write-Host 'Team roottrail exists.' }
Invoke-Mm POST "/teams/$($team.id)/members" @{ team_id = $team.id; user_id = $admin.id } | Out-Null

# 4. Channels.
function Get-OrCreateChannel([string]$Name, [string]$Display, [string]$Type, [string]$Purpose) {
    $c = Invoke-Mm GET "/teams/$($team.id)/channels/name/$Name`?include_deleted=true" -AllowNotFound
    if ($c -and $c.delete_at -ne 0) { Invoke-Mm POST "/channels/$($c.id)/restore" | Out-Null }
    if (-not $c) {
        Write-Host "Creating channel $Name ($Type)..."
        $c = Invoke-Mm POST '/channels' @{ team_id = $team.id; name = $Name; display_name = $Display; type = $Type; purpose = $Purpose }
    } else { Write-Host "Channel $Name exists." }
    return $c
}
$shadow    = Get-OrCreateChannel 'rt-shadow' 'RT Shadow' 'P' 'RootTrail shadow-mode RCA posts (private)'
$incidents = Get-OrCreateChannel 'incidents' 'Incidents' 'O' 'Incident alerts and RootTrail RCA threads'
foreach ($c in @($shadow, $incidents)) { Invoke-Mm POST "/channels/$($c.id)/members" @{ user_id = $admin.id } | Out-Null }

# 5. Bot account.
$botUser = Invoke-Mm GET '/users/username/roottrail-bot' -AllowNotFound
if (-not $botUser) {
    Write-Host 'Creating bot roottrail-bot...'
    $bot = Invoke-Mm POST '/bots' @{ username = 'roottrail-bot'; display_name = 'RootTrail'; description = 'RootTrail AI investigator (local dev)' }
    $botUserId = $bot.user_id
} else {
    Write-Host 'Bot roottrail-bot exists.'
    $botUserId = $botUser.id
    $b = Invoke-Mm GET "/bots/$botUserId`?include_deleted=true" -AllowNotFound
    if ($b -and $b.delete_at -ne 0) { Invoke-Mm POST "/bots/$botUserId/enable" | Out-Null }
}
Invoke-Mm POST "/teams/$($team.id)/members" @{ team_id = $team.id; user_id = $botUserId } | Out-Null
foreach ($c in @($shadow, $incidents)) { Invoke-Mm POST "/channels/$($c.id)/members" @{ user_id = $botUserId } | Out-Null }

# 6. Bot role: create_post_ephemeral, needed for the ephemeral Confirm after Useful / Not useful
#    (POST /api/v4/posts/ephemeral checks this system-wide permission; without it the opener
#    happy path fails with 403). Team Edition has no API to create a new role (bulk-import scheme
#    roles are team/channel scoped and do not satisfy a system-wide check), so a dedicated built-in
#    system role stands in for the custom bot role: system_user_access_token, which by default only
#    carries the personal-access-token permissions and is held by no one else locally. Exactly one
#    permission, create_post_ephemeral, is added to it, and the bot gets that role on top of its
#    defaults. Both steps are idempotent.
$botRoleName = 'system_user_access_token'
$botRole = Invoke-Mm GET "/roles/name/$botRoleName"
$rolePermissions = @($botRole.permissions)
if ($rolePermissions -notcontains 'create_post_ephemeral') {
    Write-Host "Adding create_post_ephemeral to role $botRoleName..."
    Invoke-Mm PUT "/roles/$($botRole.id)/patch" @{ permissions = @($rolePermissions + 'create_post_ephemeral') } | Out-Null
} else { Write-Host "Role $botRoleName already has create_post_ephemeral." }
$botRoles = @("$((Invoke-Mm GET "/users/$botUserId").roles)".Split(' ', [StringSplitOptions]::RemoveEmptyEntries))
if ($botRoles -notcontains $botRoleName) {
    Write-Host "Assigning role $botRoleName to roottrail-bot..."
    Invoke-Mm PUT "/users/$botUserId/roles" @{ roles = (@($botRoles + $botRoleName) -join ' ') } | Out-Null
} else { Write-Host "roottrail-bot already has role $botRoleName." }

# 7. Bot access token (reuse the one in .env if it still authenticates as the bot).
$token = $cfg.MATTERMOST_BOT_TOKEN
$valid = $false
if ($token) {
    try {
        $me = Invoke-RestMethod -Uri "$BaseUrl/api/v4/users/me" -Headers @{ Authorization = "Bearer $token" } -TimeoutSec 10
        $valid = ($me.id -eq $botUserId)
    } catch { $valid = $false }
}
if (-not $valid) {
    Write-Host 'Issuing a new bot access token...'
    $t = Invoke-Mm POST "/users/$botUserId/tokens" @{ description = "roottrail local dev $(Get-Date -Format s)" }
    $token = $t.token
} else { Write-Host 'Bot token in .env is valid; keeping it.' }

Set-EnvValue 'MATTERMOST_BOT_TOKEN' $token
Set-EnvValue 'MATTERMOST_BOT_USER_ID' $botUserId
Set-EnvValue 'MATTERMOST_TEAM_ID' $team.id
Set-EnvValue 'MATTERMOST_SHADOW_CHANNEL_ID' $shadow.id
Set-EnvValue 'MATTERMOST_INCIDENTS_CHANNEL_ID' $incidents.id

Write-Host ''
Write-Host "Mattermost bootstrap done: team=roottrail ($($team.id)), rt-shadow=$($shadow.id) (private), incidents=$($incidents.id), bot=roottrail-bot ($botUserId)."
Write-Host "Bot token stored in $script:EnvFile as MATTERMOST_BOT_TOKEN."
