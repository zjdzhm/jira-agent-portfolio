{{- /*
Jira Agent Helper Templates
*/}}

{{- define "jira-agent.name" -}}
{{- default .Chart.Name .Values.global.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{- define "jira-agent.fullname" -}}
{{- if .Values.global.fullnameOverride }}
{{- .Values.global.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.global.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{- define "jira-agent.labels" -}}
helm.sh/chart: "{{ .Chart.Name }}-{{ .Chart.Version }}"
app.kubernetes.io/name: "{{ include "jira-agent.name" . }}"
app.kubernetes.io/instance: "{{ .Release.Name }}"
app.kubernetes.io/managed-by: "{{ .Release.Service }}"
app.kubernetes.io/version: "{{ .Chart.AppVersion }}"
{{- end }}

{{- define "jira-agent.selectorLabels" -}}
app.kubernetes.io/name: "{{ include "jira-agent.name" . }}"
app.kubernetes.io/instance: "{{ .Release.Name }}"
{{- end }}

{{- define "jira-agent.imagePullSecrets" -}}
{{- if .Values.global.imagePullSecrets }}
imagePullSecrets:
{{- range .Values.global.imagePullSecrets }}
  - name: {{ . }}
{{- end }}
{{- end }}
{{- end }}

{{- define "jira-agent.imageRegistry" -}}
{{- if .Values.global.imageRegistry }}
{{- printf "%s/" .Values.global.imageRegistry }}
{{- end }}
{{- end }}

{{- define "jira-agent.namespace" -}}
{{- .Values.global.namespace | default .Release.Namespace }}
{{- end }}

{{- define "jira-agent.feishuWs.fullname" -}}
{{- printf "%s-%s" (include "jira-agent.fullname" .) .Values.feishuWs.name | trunc 63 | trimSuffix "-" }}
{{- end }}

{{- define "jira-agent.feishuWorker.fullname" -}}
{{- printf "%s-%s" (include "jira-agent.fullname" .) .Values.feishuWorker.name | trunc 63 | trimSuffix "-" }}
{{- end }}

{{- define "jira-agent.jiraApi.fullname" -}}
{{- printf "%s-%s" (include "jira-agent.fullname" .) .Values.jiraApi.name | trunc 63 | trimSuffix "-" }}
{{- end }}

{{- define "jira-agent.jiraWebhook.fullname" -}}
{{- printf "%s-%s" (include "jira-agent.fullname" .) .Values.jiraWebhook.name | trunc 63 | trimSuffix "-" }}
{{- end }}

{{- define "jira-agent.jiraWorker.fullname" -}}
{{- printf "%s-%s" (include "jira-agent.fullname" .) .Values.jiraWorker.name | trunc 63 | trimSuffix "-" }}
{{- end }}

{{- define "jira-agent.redis.fullname" -}}
{{- printf "%s-redis" (include "jira-agent.fullname" .) | trunc 63 | trimSuffix "-" }}
{{- end }}

{{- define "jira-agent.historicalSearch.fullname" -}}
{{- printf "%s-%s" (include "jira-agent.fullname" .) .Values.historicalSearch.name | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
环境变量辅助模板
*/}}

{{- define "jira-agent.commonEnv" -}}
- name: LOG_LEVEL
  value: {{ .Values.logLevel | quote }}
- name: REDIS_URL
  value: {{ include "jira-agent.redisUrl" . | quote }}
- name: REDIS_DEDUP_TTL
  value: "3600"
- name: SCHEDULER_SYNC_INTERVAL
  value: {{ .Values.scheduler.syncInterval | quote }}
- name: REPORT_TIMEZONE
  value: {{ .Values.scheduler.timezone | quote }}
{{- end }}

{{- define "jira-agent.feishuEnv" -}}
- name: FEISHU_APP_ID
  valueFrom:
    configMapKeyRef:
      name: {{ include "jira-agent.fullname" . }}-config
      key: FEISHU_APP_ID
- name: FEISHU_APP_SECRET
  valueFrom:
    secretKeyRef:
      name: {{ include "jira-agent.fullname" . }}-secret
      key: FEISHU_APP_SECRET
- name: FEISHU_ENCRYPT_KEY
  valueFrom:
    configMapKeyRef:
      name: {{ include "jira-agent.fullname" . }}-config
      key: FEISHU_ENCRYPT_KEY
      optional: true
- name: FEISHU_VERIFICATION_TOKEN
  valueFrom:
    configMapKeyRef:
      name: {{ include "jira-agent.fullname" . }}-config
      key: FEISHU_VERIFICATION_TOKEN
      optional: true
{{- end }}

{{- define "jira-agent.jiraEnv" -}}
- name: JIRA_URL
  valueFrom:
    configMapKeyRef:
      name: {{ include "jira-agent.fullname" . }}-config
      key: JIRA_URL
- name: JIRA_VERIFY_SSL
  valueFrom:
    configMapKeyRef:
      name: {{ include "jira-agent.fullname" . }}-config
      key: JIRA_VERIFY_SSL
- name: JIRA_SITE_FIELD_NAME
  valueFrom:
    configMapKeyRef:
      name: {{ include "jira-agent.fullname" . }}-config
      key: JIRA_SITE_FIELD_NAME
- name: JIRA_ATTACHMENT_MAX_MB
  valueFrom:
    configMapKeyRef:
      name: {{ include "jira-agent.fullname" . }}-config
      key: JIRA_ATTACHMENT_MAX_MB
- name: JIRA_ATTACHMENT_TIMEOUT
  valueFrom:
    configMapKeyRef:
      name: {{ include "jira-agent.fullname" . }}-config
      key: JIRA_ATTACHMENT_TIMEOUT
- name: JIRA_USERNAME
  valueFrom:
    secretKeyRef:
      name: {{ include "jira-agent.fullname" . }}-secret
      key: JIRA_USERNAME
      optional: true
- name: JIRA_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ include "jira-agent.fullname" . }}-secret
      key: JIRA_PASSWORD
      optional: true
