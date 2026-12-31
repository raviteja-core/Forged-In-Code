{{/*
Common labels applied to all ForgeRun Kubernetes resources.
*/}}
{{- define "forgerun.labels" -}}
app.kubernetes.io/name: forgerun
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: forgerun-control
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
forgerun.io/environment: {{ .Values.global.environment | quote }}
{{- end -}}

{{/*
Selector labels scoped to a specific component.
*/}}
{{- define "forgerun.selectorLabels" -}}
app.kubernetes.io/name: forgerun
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: {{ .component }}
{{- end -}}

{{/*
Strict immutable image digest guard.
Fails Helm template rendering if repository is missing, tag is mutable (latest/main/master),
or digest is missing/malformed. Outputs <registry>/<repository>@sha256:<64-hex> only.
*/}}
{{- define "forgerun.requireDigestImage" -}}
{{- $img := .image -}}
{{- $registry := .registry | trimSuffix "/" -}}
{{- $name := .name -}}
{{- if not $img.repository -}}
  {{- fail (printf "forgerun: image repository is required for %s" $name) -}}
{{- end -}}
{{- if regexMatch "[:@]" $img.repository -}}
  {{- fail (printf "forgerun: image repository %q for %s must not include a tag or digest delimiter (':' or '@')" $img.repository $name) -}}
{{- end -}}
{{- $tag := default "" $img.tag | lower -}}
{{- if or (eq $tag "latest") (eq $tag "main") (eq $tag "master") -}}
  {{- fail (printf "forgerun: mutable image tag %q is forbidden for %s; pin by immutable @sha256 digest" $img.tag $name) -}}
{{- end -}}
{{- $digest := default "" $img.digest -}}
{{- if not $digest -}}
  {{- fail (printf "forgerun: immutable image digest (sha256:<64-hex>) is required for %s" $name) -}}
{{- end -}}
{{- if not (regexMatch "^sha256:[0-9a-f]{64}$" $digest) -}}
  {{- fail (printf "forgerun: invalid digest %q for %s; expected lowercase sha256:<64-hex>" $digest $name) -}}
{{- end -}}
{{- printf "%s/%s@%s" $registry $img.repository $digest -}}
{{- end -}}

{{/*
Standard hardened pod securityContext (non-root, RuntimeDefault seccomp).
*/}}
{{- define "forgerun.podSecurityContext" -}}
runAsNonRoot: true
runAsUser: {{ .Values.global.runAsUser }}
runAsGroup: {{ .Values.global.runAsGroup }}
fsGroup: {{ .Values.global.fsGroup }}
seccompProfile:
  type: RuntimeDefault
{{- end -}}

{{/*
Standard hardened container securityContext (no privilege escalation, read-only rootfs, drop ALL).
*/}}
{{- define "forgerun.containerSecurityContext" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities:
  drop:
    - ALL
{{- end -}}

{{/*
Standard topology spread constraints across Availability Zones for HA replicas.
*/}}
{{- define "forgerun.topologySpread" -}}
topologySpreadConstraints:
  - maxSkew: 1
    topologyKey: topology.kubernetes.io/zone
    whenUnsatisfiable: ScheduleAnyway
    labelSelector:
      matchLabels:
        app.kubernetes.io/name: forgerun
        app.kubernetes.io/instance: {{ .root.Release.Name }}
        app.kubernetes.io/component: {{ .component }}
affinity:
  podAntiAffinity:
    preferredDuringSchedulingIgnoredDuringExecution:
      - weight: 100
        podAffinityTerm:
          topologyKey: kubernetes.io/hostname
          labelSelector:
            matchLabels:
              app.kubernetes.io/name: forgerun
              app.kubernetes.io/instance: {{ .root.Release.Name }}
              app.kubernetes.io/component: {{ .component }}
{{- end -}}
