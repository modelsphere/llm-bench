{{/*
Expand the name of the chart.
*/}}
{{- define "llm-bench.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
*/}}
{{- define "llm-bench.fullname" -}}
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

{{/*
Create chart name and version as used by the chart label.
*/}}
{{- define "llm-bench.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels
*/}}
{{- define "llm-bench.labels" -}}
helm.sh/chart: {{ include "llm-bench.chart" . }}
{{ include "llm-bench.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Selector labels
*/}}
{{- define "llm-bench.selectorLabels" -}}
app.kubernetes.io/name: {{ include "llm-bench.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Create the name of the service account to use
*/}}
{{- define "llm-bench.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- default (include "llm-bench.fullname" .) .Values.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}

{{/*
PostgreSQL service name
*/}}
{{- define "llm-bench.postgresql.fullname" -}}
{{- printf "%s-postgres" (include "llm-bench.fullname" .) | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Redis service name
*/}}
{{- define "llm-bench.redis.fullname" -}}
{{- printf "%s-redis" (include "llm-bench.fullname" .) | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Image references. `tag` is empty by default and falls back to the chart's
appVersion, so a chart upgrade moves the images with it and a pin is a single
explicit override rather than a value that silently means "latest".
*/}}
{{- define "llm-bench.backendImage" -}}
{{- printf "%s:%s" .Values.image.backend.repository (.Values.image.backend.tag | default .Chart.AppVersion) }}
{{- end }}

{{- define "llm-bench.frontendImage" -}}
{{- printf "%s:%s" .Values.image.frontend.repository (.Values.image.frontend.tag | default .Chart.AppVersion) }}
{{- end }}

{{/*
The wait-for-db init container, shared by the backend and the two hook Jobs.
It is bounded: an unbounded `until nc -z ...; sleep 2` waits for a database
that will never answer as patiently as for one still starting, and all the
caller sees is `helm install --wait` reporting `context deadline exceeded`
with nothing about what it waited for. On the way it says which address it is
trying and whether that name resolves, which is what tells a broken Service
from a slow one; it gives up after initContainer.waitForDbSeconds.
*/}}
{{- define "llm-bench.waitForDb" -}}
- name: wait-for-db
  image: "{{ .Values.initContainer.image.registry }}/{{ .Values.initContainer.image.repository }}:{{ .Values.initContainer.image.tag }}"
  imagePullPolicy: {{ .Values.image.backend.pullPolicy }}
  command:
    - sh
    - -c
    - |
      host={{ include "llm-bench.postgresql.fullname" . }}
      port=5432
      limit={{ .Values.initContainer.waitForDbSeconds }}
      started=$(date +%s)
      until nc -z "$host" "$port"; do
        waited=$(( $(date +%s) - started ))
        if [ "$waited" -ge "$limit" ]; then
          echo "giving up: $host:$port did not answer in ${waited}s."
          echo "the name resolves to:"
          nslookup "$host" 2>&1 || echo "  it does not resolve"
          echo "a name that does not resolve, or resolves to a service with no"
          echo "endpoints, means the database pod is not running or not ready;"
          echo "kubectl get pods,endpointslices in this namespace says which."
          exit 1
        fi
        echo "waiting for PostgreSQL at $host:$port (${waited}s of ${limit}s)"
        sleep 2
      done
      echo "PostgreSQL is ready at $host:$port"
{{- end }}