- name: JIRA_TOKEN
  valueFrom:
    secretKeyRef:
      name: {{ include "jira-agent.fullname" . }}-secret
      key: JIRA_TOKEN
      optional: true
- name: JIRA_PLUGIN_API_KEY
  valueFrom:
    secretKeyRef:
      name: {{ include "jira-agent.fullname" . }}-secret
      key: JIRA_PLUGIN_API_KEY
{{- end }}

{{- define "jira-agent.redisUrl" -}}
{{- if .Values.redis.enabled }}
{{- printf "redis://%s:6379/0" (include "jira-agent.redis.fullname" .) }}
{{- else }}
{{- .Values.redis.externalUrl }}
{{- end }}
{{- end }}

{{- define "jira-agent.feishuWsEnv" -}}
{{ include "jira-agent.commonEnv" . }}
{{ include "jira-agent.feishuEnv" . }}
- name: HEALTH_PORT
  value: {{ .Values.feishuWs.port | quote }}
{{- end }}

{{- define "jira-agent.agentEnv" -}}
- name: LLM_API_URL
  valueFrom:
    configMapKeyRef:
      name: {{ include "jira-agent.fullname" . }}-config
      key: LLM_API_URL
- name: LLM_API_KEY
  valueFrom:
    secretKeyRef:
      name: {{ include "jira-agent.fullname" . }}-secret
      key: LLM_API_KEY
      optional: true
- name: LLM_MODEL
  valueFrom:
    configMapKeyRef:
      name: {{ include "jira-agent.fullname" . }}-config
      key: LLM_MODEL
- name: LLM_TIMEOUT
  valueFrom:
    configMapKeyRef:
      name: {{ include "jira-agent.fullname" . }}-config
      key: LLM_TIMEOUT
- name: LLM_MAX_TOKENS
  valueFrom:
    configMapKeyRef:
      name: {{ include "jira-agent.fullname" . }}-config
      key: LLM_MAX_TOKENS
- name: AGENT_ENABLED
  valueFrom:
    configMapKeyRef:
      name: {{ include "jira-agent.fullname" . }}-config
      key: AGENT_ENABLED
