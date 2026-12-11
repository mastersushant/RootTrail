<#
.SYNOPSIS
  Kubernetes and Git sources for the local stack: a kind cluster running podinfo in namespace
  "demo", a read-only kubeconfig for RootTrail's Kubernetes connector, and the local demo Git repo
  with a deploy history (validation V1, V4, V13). LOCAL ONLY.
.DESCRIPTION
  Prerequisites (not installed by this script):
    - Docker Desktop (running)
    - kind   v0.26+   https://kind.sigs.k8s.io/  (winget install Kubernetes.kind)
    - kubectl         (Docker Desktop ships one; or winget install Kubernetes.kubectl)
    - git
  Steps (each idempotent; re-running converges and changes nothing that is already in place):
    1. Demo Git repo (default %LOCALAPPDATA%\RootTrail\demo-repo, the repo bad-deploy.ps1 extends):
       created if missing, with three back-dated deploy commits of deploy/podinfo.yaml.
    2. kind cluster "roottrail" (context kind-roottrail, node image kindest/node:v1.31.4).
    3. Namespace demo: Deployment + NodePort Service "podinfo" (nodePort 30898, also on
       http://127.0.0.1:9899) and a small in-cluster loadgen. Every commit of deploy/podinfo.yaml
       not yet rolled out is applied in order, so the Deployment's rollout history (ReplicaSet
       revisions, change-cause "git <sha>: <subject>") mirrors the Git history.
    4. Read-only access: ServiceAccount roottrail-system/roottrail-reader with get/list only on
       pods, events, deployments, replicasets, statefulsets, daemonsets (RoleBinding in demo) and
       nodes, namespaces (cluster-wide). Never secrets, never watch/exec/logs/proxy or writes.
       A kubeconfig with a token for it is written to %LOCALAPPDATA%\RootTrail\kind\roottrail-reader.kubeconfig
       and checked with "kubectl auth can-i".
    5. Prometheus: the kind node joins the compose network and
       deploy/local/prometheus/targets/kind-podinfo.json (file_sd) makes Prometheus scrape the
       kind podinfo with labels job=podinfo, service=podinfo, namespace=demo,
       cluster=kind-roottrail, so the same Demo* alert rules apply to it.
  -Sync only re-applies Git commits not yet rolled out (e.g. after bad-deploy.ps1 committed one).
  -Delete removes the cluster, the kubeconfig and the Prometheus target (the Git repo is kept).
.PARAMETER RepoPath
  The demo Git repo (default: $env:ROOTTRAIL_DEMO_REPO, else %LOCALAPPDATA%\RootTrail\demo-repo).
.EXAMPLE
  pwsh deploy/local/scripts/kind-demo.ps1
  pwsh deploy/local/scripts/kind-demo.ps1 -Sync
  pwsh deploy/local/scripts/kind-demo.ps1 -Delete
#>
param(
    [string]$RepoPath = $(if ($env:ROOTTRAIL_DEMO_REPO) { $env:ROOTTRAIL_DEMO_REPO } else { Join-Path $env:LOCALAPPDATA 'RootTrail\demo-repo' }),
    [string]$ClusterName = 'roottrail',
    [string]$NodeImage = 'kindest/node:v1.31.4',
    [switch]$Sync,
    [switch]$Delete
)
. (Join-Path $PSScriptRoot '_common.ps1')
Initialize-DockerPath

$context       = "kind-$ClusterName"
$nodeContainer = "$ClusterName-control-plane"
$stateDir      = Join-Path $env:LOCALAPPDATA 'RootTrail\kind'
$readerConfig  = Join-Path $stateDir 'roottrail-reader.kubeconfig'
$targetsDir    = Join-Path $script:LocalDir 'prometheus\targets'
$targetFile    = Join-Path $targetsDir 'kind-podinfo.json'
$composeNet    = 'roottrail-local_default'
$manifestRel   = 'deploy/podinfo.yaml'
$utf8          = New-Object Text.UTF8Encoding $false

foreach ($tool in 'kind', 'kubectl', 'git') {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {
        throw "$tool not found on PATH. Prerequisites: Docker Desktop, kind (winget install Kubernetes.kind), kubectl, git."
    }
}

