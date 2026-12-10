{{/*
Shared defaults for every RootTrail Kubernetes Job: the migration hook Job (T055) and, when they
are added, the content-audit CronJob (T186a) and the eval, release-gate and memory-promotion Jobs.
Retention and the historical import run inside roottrail-worker, so there are no other Jobs
(plan P4, P16; constitution ES-Stack).

Job spec fields:
  include "roottrail.job.spec" (dict "ctx" $ "job" .Values.migrate)
Pod spec fields (own ServiceAccount, no token, non-root, Never restart):
  include "roottrail.job.podSpec" (dict "ctx" $ "serviceAccount" "roottrail-migrate")
Container fields (image pull policy, securityContext, resources, writable /tmp):
  include "roottrail.job.container" (dict "ctx" $ "job" .Values.migrate)

A per-Job value overrides the matching key of .Values.jobs.defaults.
*/}}

{{- define "roottrail.job.value" -}}
{{- $job := .job | default dict }}
{{- if hasKey $job .key }}{{ index $job .key }}{{ else }}{{ index .ctx.Values.jobs.defaults .key }}{{ end }}
{{- end }}

{{- define "roottrail.job.spec" -}}
backoffLimit: {{ include "roottrail.job.value" (dict "ctx" .ctx "job" .job "key" "backoffLimit") }}
activeDeadlineSeconds: {{ include "roottrail.job.value" (dict "ctx" .ctx "job" .job "key" "activeDeadlineSeconds") }}
{{- $ttl := include "roottrail.job.value" (dict "ctx" .ctx "job" .job "key" "ttlSecondsAfterFinished") }}
{{- if $ttl }}
ttlSecondsAfterFinished: {{ $ttl }}
{{- end }}
{{- end }}

{{- define "roottrail.job.podSpec" -}}
serviceAccountName: {{ .serviceAccount }}
automountServiceAccountToken: false
enableServiceLinks: false
restartPolicy: Never
securityContext:
  {{- include "roottrail.podSecurityContext" .ctx | nindent 2 }}
{{- end }}

{{- define "roottrail.job.container" -}}
imagePullPolicy: {{ .ctx.Values.images.pullPolicy }}
securityContext:
  {{- include "roottrail.containerSecurityContext" .ctx | nindent 2 }}
resources:
  {{- $job := .job | default dict }}
  {{- toYaml (default .ctx.Values.jobs.defaults.resources $job.resources) | nindent 2 }}
{{- end }}

{{/*
The writable /tmp every Job container mounts (the root file system is read-only).
*/}}
{{- define "roottrail.job.tmpVolume" -}}
- name: tmp
  emptyDir:
    sizeLimit: 64Mi
{{- end }}

{{- define "roottrail.job.tmpMount" -}}
- name: tmp
  mountPath: /tmp
{{- end }}