- name: AGENT_SESSION_TTL
  valueFrom:
    configMapKeyRef:
      name: {{ include "jira-agent.fullname" . }}-config
      key: AGENT_SESSION_TTL
- name: AGENT_MAX_ITERATIONS
  valueFrom:
    configMapKeyRef:
      name: {{ include "jira-agent.fullname" . }}-config
      key: AGENT_MAX_ITERATIONS
# === HISTORICAL_SEARCH_INTEGRATION: BEGIN ADDED ENV REFERENCES ===
- name: HISTORICAL_SEARCH_URL
  valueFrom:
    configMapKeyRef:
      name: {{ include "jira-agent.fullname" . }}-config
      key: HISTORICAL_SEARCH_URL
- name: HISTORICAL_SEARCH_API_KEY
  valueFrom:
    secretKeyRef:
      name: {{ include "jira-agent.fullname" . }}-secret
      key: HISTORICAL_SEARCH_API_KEY
      optional: true
- name: HISTORICAL_SEARCH_CSV_THRESHOLD
  valueFrom:
    configMapKeyRef:
      name: {{ include "jira-agent.fullname" . }}-config
      key: HISTORICAL_SEARCH_CSV_THRESHOLD
# === HISTORICAL_SEARCH_INTEGRATION: END ADDED ENV REFERENCES ===
{{- end }}

{{- define "jira-agent.nextcloudEnv" -}}
- name: NEXTCLOUD_URL
  valueFrom:
    configMapKeyRef:
      name: {{ include "jira-agent.fullname" . }}-config
      key: NEXTCLOUD_URL
- name: NEXTCLOUD_USERNAME
  valueFrom:
    secretKeyRef:
      name: {{ include "jira-agent.fullname" . }}-secret
      key: NEXTCLOUD_USERNAME
- name: NEXTCLOUD_APP_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ include "jira-agent.fullname" . }}-secret
      key: NEXTCLOUD_APP_PASSWORD
- name: NEXTCLOUD_VERIFY_SSL
  valueFrom:
    configMapKeyRef:
      name: {{ include "jira-agent.fullname" . }}-config
      key: NEXTCLOUD_VERIFY_SSL
- name: NEXTCLOUD_TIMEOUT
  valueFrom:
    configMapKeyRef:
      name: {{ include "jira-agent.fullname" . }}-config
      key: NEXTCLOUD_TIMEOUT
{{- end }}

{{- define "jira-agent.feishuWorkerEnv" -}}
{{ include "jira-agent.commonEnv" . }}
{{ include "jira-agent.feishuEnv" . }}
{{ include "jira-agent.jiraEnv" . }}
{{ include "jira-agent.agentEnv" . }}
{{ include "jira-agent.nextcloudEnv" . }}
- name: HEALTH_PORT
  value: {{ .Values.feishuWorker.port | quote }}
{{- end }}

{{- define "jira-agent.jiraApiEnv" -}}
{{ include "jira-agent.commonEnv" . }}
{{ include "jira-agent.feishuEnv" . }}
{{ include "jira-agent.jiraEnv" . }}
- name: WEBHOOK_PORT
  value: {{ .Values.jiraApi.port | quote }}
- name: ADMIN_API_KEY
  valueFrom:
    secretKeyRef:
      name: {{ include "jira-agent.fullname" . }}-secret
      key: ADMIN_API_KEY
- name: DEFAULT_NOTIFY_CHAT_ID
  value: {{ .Values.defaultNotifyChatId | quote }}
{{- end }}

{{- define "jira-agent.jiraWorkerEnv" -}}
{{ include "jira-agent.commonEnv" . }}
{{ include "jira-agent.feishuEnv" . }}
{{ include "jira-agent.jiraEnv" . }}
- name: HEALTH_PORT
  value: {{ .Values.jiraWorker.port | quote }}
{{- end }}

{{- define "jira-agent.jiraWebhookEnv" -}}
{{ include "jira-agent.commonEnv" . }}
- name: WEBHOOK_PORT
  value: {{ .Values.jiraWebhook.port | quote }}

{{- end }}
