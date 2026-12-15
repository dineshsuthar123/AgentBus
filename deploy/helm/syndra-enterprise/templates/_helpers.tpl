{{- define "syndra.name" -}}
{{- printf "%s-syndra" .Release.Name | trunc 45 | trimSuffix "-" -}}
{{- end -}}

{{- define "syndra.siemConfigVolume" -}}
- name: siem-config
  secret:
    secretName: {{ required "siem.existingConfigSecret must contain reviewed collector configuration" .Values.siem.existingConfigSecret | quote }}
    items:
      - key: {{ .Values.siem.configKey | quote }}
        path: collectors.json
{{- end -}}

{{- define "syndra.commonLabels" -}}
app.kubernetes.io/name: syndra-enterprise
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "syndra.podSecurity" -}}
runAsNonRoot: true
seccompProfile:
  type: RuntimeDefault
{{- end -}}

{{- define "syndra.containerSecurity" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities:
  drop: ["ALL"]
{{- end -}}

{{- define "syndra.secret" -}}
valueFrom:
  secretKeyRef:
    name: {{ .name | quote }}
    key: {{ .key | quote }}
{{- end -}}

{{- define "syndra.databaseEnv" -}}
- name: SYNDRA_ENTERPRISE_DSN
  {{- include "syndra.secret" (dict "name" .Values.api.existingSecret "key" .Values.api.dsnKey) | nindent 2 }}
- name: SYNDRA_ENTERPRISE_DB_DURABILITY
  value: {{ .Values.databaseDurability | quote }}
{{- end -}}

{{- define "syndra.schemaInit" -}}
- name: wait-for-schema
  image: {{ required "api.image must specify an enterprise service image" .root.Values.api.image | quote }}
  command: ["python", "-I", "-B", "-c"]
  args:
    - |-
      {{- required "Missing database schema check" (.root.Files.Get "files/database_readiness.py") | nindent 6 }}
    - {{ .component | quote }}
  securityContext:
    {{- include "syndra.containerSecurity" .root | nindent 4 }}
  env:
    {{- include "syndra.databaseEnv" .root | nindent 4 }}
  resources:
    {{- toYaml .resources | nindent 4 }}
{{- end -}}
