# Shared helpers for running RootTrail itself on the host against the local stack (dot-sourced).
# LOCAL ONLY: ROOTTRAIL_PROFILE=local, throwaway credentials from deploy/local/.env.
# Secret values are written to files under %LOCALAPPDATA%\RootTrail\secrets and never printed.
. (Join-Path $PSScriptRoot '_common.ps1')

$script:RepoRoot    = (Resolve-Path (Join-Path $PSScriptRoot '..\..\..')).Path
$script:RtHome      = Join-Path $env:LOCALAPPDATA 'RootTrail'
$script:SecretsDir  = Join-Path $script:RtHome 'secrets'
$script:LogDir      = Join-Path $script:RtHome 'logs'
$script:RunDir      = Join-Path $script:RtHome 'run'
$script:PidFile     = Join-Path $script:RunDir 'roottrail.pids.json'
$script:Kubeconfig  = Join-Path $script:RtHome 'kind\roottrail-reader.kubeconfig'
$script:DemoRepo    = if ($env:ROOTTRAIL_DEMO_REPO) { $env:ROOTTRAIL_DEMO_REPO } else { Join-Path $script:RtHome 'demo-repo' }
$script:GitRemote   = 'file:///' + ($script:DemoRepo -replace '\\', '/')
$script:OllamaUrl   = if ($env:ROOTTRAIL_OLLAMA_URL) { $env:ROOTTRAIL_OLLAMA_URL } else { 'http://127.0.0.1:11434/v1' }
$script:OllamaModel = if ($env:ROOTTRAIL_OLLAMA_MODEL) { $env:ROOTTRAIL_OLLAMA_MODEL } else { 'qwen3:8b' }
# Embedding model of the memory-embedding task (incident memory, FR-042): Ollama serves no
# embeddings for qwen3:8b, so pull a 1024-dimension embedding model (e.g. `ollama pull bge-m3`) and
# set ROOTTRAIL_OLLAMA_EMBEDDING_MODEL; without it graded memory entries stay without an embedding.
$script:OllamaEmbeddingModel = if ($env:ROOTTRAIL_OLLAMA_EMBEDDING_MODEL) { $env:ROOTTRAIL_OLLAMA_EMBEDDING_MODEL } else { $script:OllamaModel }

function Write-SecretFile([string]$Path, [string]$Value) {
    # Writes without a trailing newline; the content never reaches the console.
    New-Item -ItemType Directory -Force (Split-Path $Path) | Out-Null
    [IO.File]::WriteAllText($Path, $Value)
}

