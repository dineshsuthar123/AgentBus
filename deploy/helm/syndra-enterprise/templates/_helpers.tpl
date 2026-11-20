{{- define "syndra.name" -}}
{{- printf "%s-syndra" .Release.Name | trunc 45 | trimSuffix "-" -}}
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