function Invoke-Native {
    # Runs a native command; throws with its output on a non-zero exit code.
    param([string]$Exe, [string[]]$Arguments, [string]$InputText)
    if ($PSBoundParameters.ContainsKey('InputText')) { $out = $InputText | & $Exe @Arguments 2>&1 }
    else { $out = & $Exe @Arguments 2>&1 }
    if ($LASTEXITCODE -ne 0) { throw "$Exe $($Arguments -join ' ') failed (exit $LASTEXITCODE): $out" }
    return $out
}
function Invoke-Kubectl([string[]]$Arguments, [string]$InputText) {
    $all = @('--context', $context) + $Arguments
    if ($PSBoundParameters.ContainsKey('InputText')) { return Invoke-Native kubectl $all $InputText }
    return Invoke-Native kubectl $all
}
function Invoke-Git([string[]]$Arguments) { return Invoke-Native git (@('-C', $RepoPath) + $Arguments) }
function Test-Cluster { return @(& kind get clusters 2>$null) -contains $ClusterName }

# ------------------------------------------------------------------------------------- delete
if ($Delete) {
    if (Test-Cluster) { Invoke-Native kind @('delete', 'cluster', '--name', $ClusterName) | Out-Host }
    foreach ($f in $readerConfig, $targetFile) { if (Test-Path $f) { Remove-Item -Force $f } }
    Write-Host "kind cluster '$ClusterName', reader kubeconfig and Prometheus target removed (Git repo kept: $RepoPath)."
    return
}

# ------------------------------------------------------------------------------- 1. Git repo
function Write-Manifest([string]$Image, [int]$Replicas, [bool]$RandomError, [string]$Note) {
    # Same format as bad-deploy.ps1 (T097a), which extends this repo.
    $content = @(
        '# Demo deployment of podinfo (RootTrail local validation repo). LOCAL ONLY.'
        'service: podinfo'
        'namespace: demo'
        "image: $Image"
        "replicas: $Replicas"
        "randomError: $($RandomError.ToString().ToLowerInvariant())"
        "note: $Note"
    ) -join "`n"
    [IO.File]::WriteAllText((Join-Path $RepoPath $manifestRel), $content + "`n", $utf8)
}

function Add-DatedCommit([string]$Message, [datetime]$When) {
    $stamp = $When.ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ss+00:00')
    $env:GIT_AUTHOR_DATE = $stamp; $env:GIT_COMMITTER_DATE = $stamp
    try {
        Invoke-Git @('add', '--', $manifestRel) | Out-Null
        Invoke-Git @('commit', '-q', '--no-gpg-sign', '-m', $Message) | Out-Null
    } finally { Remove-Item Env:GIT_AUTHOR_DATE, Env:GIT_COMMITTER_DATE -ErrorAction SilentlyContinue }
}

if (-not (Test-Path (Join-Path $RepoPath '.git'))) {
    Write-Host "Creating the demo Git repo with a deploy history at $RepoPath ..."
    New-Item -ItemType Directory -Force (Join-Path $RepoPath 'deploy') | Out-Null
    Invoke-Git @('init', '-q', '-b', 'main') | Out-Null
    Invoke-Git @('config', 'user.name', 'RootTrail Demo') | Out-Null
    Invoke-Git @('config', 'user.email', 'demo@roottrail.local') | Out-Null
    $now = Get-Date
    Write-Manifest 'ghcr.io/stefanprodan/podinfo:6.7.0' 1 $false 'initial deployment'
    Add-DatedCommit 'deploy(podinfo): initial deployment 6.7.0' $now.AddDays(-3)
    Write-Manifest 'ghcr.io/stefanprodan/podinfo:6.7.0' 2 $false 'second replica for availability'
    Add-DatedCommit 'deploy(podinfo): scale to 2 replicas' $now.AddHours(-30)
    Write-Manifest 'ghcr.io/stefanprodan/podinfo:6.7.1' 2 $false 'upgrade to podinfo 6.7.1'
    Add-DatedCommit 'deploy(podinfo): upgrade to 6.7.1' $now.AddHours(-5)
} else {
    Write-Host "Demo Git repo exists: $RepoPath"
}

