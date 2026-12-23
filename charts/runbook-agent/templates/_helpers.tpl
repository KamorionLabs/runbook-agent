{{- define "runbook-agent.fullname" -}}
{{- if contains .Chart.Name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name .Chart.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "runbook-agent.selectorLabels" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "runbook-agent.labels" -}}
{{ include "runbook-agent.selectorLabels" . }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end -}}

{{- define "runbook-agent.serviceAccountName" -}}
{{- default (include "runbook-agent.fullname" .) .Values.serviceAccount.name -}}
{{- end -}}

{{- define "runbook-agent.image" -}}
{{- if .Values.image.digest -}}
{{- printf "%s@%s" .Values.image.repository .Values.image.digest -}}
{{- else -}}
{{- printf "%s:%s" .Values.image.repository .Values.image.tag -}}
{{- end -}}
{{- end -}}

{{- define "runbook-agent.runtimeClassName" -}}
{{- if eq .Values.runtimeClassName "none" -}}
{{- else if .Values.runtimeClassName -}}
{{- .Values.runtimeClassName -}}
{{- else if eq .Values.profile "eks" -}}
isolated-sandbox
{{- else -}}
kata-vm-isolation
{{- end -}}
{{- end -}}

{{- define "runbook-agent.serviceBusFqdn" -}}
{{- printf "%s.servicebus.windows.net" .Values.queue.namespace -}}
{{- end -}}

{{- define "runbook-agent.validate" -}}
{{- $v := .Values -}}
{{- if not (has $v.profile (list "eks" "aks")) -}}
{{- fail "profile must be eks or aks" -}}
{{- end -}}
{{- if or (not $v.image.repository) (and (not $v.image.digest) (not $v.image.tag)) -}}
{{- fail "image.repository and image.digest (or image.tag) are required" -}}
{{- end -}}
{{- if and $v.runbooks.commitSha (not (regexMatch "^[0-9a-f]{40}$" $v.runbooks.commitSha)) -}}
{{- fail "runbooks.commitSha must be a full 40-character SHA, or empty to follow the branch" -}}
{{- end -}}
{{- if not $v.runbooks.repository -}}
{{- fail "runbooks.repository is required" -}}
{{- end -}}
{{- if eq $v.runbooks.auth "entra" -}}
{{- if or (not $v.agent.entra) (not (hasPrefix "https://" $v.runbooks.repository)) -}}
{{- fail "runbooks.auth entra needs agent.entra and an https runbooks.repository" -}}
{{- end -}}
{{- else if eq $v.runbooks.auth "ssh" -}}
{{- if or (not $v.runbooks.sshKeySecret) (not $v.runbooks.knownHostsConfigMap) -}}
{{- fail "runbooks.auth ssh needs runbooks.sshKeySecret and runbooks.knownHostsConfigMap" -}}
{{- end -}}
{{- else -}}
{{- fail "runbooks.auth must be ssh or entra" -}}
{{- end -}}
{{- if not $v.agent.agent_actor_ids -}}
{{- fail "agent.agent_actor_ids is required: it stops the agent from triggering itself" -}}
{{- end -}}
{{- if and (not $v.agent.freshservice) (not $v.agent.azure_devops) -}}
{{- fail "configure agent.freshservice, agent.azure_devops or both" -}}
{{- end -}}
{{- if and $v.agent.freshservice (not $v.freshserviceApiKeySecret) -}}
{{- fail "freshserviceApiKeySecret is required with agent.freshservice" -}}
{{- end -}}
{{- if eq $v.profile "eks" -}}
{{- if or (not $v.queue.url) (not $v.storage.bucket) (not $v.region) -}}
{{- fail "eks profile needs queue.url, storage.bucket and region" -}}
{{- end -}}
{{- else -}}
{{- if or (not $v.queue.namespace) (not $v.queue.name) (not $v.storage.accountUrl) (not $v.storage.container) -}}
{{- fail "aks profile needs queue.namespace, queue.name, storage.accountUrl and storage.container" -}}
{{- end -}}
{{- if not (index $v.serviceAccount.annotations "azure.workload.identity/client-id") -}}
{{- fail "aks profile needs serviceAccount.annotations azure.workload.identity/client-id" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "runbook-agent.config" -}}
{{- $v := .Values -}}
{{- $config := dict
  "profile" $v.profile
  "runbooks" (dict "repository" $v.runbooks.repository "checkout_dir" "/work/runbooks" "path" $v.runbooks.path "branch" $v.runbooks.branch "auth" $v.runbooks.auth)
  "model_routes_file" "/etc/runbook-agent/models.json"
  "approvals" $v.agent.approvals
  "agent_actor_ids" $v.agent.agent_actor_ids
  "max_run_seconds" $v.agent.max_run_seconds
-}}
{{- if $v.runbooks.commitSha -}}
{{- $_ := set (index $config "runbooks") "commit_sha" $v.runbooks.commitSha -}}
{{- end -}}
{{- if $v.runbooks.include -}}
{{- $_ := set (index $config "runbooks") "include" $v.runbooks.include -}}
{{- end -}}
{{- if $v.runbooks.tokenScope -}}
{{- $_ := set (index $config "runbooks") "token_scope" $v.runbooks.tokenScope -}}
{{- end -}}
{{- if eq $v.profile "eks" -}}
{{- $_ := set $config "region" $v.region -}}
{{- $_ := set $config "queue" (dict "url" $v.queue.url) -}}
{{- $storage := dict "bucket" $v.storage.bucket -}}
{{- if $v.storage.kmsKeyId -}}
{{- $_ := set $storage "kms_key_id" $v.storage.kmsKeyId -}}
{{- end -}}
{{- $_ := set $config "storage" $storage -}}
{{- else -}}
{{- $_ := set $config "queue" (dict "namespace" (include "runbook-agent.serviceBusFqdn" .) "name" $v.queue.name) -}}
{{- $_ := set $config "storage" (dict "account_url" $v.storage.accountUrl "container" $v.storage.container) -}}
{{- end -}}
{{- if $v.agent.entra -}}
{{- $_ := set $config "entra" $v.agent.entra -}}
{{- else if eq $v.profile "aks" -}}
{{- $_ := set $config "entra" (dict "mode" "workload-identity") -}}
{{- end -}}
{{- if $v.agent.freshservice -}}
{{- $_ := set $config "freshservice" (merge (dict "api_key_file" "/var/run/secrets/freshservice/api-key") $v.agent.freshservice) -}}
{{- end -}}
{{- range $key := list "cloud" "kubernetes" -}}
{{- if index $v.agent $key -}}
{{- $_ := set $config $key (index $v.agent $key) -}}
{{- end -}}
{{- end -}}
{{- if $v.agent.pull_requests -}}
{{- $_ := set $config "pull_requests" $v.agent.pull_requests -}}
{{- end -}}
{{- if $v.agent.azure_devops -}}
{{- $_ := set $config "azure_devops" $v.agent.azure_devops -}}
{{- end -}}
{{- $config | toPrettyJson -}}
{{- end -}}
