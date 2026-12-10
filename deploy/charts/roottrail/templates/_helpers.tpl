{{/*
Chart name, truncated to the 63 characters Kubernetes allows for names.
*/}}
{{- define "roottrail.name" -}}
{{- .Chart.Name | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Fully qualified release name.
*/}}
{{- define "roottrail.fullname" -}}
{{- if contains .Chart.Name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name .Chart.Name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}

{{/*
Common labels.
*/}}
{{- define "roottrail.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" }}
app.kubernetes.io/name: {{ include "roottrail.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/part-of: roottrail
{{- end }}

{{/*
Selector labels for one component: include "roottrail.selectorLabels" (dict "ctx" . "component" "api").
*/}}
{{- define "roottrail.selectorLabels" -}}
app.kubernetes.io/name: {{ include "roottrail.name" .ctx }}
app.kubernetes.io/instance: {{ .ctx.Release.Name }}
app.kubernetes.io/component: {{ .component }}
{{- end }}

{{/*
Image reference by digest: include "roottrail.image" (dict "image" .Values.images.backend "ctx" $).
Fails rendering when no digest is set, so an unpinned image never deploys. Only the `local`
profile (kind/k3d with images loaded by `kind load`, which have no registry digest) may fall back
to `images.<name>.tag`.
*/}}
{{- define "roottrail.image" -}}
{{- if .image.digest }}
{{- printf "%s@%s" .image.repository .image.digest }}
{{- else if and .image.tag (eq .ctx.Values.global.profile "local") }}
{{- printf "%s:%s" .image.repository .image.tag }}
{{- else }}
{{- fail (printf "images: a digest is required for %s (images are referenced by digest; a tag is accepted only with global.profile=local)" .image.repository) }}
{{- end }}
{{- end }}

{{/*
Labels of one component: include "roottrail.componentLabels" (dict "ctx" $ "component" "api").
*/}}
{{- define "roottrail.componentLabels" -}}
{{ include "roottrail.labels" .ctx }}
app.kubernetes.io/component: {{ .component }}
{{- end }}

{{/*
Pod-level securityContext shared by every RootTrail pod (non-root, RuntimeDefault seccomp).
*/}}
{{- define "roottrail.podSecurityContext" -}}
{{- toYaml .Values.podSecurityContext }}
{{- end }}

{{/*
Container-level securityContext shared by every RootTrail container (no privilege escalation,
read-only root file system, all capabilities dropped).
*/}}
{{- define "roottrail.containerSecurityContext" -}}
{{- toYaml .Values.containerSecurityContext }}
{{- end }}

{{/*
Names of the CNPG Services and of the database role Secrets.
*/}}
{{- define "roottrail.dbHost" -}}
{{- printf "%s-rw" .Values.database.clusterName }}
{{- end }}

{{/*
Secret holding the credentials of one database role:
include "roottrail.dbRoleSecret" (dict "ctx" $ "role" "app").
*/}}
{{- define "roottrail.dbRoleSecret" -}}
{{- $role := index .ctx.Values.database.roles .role }}
{{- default (printf "%s-%s" .ctx.Values.database.clusterName .role) $role.existingSecret }}
{{- end }}

{{/*
Environment variables that build one database URL from a role Secret, using Kubernetes
dependent-variable expansion so the password never appears in the pod spec:
include "roottrail.dbUrlEnv" (dict "ctx" $ "role" "app" "env" "ROOTTRAIL__DB__URL").
Generated passwords are alphanumeric, so they need no URL encoding; an existingSecret must hold a
URL-safe password.
*/}}
{{- define "roottrail.dbUrlEnv" -}}
{{- $role := index .ctx.Values.database.roles .role }}
{{- $pwVar := printf "ROOTTRAIL_DB_%s_PASSWORD" (upper .role) }}
- name: {{ $pwVar }}
  valueFrom:
    secretKeyRef:
      name: {{ include "roottrail.dbRoleSecret" (dict "ctx" .ctx "role" .role) }}
      key: password
- name: {{ .env }}
  value: {{ printf "postgresql+psycopg://%s:$(%s)@%s:%v/%s%s" $role.name $pwVar (include "roottrail.dbHost" .ctx) .ctx.Values.database.port .ctx.Values.database.name .ctx.Values.database.urlParams | quote }}
{{- end }}

{{/*
Environment shared by the backend containers (profile, OpenTelemetry, extra settings).
include "roottrail.backendEnv" (dict "ctx" $ "service" "roottrail-api")
*/}}
{{- define "roottrail.backendEnv" -}}
- name: ROOTTRAIL_PROFILE
  value: {{ .ctx.Values.global.profile | quote }}
- name: OTEL_SERVICE_NAME
  value: {{ .service | quote }}
{{- with .ctx.Values.otel.endpoint }}
- name: ROOTTRAIL__OBSERVABILITY__OTLP_ENDPOINT
  value: {{ . | quote }}
{{- end }}
{{- range $k, $v := .ctx.Values.config.env }}
- name: {{ $k }}
  value: {{ $v | quote }}
{{- end }}
{{- end }}

{{/*
Read-only Secret volumes and their mounts under /var/run/secrets/roottrail/<purpose>:
include "roottrail.secretVolumes" (dict "secrets" (list (list "oidc" "roottrail-oidc") ...))
include "roottrail.secretMounts" (same argument)
*/}}
{{- define "roottrail.secretVolumes" -}}
{{- range .secrets }}
- name: secret-{{ index . 0 }}
  secret:
    secretName: {{ index . 1 }}
    defaultMode: 0440
{{- end }}
{{- end }}

{{- define "roottrail.secretMounts" -}}
{{- range .secrets }}
- name: secret-{{ index . 0 }}
  mountPath: /var/run/secrets/roottrail/{{ index . 0 }}
  readOnly: true
{{- end }}
{{- end }}

{{/*
NetworkPolicy egress rules from a list of targets ({to: [peers], ports: [{port, protocol}]}).
A target with an empty `to` adds no rule; with no rule at all the result is `[]` (deny all).
include "roottrail.egressRules" (list .Values.networkPolicy.dns $db ...)
*/}}
{{- define "roottrail.egressRules" -}}
{{- $rules := list }}
{{- range . }}
{{- if and . .to }}
{{- $rules = append $rules (dict "to" .to "ports" .ports) }}
{{- end }}
{{- end }}
{{- if $rules }}
{{- toYaml $rules }}
{{- else }}
[]
{{- end }}
{{- end }}