# ---------------------------------------------------------------------------- 2. kind cluster
if (-not $Sync) {
    if (Test-Cluster) {
        Write-Host "kind cluster '$ClusterName' exists."
    } else {
        $kindConfig = @(
            'kind: Cluster'
            'apiVersion: kind.x-k8s.io/v1alpha4'
            'nodes:'
            '  - role: control-plane'
            '    extraPortMappings:'
            '      - containerPort: 30898'
            '        hostPort: 9899'
            '        listenAddress: "127.0.0.1"'
        ) -join "`n"
        $kindFile = Join-Path ([IO.Path]::GetTempPath()) 'roottrail-kind.yaml'
        [IO.File]::WriteAllText($kindFile, $kindConfig + "`n", $utf8)
        Write-Host "Creating kind cluster '$ClusterName' ($NodeImage) ..."
        Invoke-Native kind @('create', 'cluster', '--name', $ClusterName, '--image', $NodeImage, '--config', $kindFile, '--wait', '120s') | Out-Host
    }
    # Images the compose stack already pulled are side-loaded (faster, no registry access needed).
    foreach ($image in 'ghcr.io/stefanprodan/podinfo:6.7.0', 'ghcr.io/stefanprodan/podinfo:6.7.1', 'curlimages/curl:8.11.1') {
        & docker image inspect $image *> $null
        if ($LASTEXITCODE -ne 0) { & docker pull -q $image | Out-Null }
        if ($LASTEXITCODE -eq 0) { & kind load docker-image $image --name $ClusterName *> $null }
    }
} elseif (-not (Test-Cluster)) {
    throw "kind cluster '$ClusterName' does not exist; run kind-demo.ps1 without -Sync first."
}

# ----------------------------------------------------------- 3. workload, history and loadgen
$baseManifests = @'
apiVersion: v1
kind: Namespace
metadata:
  name: demo
---
apiVersion: v1
kind: Service
metadata:
  name: podinfo
  namespace: demo
  labels: { app: podinfo }
spec:
  type: NodePort
  selector: { app: podinfo }
  ports:
    - { name: http, port: 9898, targetPort: 9898, nodePort: 30898 }
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: loadgen
  namespace: demo
  labels: { app: loadgen }
spec:
  replicas: 1
  selector: { matchLabels: { app: loadgen } }
  template:
    metadata: { labels: { app: loadgen } }
    spec:
      containers:
        - name: loadgen
          image: curlimages/curl:8.11.1
          imagePullPolicy: IfNotPresent
          command: ["/bin/sh", "-c"]
          args:
            - |
              i=0
              while true; do
                i=$((i + 1)); path=/api/info
                if [ $((i % 50)) -eq 0 ]; then path=/status/500; fi
                curl -s -o /dev/null --max-time 5 -A roottrail-loadgen "http://podinfo.demo:9898$path"
                sleep 0.5
              done
          resources: { limits: { memory: 32Mi } }
'@
Invoke-Kubectl @('apply', '-f', '-') $baseManifests | Out-Host

function ConvertFrom-DemoManifest([string]$Text) {
    $values = @{ image = 'ghcr.io/stefanprodan/podinfo:6.7.1'; replicas = '1'; randomError = 'false' }
    foreach ($line in ($Text -split "`n")) {
        if ($line -match '^\s*([A-Za-z]+):\s*(.*?)\s*$') { $values[$Matches[1]] = $Matches[2] }
    }
    return $values
}

function Get-PodinfoDeployment([string]$Sha, [string]$Subject, $Values) {
    $podArgs = '["--port=9898", "--level=info"]'
    if ($Values.randomError -eq 'true') {
        $podArgs = '["--port=9898", "--level=info", "--random-delay", "--random-delay-max=3", "--random-error"]'
    }
    $cause = ("git {0}: {1}" -f $Sha.Substring(0, 7), $Subject) -replace '"', "'"
    return @"
apiVersion: apps/v1
kind: Deployment
metadata:
  name: podinfo
  namespace: demo
  labels: { app: podinfo }
  annotations:
    kubernetes.io/change-cause: "$cause"
spec:
  replicas: $([int]$Values.replicas)
  revisionHistoryLimit: 20
  selector: { matchLabels: { app: podinfo } }
  template:
    metadata:
      labels: { app: podinfo }
      annotations: { roottrail.dev/commit: "$Sha" }
    spec:
      containers:
        - name: podinfod
          image: $($Values.image)
          imagePullPolicy: IfNotPresent
          command: ["./podinfo"]
          args: $podArgs
          ports: [{ containerPort: 9898, name: http }]
          readinessProbe: { httpGet: { path: /readyz, port: 9898 }, periodSeconds: 5 }
          resources: { requests: { cpu: 10m, memory: 32Mi }, limits: { memory: 64Mi } }
"@
}

