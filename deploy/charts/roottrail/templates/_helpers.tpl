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
Image reference by digest: include "roottrail.image" (dict "image" .Values.images.backend).
Fails rendering when no digest is set, so an unpinned image never deploys.
*/}}
{{- define "roottrail.image" -}}
{{- if not .image.digest }}
{{- fail (printf "images.%s.digest is required (images are referenced by digest)" .image.repository) }}
{{- end }}
{{- printf "%s@%s" .image.repository .image.digest }}
{{- end }}
