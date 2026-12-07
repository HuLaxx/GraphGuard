{{- define "graphguard-scoring.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{- define "graphguard-scoring.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{- define "graphguard-scoring.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{- define "graphguard-scoring.selectorLabels" -}}
app.kubernetes.io/name: {{ include "graphguard-scoring.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{- define "graphguard-scoring.labels" -}}
helm.sh/chart: {{ include "graphguard-scoring.chart" . }}
{{ include "graphguard-scoring.selectorLabels" . }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/part-of: graphguard
graphguard.dev/data-scope: synthetic-only
{{- end }}

{{- define "graphguard-scoring.secretName" -}}
{{- if .Values.auth.existingSecret }}
{{- .Values.auth.existingSecret }}
{{- else }}
{{- printf "%s-api-key" (include "graphguard-scoring.fullname" .) }}
{{- end }}
{{- end }}

{{- define "graphguard-scoring.image" -}}
{{- printf "%s:%s" .Values.image.repository (default .Chart.AppVersion .Values.image.tag) }}
{{- end }}

{{/* Shared pod/container hardening used by the Deployment and the helm test pod. */}}
{{- define "graphguard-scoring.containerSecurityContext" -}}
{{- toYaml .Values.securityContext }}
{{- end }}