function New-RandomKeyFile([string]$Path) {
    if (Test-Path $Path) { return }
    $bytes = [byte[]]::new(32)
    [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    Write-SecretFile $Path (($bytes | ForEach-Object { $_.ToString('x2') }) -join '')
    Write-Host "Generated $Path"
}

function Require-EnvValue($EnvMap, [string]$Name) {
    $value = $EnvMap[$Name]
    if (-not $value) {
        throw "$Name is not set in $script:EnvFile. Run deploy/local/scripts/up.ps1 (Mattermost bootstrap) first."
    }
    return $value
}

function Initialize-RootTrailSecrets($EnvMap) {
    New-RandomKeyFile (Join-Path $script:SecretsDir 'redaction-hmac\key')
    New-RandomKeyFile (Join-Path $script:SecretsDir 'callback-hmac\key')
    # Refreshed on every run: the bootstrap may have issued a new bot token.
    Write-SecretFile (Join-Path $script:SecretsDir 'mattermost\token') (Require-EnvValue $EnvMap 'MATTERMOST_BOT_TOKEN')
    Write-SecretFile (Join-Path $script:SecretsDir 'webhook-tokens\local-alertmanager') (Require-EnvValue $EnvMap 'ALERTMANAGER_INTAKE_TOKEN')
}

function ConvertTo-CompactJson($Value) { return ($Value | ConvertTo-Json -Depth 10 -Compress) }

function Set-RootTrailEnvironment {
    <# Sets the ROOTTRAIL_* variables of this PowerShell process (inherited by the processes it starts). #>
    $envMap = Read-EnvFile
    Initialize-RootTrailSecrets $envMap
    $appPassword      = Require-EnvValue $envMap 'ROOTTRAIL_APP_PASSWORD'
    $migratorPassword = Require-EnvValue $envMap 'ROOTTRAIL_MIGRATOR_PASSWORD'

    $env:ROOTTRAIL_PROFILE = 'local'
    $env:ROOTTRAIL__DB__URL = "postgresql+psycopg://roottrail_app:$appPassword@127.0.0.1:5432/roottrail"
    $env:ROOTTRAIL__DB__MIGRATOR_URL = "postgresql+psycopg://roottrail_migrator:$migratorPassword@127.0.0.1:5432/roottrail"
    $env:ROOTTRAIL__REDACTION__HMAC_KEY_FILE = Join-Path $script:SecretsDir 'redaction-hmac\key'
    # One local model serves every role: run one investigation at a time (alerts that arrive
    # meanwhile stay QUEUED) instead of several competing for it.
    $env:ROOTTRAIL__INVESTIGATION__MAX_CONCURRENT = '1'
    # Unbuffered stdout/stderr: the logs redirected to files are written as they happen.
    $env:PYTHONUNBUFFERED = '1'

    $env:ROOTTRAIL__ALERT_SOURCES = ConvertTo-CompactJson @{
        'local-alertmanager' = @{
            type       = 'ALERTMANAGER'
            token_file = (Join-Path $script:SecretsDir 'webhook-tokens\local-alertmanager')
        }
    }

    $env:ROOTTRAIL__CONNECTORS = ConvertTo-CompactJson @{
        connections = @{
            'local-prometheus' = @{ type = 'prometheus'; options = @{ 'base-url' = 'http://127.0.0.1:9090' } }
            'local-elasticsearch' = @{
                type    = 'elasticsearch'
                options = @{
                    'base-url'        = 'http://127.0.0.1:9200'
                    'timestamp-field' = '@timestamp'
                    'message-fields'  = 'msg,message,log'
                }
            }
            'local-kind' = @{
                type    = 'kubernetes'
                # The reader kubeconfig's current context (roottrail-reader@kind-roottrail) is used.
                options = @{ cluster = 'kind-roottrail'; kubeconfig = $script:Kubeconfig }
            }
            'demo-repo' = @{
                type    = 'git'
                options = @{
                    'remote-url'        = $script:GitRemote
                    'allowed-protocols' = 'file'
                    'mirror-dir'        = (Join-Path $script:RtHome 'git-mirrors\demo-repo')
                }
            }
        }
    }

    # One local OpenAI-compatible model (Ollama) for every chat role; the embedding route uses
    # $script:OllamaEmbeddingModel (graded incident-memory entries, US3/US6). Loopback is allowed for
    # model endpoints only because ROOTTRAIL_PROFILE=local.
    # reasoning=off sends reasoning_effort "none": qwen3.6 otherwise "thinks" for thousands of
    # tokens before the JSON reply (a planner call took 134 s / 5288 tokens and the next one timed
    # out; with thinking off the same call takes about 20 s / 1000 tokens). max-tokens 4096 is
    # ample for every structured reply (a full plan is about 1000 tokens); timeout-seconds 300
    # bounds one call (the service wall clock is 900 s).
    # allowed-cidrs is spelled out because roottrail-eval (memory-promotion, pilot suites) has no
    # local-profile loopback allowance of its own; the app accepts these only with ROOTTRAIL_PROFILE=local.
    $env:ROOTTRAIL__MODELS = ConvertTo-CompactJson @{
        'allowed-cidrs' = @('127.0.0.0/8', '::1/128')
        profiles = @{
            local    = @{ 'base-url' = $script:OllamaUrl; model = $script:OllamaModel; 'max-tokens' = 4096; 'timeout-seconds' = 300; reasoning = 'off' }
            embedder = @{ 'base-url' = $script:OllamaUrl; model = $script:OllamaEmbeddingModel; dimensions = 1024 }
        }
        routes = @{ planner = 'local'; analyst = 'local'; verifier = 'local'; summarizer = 'local'; embedding = 'embedder' }
    }

    $env:ROOTTRAIL__MATTERMOST__BASE_URL = 'http://127.0.0.1:8065'
    $env:ROOTTRAIL__MATTERMOST__BOT_USER_ID = Require-EnvValue $envMap 'MATTERMOST_BOT_USER_ID'
    $env:ROOTTRAIL__MATTERMOST__TOKEN_FILE = Join-Path $script:SecretsDir 'mattermost\token'
    $env:ROOTTRAIL__MATTERMOST__CALLBACK_HMAC_KEY_FILE = Join-Path $script:SecretsDir 'callback-hmac\key'
    # Mattermost runs in Docker: it reaches the API on the host through host.docker.internal.
    $env:ROOTTRAIL__MATTERMOST__ACTIONS_URL = 'http://host.docker.internal:8080/api/v1/integrations/mattermost/actions'
    # The grade dialog posts back here (ChatWriteGuard allow-list of dialog callback URLs, T140).
    $env:ROOTTRAIL__MATTERMOST__DIALOG_CALLBACK_URLS = '["http://host.docker.internal:8080/api/v1/integrations/mattermost/dialogs"]'
    # Acknowledgement tracking (FR-036, R20): the worker polls the local Alertmanager's silences
    # (unauthenticated, so no secret-dir); a silence matching an alert acknowledges it.
    $env:ROOTTRAIL__ACK_TRACKING__SOURCES = ConvertTo-CompactJson @{
        'local-alertmanager' = @{ 'base-url' = 'http://127.0.0.1:9093'; type = 'ALERTMANAGER' }
    }
    # LOCAL ONLY: the local Mattermost has no SSO, so its users carry no OpenID auth_data; let the
    # callback identity mapping fall back to username/email (off by default, never in the pilot;
    # roottrail.mattermost.identity.allow-username-email-fallback, research R13).
    $env:ROOTTRAIL__MATTERMOST__IDENTITY__ALLOW_USERNAME_EMAIL_FALLBACK = 'true'
    # RCA posts link to <base-url>/investigations/<id>: the web UI, i.e. the Vite dev server
    # (`cd ui; pnpm dev`, quickstart section 2), not the API on :8080 (roottrail.ui.base-url, T129).
    $env:ROOTTRAIL__UI__BASE_URL = 'http://localhost:5173'
    return $envMap
}
