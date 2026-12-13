{{/*
roottrail.models (research R7) for the workloads that call the platform vLLM service: roottrail-worker,
the eval Job, the release-gate hook and the memory-promotion CronJob. Never roottrail-api (plan P15:
the API has no model access), so this is not part of roottrail-config.

`settings.models` (camelCase values) is rendered as one JSON value ROOTTRAIL__MODELS with the
kebab-case keys of ModelProfilesSettings. It is part of each pod spec (not a ConfigMap), so the
pre-upgrade release-gate hook replays with the candidate's routing and embedding model, and the
worker rolls when the routing changes.

API keys are never values (research R14a): a profile names a key of the secrets.vllm Secret in
`apiKeySecretKey`, a task role in `roleApiKeySecretKeys`; each becomes an env var taken from that
Secret (secretKeyRef), ROOTTRAIL__MODELS__PROFILES__<profile>__API_KEY or
ROOTTRAIL__MODELS__ROLE_API_KEYS__<role>, which the settings loader merges into ROOTTRAIL__MODELS.
An inline `apiKey` fails the render (roottrail.refuseInlineSecrets).

With no profiles configured nothing is rendered (the worker and the suites then refuse to start).
include "roottrail.modelsEnv" .
*/}}
{{- define "roottrail.modelsProfileKeys" -}}
{{- toJson (dict "baseUrl" "base-url" "model" "model" "temperature" "temperature" "maxTokens" "max-tokens" "reasoning" "reasoning" "dimensions" "dimensions" "timeoutSeconds" "timeout-seconds" "costUnitsPer1kTokens" "cost-units-per-1k-tokens" "apiKeySecretKey" "") -}}
{{- end -}}

{{- define "roottrail.modelsJson" -}}
{{- $m := .Values.settings.models | default dict -}}
{{- $roles := list "planner" "analyst" "verifier" "summarizer" "embedding" -}}
{{- $keys := include "roottrail.modelsProfileKeys" . | fromJson -}}
{{- $profiles := dict -}}
{{- range $name, $p := ($m.profiles | default dict) -}}
{{- if not (regexMatch "^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$" $name) -}}
{{- fail (printf "settings.models.profiles.%s: the name must be a lower-case DNS label (it is part of an environment variable name)" $name) -}}
{{- end -}}
{{- $url := toString ($p.baseUrl | default "") -}}
{{- if not (regexMatch "^https?://[^/@\\s]+(/.*)?$" $url) -}}
{{- fail (printf "settings.models.profiles.%s.baseUrl: %q must be an absolute http(s) URL without credentials" $name $url) -}}
{{- end -}}
{{- if not $p.model -}}
{{- fail (printf "settings.models.profiles.%s.model is required" $name) -}}
{{- end -}}
{{- $out := dict -}}
{{- range $k, $v := $p -}}
{{- if not (hasKey $keys $k) -}}
{{- fail (printf "settings.models.profiles.%s.%s is not a model profile setting (allowed: %s)" $name $k (keys $keys | sortAlpha | join ", ")) -}}
{{- end -}}
{{- $kebab := index $keys $k -}}
{{- if and $kebab (not (kindIs "invalid" $v)) -}}
{{- $_ := set $out $kebab $v -}}
{{- end -}}
{{- end -}}
{{- $_ := set $profiles $name $out -}}
{{- end -}}
{{- $routes := $m.routes | default dict -}}
{{- range $role := $roles -}}
{{- if not (hasKey $routes $role) -}}
{{- fail (printf "settings.models.routes.%s is required (one profile per task role: %s)" $role (join ", " $roles)) -}}
{{- end -}}
{{- end -}}
{{- range $role, $profile := $routes -}}
{{- if not (has $role $roles) -}}
{{- fail (printf "settings.models.routes.%s: unknown task role (allowed: %s)" $role (join ", " $roles)) -}}
{{- end -}}
{{- if not (hasKey $profiles (toString $profile)) -}}
{{- fail (printf "settings.models.routes.%s: unknown profile %q" $role (toString $profile)) -}}
{{- end -}}
{{- end -}}
{{- $out := dict "profiles" $profiles "routes" $routes -}}
{{- with $m.perServiceOverrides -}}
{{- $_ := set $out "per-service-overrides" . -}}
{{- end -}}
{{- with $m.allowedCidrs -}}
{{- $_ := set $out "allowed-cidrs" . -}}
{{- end -}}
{{- toJson $out -}}
{{- end -}}

{{- define "roottrail.modelsEnv" -}}
{{- $m := .Values.settings.models | default dict -}}
{{- if $m.profiles }}
- name: ROOTTRAIL__MODELS
  value: {{ include "roottrail.modelsJson" . | quote }}
{{- range $name, $p := $m.profiles }}
{{- with $p.apiKeySecretKey }}
- name: {{ printf "ROOTTRAIL__MODELS__PROFILES__%s__API_KEY" $name }}
  valueFrom:
    secretKeyRef:
      name: {{ $.Values.secrets.vllm }}
      key: {{ . | quote }}
{{- end }}
{{- end }}
{{- range $role, $key := ($m.roleApiKeySecretKeys | default dict) }}
{{- if not (has $role (list "planner" "analyst" "verifier" "summarizer" "embedding")) }}
{{- fail (printf "settings.models.roleApiKeySecretKeys.%s: unknown task role" $role) }}
{{- end }}
- name: {{ printf "ROOTTRAIL__MODELS__ROLE_API_KEYS__%s" $role }}
  valueFrom:
    secretKeyRef:
      name: {{ $.Values.secrets.vllm }}
      key: {{ $key | quote }}
{{- end }}
{{- end }}
{{- end -}}
