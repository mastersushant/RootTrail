{{/*
Helpers for the settings rendered into roottrail-config (configmap.yaml) and the Deployments.
*/}}

{{/*
A duration as ISO 8601: `6s` -> PT6S, `10m` -> PT10M; an ISO 8601 value passes unchanged.
include "roottrail.isoDuration" .Values.settings.killSwitch.maxStaleness
*/}}
{{- define "roottrail.isoDuration" -}}
{{- $v := toString . -}}
{{- if regexMatch "^[0-9]+(\\.[0-9]+)?[smhSMH]$" $v -}}
{{- printf "PT%s" (upper $v) -}}
{{- else if regexMatch "^P" $v -}}
{{- $v -}}
{{- else -}}
{{- fail (printf "settings: %q is not a duration (use e.g. 6s, 10m, 1h or ISO 8601)" $v) -}}
{{- end -}}
{{- end -}}

{{/*
roottrail.ui.base-url (T129): `ui.baseUrl`, or the public Ingress origin when empty
(https with `ingress.public.tlsSecretName`, else http). Must be an absolute http(s) URL.
include "roottrail.uiBaseUrl" .
*/}}
{{- define "roottrail.uiBaseUrl" -}}
{{- $url := .Values.ui.baseUrl | default "" | toString | trimSuffix "/" -}}
{{- if not $url -}}
{{- $pub := .Values.ingress.public -}}
{{- $url = printf "%s://%s" (ternary "https" "http" (not (empty $pub.tlsSecretName))) $pub.host -}}
{{- end -}}
{{- if not (regexMatch "^https?://[^/@\\s]+(/.*)?$" $url) -}}
{{- fail (printf "ui.baseUrl: %q must be an absolute http(s) URL without credentials, e.g. https://roottrail.internal" $url) -}}
{{- end -}}
{{- $url -}}
{{- end -}}

{{/*
L7 (research R14a): secrets are never chart values. Render fails when one is given inline:
- any non-empty value whose key is a secret name (token, password, clientSecret, apiKey, hmacKey,
  ...) anywhere in the values except the `secrets` map (which holds Secret *names*);
- an extra environment variable (config.env, api.env, worker.env) whose name ends in TOKEN,
  SECRET, PASSWORD or KEY (the `..._FILE` path variables are fine), or whose value is a URL with
  a password in it.
include "roottrail.refuseInlineSecrets" .
*/}}
{{- define "roottrail.refuseInlineSecrets" -}}
{{- $root := . -}}
{{- range $k, $v := .Values -}}
{{- if ne $k "secrets" -}}
{{- include "roottrail.refuseInlineSecretsIn" (dict "path" $k "value" $v "root" $root) -}}
{{- end -}}
{{- end -}}
{{- range $envKey := list "config" "api" "worker" -}}
{{- $section := index $root.Values $envKey | default dict -}}
{{- range $name, $value := ($section.env | default dict) -}}
{{- $upper := upper $name -}}
{{- if and (regexMatch "(TOKEN|SECRET|PASSWORD|KEY)$" $upper) (not (hasSuffix "_FILE" $upper)) -}}
{{- fail (printf "%s.env.%s: secrets are not chart values; mount them from a Secret and point the matching ..._FILE setting at the file (research R14a)" $envKey $name) -}}
{{- end -}}
{{- if regexMatch "://[^/@:]+:[^/@]+@" (toString $value) -}}
{{- fail (printf "%s.env.%s: the URL carries a password; use a Secret (research R14a)" $envKey $name) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "roottrail.refuseInlineSecretsIn" -}}
{{- $secretKeys := list "token" "bottoken" "accesstoken" "password" "clientsecret" "client_secret" "apikey" "api_key" "hmackey" "hmac_key" "previouskey" "previous_key" "secretkey" "secret_key" "privatekey" "private_key" -}}
{{- if kindIs "map" .value -}}
{{- $ctx := . -}}
{{- range $k, $v := .value -}}
{{- $path := printf "%s.%s" $ctx.path $k -}}
{{- if and (has (lower $k) $secretKeys) (not (empty $v)) -}}
{{- if hasPrefix "alertSources." $ctx.path -}}
{{- fail (printf "%s: inline alert-source tokens are refused; put the token in key %q of the %s Secret (secrets.webhookTokens; FR-041, research R14a)" $path (trimPrefix "alertSources." $ctx.path) $ctx.root.Values.secrets.webhookTokens) -}}
{{- else -}}
{{- fail (printf "%s: secrets are not chart values; reference an existing Secret instead (see `secrets` in values.yaml; research R14a)" $path) -}}
{{- end -}}
{{- end -}}
{{- include "roottrail.refuseInlineSecretsIn" (dict "path" $path "value" $v "root" $ctx.root) -}}
{{- end -}}
{{- else if kindIs "slice" .value -}}
{{- $ctx := . -}}
{{- range $i, $v := .value -}}
{{- include "roottrail.refuseInlineSecretsIn" (dict "path" (printf "%s[%d]" $ctx.path $i) "value" $v "root" $ctx.root) -}}
{{- end -}}
{{- end -}}
{{- end -}}