$commits = @(Invoke-Git @('log', '--reverse', '--format=%H%x09%s', '--', $manifestRel) | Where-Object { $_ })
$current = (& kubectl --context $context -n demo get deployment podinfo -o 'jsonpath={.spec.template.metadata.annotations.roottrail\.dev/commit}' 2>$null) -join ''
$start = 0
if ($current) {
    $index = -1
    for ($i = 0; $i -lt $commits.Count; $i++) { if ($commits[$i].StartsWith($current)) { $index = $i } }
    $start = if ($index -ge 0) { $index + 1 } else { [Math]::Max(0, $commits.Count - 1) }
}
if ($start -ge $commits.Count) {
    Write-Host "podinfo in kind already runs the Git HEAD ($($current.Substring(0, 7)))."
}
for ($i = $start; $i -lt $commits.Count; $i++) {
    $sha, $subject = $commits[$i] -split "`t", 2
    $values = ConvertFrom-DemoManifest ((Invoke-Git @('show', "${sha}:$manifestRel")) -join "`n")
    Write-Host "Rolling out $($sha.Substring(0, 7)) $subject ..."
    Invoke-Kubectl @('apply', '-f', '-') (Get-PodinfoDeployment $sha $subject $values) | Out-Host
    & kubectl --context $context -n demo rollout status deployment/podinfo --timeout=180s | Out-Host
    if ($LASTEXITCODE -ne 0) { Write-Warning "rollout of $($sha.Substring(0, 7)) did not finish in 180 s" }
}
if ($Sync) {
    Invoke-Kubectl @('-n', 'demo', 'rollout', 'history', 'deployment/podinfo') | Out-Host
    return
}

# ------------------------------------------------------------------- 4. read-only kubeconfig
$rbac = @'
apiVersion: v1
kind: Namespace
metadata:
  name: roottrail-system
---
apiVersion: v1
kind: ServiceAccount
metadata:
  name: roottrail-reader
  namespace: roottrail-system
automountServiceAccountToken: false
---
# Namespaced evidence: get/list only, never secrets (bound per namespace below).
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: roottrail-reader
rules:
  - apiGroups: [""]
    resources: [pods, events]
    verbs: [get, list]
  - apiGroups: [apps]
    resources: [deployments, replicasets, statefulsets, daemonsets]
    verbs: [get, list]
  - apiGroups: [events.k8s.io]
    resources: [events]
    verbs: [get, list]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: roottrail-reader
  namespace: demo
roleRef: { apiGroup: rbac.authorization.k8s.io, kind: ClusterRole, name: roottrail-reader }
subjects:
  - { kind: ServiceAccount, name: roottrail-reader, namespace: roottrail-system }
---
# Cluster-scoped context: node conditions and namespace list (health check).
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: roottrail-reader-cluster
rules:
  - apiGroups: [""]
    resources: [nodes, namespaces]
    verbs: [get, list]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: roottrail-reader-cluster
roleRef: { apiGroup: rbac.authorization.k8s.io, kind: ClusterRole, name: roottrail-reader-cluster }
subjects:
  - { kind: ServiceAccount, name: roottrail-reader, namespace: roottrail-system }
'@
Invoke-Kubectl @('apply', '-f', '-') $rbac | Out-Host

$token = (& kubectl --context $context -n roottrail-system create token roottrail-reader --duration=8760h 2>$null) -join ''
if (-not $token) { $token = (Invoke-Kubectl @('-n', 'roottrail-system', 'create', 'token', 'roottrail-reader', '--duration=720h')) -join '' }
$server = (Invoke-Native kubectl @('config', 'view', '--raw', '-o', "jsonpath={.clusters[?(@.name=='$context')].cluster.server}")) -join ''
$caData = (Invoke-Native kubectl @('config', 'view', '--raw', '-o', "jsonpath={.clusters[?(@.name=='$context')].cluster.certificate-authority-data}")) -join ''
if (-not $server -or -not $caData) { throw "could not read server/CA of context $context from the admin kubeconfig" }
New-Item -ItemType Directory -Force $stateDir | Out-Null
$kubeconfig = @"
apiVersion: v1
kind: Config
clusters:
  - name: $context
    cluster:
      server: $server
      certificate-authority-data: $caData
