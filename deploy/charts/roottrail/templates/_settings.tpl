{{/*
Helpers for the settings rendered into roottrail-config (configmap.yaml) and the Deployments.
*/}}

{{/*
A duration as ISO 8601: `6s` -> PT6S, `10m` -> PT10M, `7d` -> P7D; an ISO 8601 value passes
unchanged.
include "roottrail.isoDuration" .Values.settings.killSwitch.maxStaleness
*/}}
{{- define "roottrail.isoDuration" -}}
{{- $v := toString . -}}
{{- if regexMatch "^[0-9]+(\\.[0-9]+)?[smhSMH]$" $v -}}
{{- printf "PT%s" (upper $v) -}}
{{- else if regexMatch "^[0-9]+[dD]$" $v -}}
{{- printf "P%s" (upper $v) -}}
{{- else if regexMatch "^P" $v -}}
{{- $v -}}
{{- else -}}
{{- fail (printf "settings: %q is not a duration (use e.g. 6s, 10m, 1h, 7d or ISO 8601)" $v) -}}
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
roottrail.intake.volatile-labels (T157, research R4) as one JSON list for
ROOTTRAIL__INTAKE__VOLATILE_LABELS: label names (Prometheus syntax), each optionally ending in one
`*` (prefix match). The same rule as roottrail_investigation.correlation.VolatileLabels, so a bad
pattern fails the render instead of the roottrail-api start-up. An empty list excludes no label.
include "roottrail.volatileLabels" .
*/}}
{{- define "roottrail.volatileLabels" -}}
{{- $labels := .Values.settings.intake.volatileLabels -}}
{{- if not (kindIs "slice" $labels) -}}
{{- fail "settings.intake.volatileLabels must be a list of label names, e.g. [\"pod\", \"instance\", \"__*\"]" -}}
{{- end -}}
{{- range $labels -}}
{{- if not (regexMatch "^[A-Za-z_][A-Za-z0-9_]*\\*?$" (toString .)) -}}
{{- fail (printf "settings.intake.volatileLabels: %q is not a label name (a prefix may end in one *)" (toString .)) -}}
{{- end -}}
{{- end -}}
{{- toJson $labels -}}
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

{{/*
roottrail.ack-tracking.sources (T143, research R20) as one JSON value for
ROOTTRAIL__ACK_TRACKING__SOURCES: `{<name>: {base-url, type?, secret-dir?}}`. `secret-dir` is set
only when the source has a `secretName`: the worker mounts that Secret at
/var/run/secrets/roottrail/alertsource-<name> (worker-deployment.yaml). Names are DNS labels of
at most 40 characters (the volume is `secret-alertsource-<name>`); `type` is required unless
alertSources.<name> exists (its type is then used).
include "roottrail.ackTrackingSources" .
*/}}
{{- define "roottrail.ackTrackingSources" -}}
{{- $out := dict -}}
{{- range $name, $src := (.Values.settings.ackTracking.sources | default dict) -}}
{{- if not (regexMatch "^[a-z0-9]([a-z0-9-]{0,38}[a-z0-9])?$" $name) -}}
{{- fail (printf "settings.ackTracking.sources.%s: the name must be a lower-case DNS label of at most 40 characters" $name) -}}
{{- end -}}
{{- $url := toString ($src.baseUrl | default "") | trimSuffix "/" -}}
{{- if not (regexMatch "^https?://[^/@\\s]+(/.*)?$" $url) -}}
{{- fail (printf "settings.ackTracking.sources.%s.baseUrl: %q must be an absolute http(s) URL without credentials" $name $url) -}}
{{- end -}}
{{- $entry := dict "base-url" $url -}}
{{- if $src.type -}}
{{- if not (has (upper $src.type) (list "ALERTMANAGER" "GRAFANA")) -}}
{{- fail (printf "settings.ackTracking.sources.%s.type: %q must be ALERTMANAGER or GRAFANA" $name $src.type) -}}
{{- end -}}
{{- $_ := set $entry "type" (upper $src.type) -}}
{{- else if not (hasKey ($.Values.alertSources | default dict) $name) -}}
{{- fail (printf "settings.ackTracking.sources.%s.type is required (no alertSources.%s to take it from)" $name $name) -}}
{{- end -}}
{{- if $src.secretName -}}
{{- $_ := set $entry "secret-dir" (printf "/var/run/secrets/roottrail/alertsource-%s" $name) -}}
{{- end -}}
{{- $_ := set $out $name $entry -}}
{{- end -}}
{{- toJson $out -}}
{{- end -}}