users:
  - name: roottrail-reader
    user:
      token: $token
contexts:
  - name: roottrail-reader@$context
    context: { cluster: $context, user: roottrail-reader, namespace: demo }
current-context: roottrail-reader@$context
"@
[IO.File]::WriteAllText($readerConfig, $kubeconfig, $utf8)

# Verify: allowed reads work, everything else is refused.
$checks = @(
    @{ Verb = 'list'; Resource = 'pods';                   Ns = 'demo'; Expect = 'yes' }
    @{ Verb = 'get';  Resource = 'deployments.apps';       Ns = 'demo'; Expect = 'yes' }
    @{ Verb = 'list'; Resource = 'events';                 Ns = 'demo'; Expect = 'yes' }
    @{ Verb = 'list'; Resource = 'nodes';                  Ns = '';     Expect = 'yes' }
    @{ Verb = 'list'; Resource = 'secrets';                Ns = 'demo'; Expect = 'no' }
    @{ Verb = 'get';  Resource = 'secrets';                Ns = 'demo'; Expect = 'no' }
    @{ Verb = 'watch'; Resource = 'pods';                  Ns = 'demo'; Expect = 'no' }
    @{ Verb = 'create'; Resource = 'pods'; Sub = 'exec';     Ns = 'demo'; Expect = 'no' }
    @{ Verb = 'get';  Resource = 'pods'; Sub = 'log';       Ns = 'demo'; Expect = 'no' }
    @{ Verb = 'patch'; Resource = 'deployments.apps';      Ns = 'demo'; Expect = 'no' }
    @{ Verb = 'list'; Resource = 'pods';                   Ns = 'kube-system'; Expect = 'no' }
)
foreach ($c in $checks) {
    $canArgs = @('--kubeconfig', $readerConfig, 'auth', 'can-i', $c.Verb, $c.Resource)
    if ($c.Sub) { $canArgs += @('--subresource', $c.Sub) }  # 'pods/log' would mean a pod named log
    if ($c.Ns) { $canArgs += @('-n', $c.Ns) }
    $answer = ((& kubectl @canArgs 2>$null) -join '').Trim()
    if ($answer -ne $c.Expect) { throw "RBAC check failed: can-i $($c.Verb) $($c.Resource) sub=$($c.Sub) -n $($c.Ns) = '$answer', expected '$($c.Expect)'" }
}
Write-Host "Read-only kubeconfig written and verified: $readerConfig"

# ------------------------------------------------------------ 5. Prometheus scrape (file_sd)
& docker network inspect $composeNet *> $null
if ($LASTEXITCODE -eq 0) {
    $networks = (& docker inspect --format '{{json .NetworkSettings.Networks}}' $nodeContainer) -join ''
    if ($networks -notmatch [regex]::Escape("""$composeNet""")) {
        Invoke-Native docker @('network', 'connect', $composeNet, $nodeContainer) | Out-Null
    }
    New-Item -ItemType Directory -Force $targetsDir | Out-Null
    $target = '[{"targets":["' + $nodeContainer + ':30898"],"labels":{"job":"podinfo","service":"podinfo","namespace":"demo","cluster":"' + $context + '"}}]'
    [IO.File]::WriteAllText($targetFile, $target + "`n", $utf8)
    Write-Host "Prometheus scrapes the kind podinfo via $targetFile (picked up within ~1 min)."
} else {
    Write-Warning "compose network $composeNet not found (local stack not running): Prometheus target skipped; re-run after up.ps1."
}

$remote = ([Uri](Resolve-Path $RepoPath).Path).AbsoluteUri
Write-Host ''
Write-Host 'RootTrail connections for the local demo (LOCAL ONLY):'
Write-Host "  kubernetes: kubeconfig=$readerConfig  cluster=$context  namespaces=[demo]"
Write-Host "  git:        remote=$remote  allowed_protocols=file  branches=[main]  paths=[deploy]"
Write-Host "  podinfo in kind: http://127.0.0.1:9899   rollout history:"
Invoke-Kubectl @('-n', 'demo', 'rollout', 'history', 'deployment/podinfo') | Out-Host
