{{/*
Copyright Broadcom, Inc. All Rights Reserved.
SPDX-License-Identifier: APACHE-2.0
Modified for the downstream Operator-managed Ruler mode.
*/}}

{{/* vim: set filetype=mustache: */}}

{{/*
Fully qualified app name for PostgreSQL
*/}}
{{- define "thanos.minio.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- printf "%s-minio" .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- $name := default .Chart.Name .Values.nameOverride -}}
{{- if contains $name .Release.Name -}}
{{- printf "%s-minio" .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s-minio" .Release.Name $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
Return the proper Thanos bucketweb fullname
*/}}
{{- define "thanos.bucketweb.fullname" -}}
{{- printf "%s-%s" (include "common.names.fullname" .) "bucketweb" | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/*
Return the proper Thanos compactor fullname
*/}}
{{- define "thanos.compactor.fullname" -}}
{{- printf "%s-%s" (include "common.names.fullname" .) "compactor" | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/*
Return the proper Thanos query-frontend fullname
*/}}
{{- define "thanos.query-frontend.fullname" -}}
{{- printf "%s-%s" (include "common.names.fullname" .) "query-frontend" | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/*
Return the proper Thanos query fullname
*/}}
{{- define "thanos.query.fullname" -}}
{{- printf "%s-%s" (include "common.names.fullname" .) "query" | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/*
Return the proper Thanos receive-distributor fullname
*/}}
{{- define "thanos.receive-distributor.fullname" -}}
{{- printf "%s-%s" (include "common.names.fullname" .) "receive-distributor" | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/*
Return the proper Thanos receive fullname
*/}}
{{- define "thanos.receive.fullname" -}}
{{- printf "%s-%s" (include "common.names.fullname" .) "receive" | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/*
Return the proper Thanos compactor fullname
*/}}
{{- define "thanos.ruler.fullname" -}}
{{- printf "%s-%s" (include "common.names.fullname" .) "ruler" | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/* Select the active Ruler backend. */}}
{{- define "thanos.ruler.operator.enabled" -}}
{{- if and .Values.ruler.enabled (default dict .Values.ruler.operator).enabled -}}true{{- end -}}
{{- end -}}

{{- define "thanos.ruler.native.enabled" -}}
{{- if and .Values.ruler.enabled (not (include "thanos.ruler.operator.enabled" .)) -}}true{{- end -}}
{{- end -}}

{{/* The opt-in supplies the Receive destination and its specific policy allowances. */}}
{{- define "thanos.ruler.operator.remoteWriteToReceive.enabled" -}}
{{- $enabled := (default dict .Values.ruler.operator).remoteWriteToReceive -}}
{{- if and (include "thanos.ruler.operator.enabled" .) (kindIs "bool" $enabled) $enabled -}}true{{- end -}}
{{- end -}}

{{/* Remote write makes the Operator Ruler use a local WAL instead of shipping blocks. */}}
{{- define "thanos.ruler.usesObjstore" -}}
{{- if include "thanos.ruler.operator.enabled" . -}}
  {{- $spec := .Values.ruler.operator.spec -}}
  {{- include "thanos.ruler.operator.validateSpecFields" $spec -}}
  {{- if not (or (default dict $spec).remoteWrite (include "thanos.ruler.operator.remoteWriteToReceive.enabled" .)) -}}true{{- end -}}
{{- else if .Values.ruler.enabled -}}true
{{- end -}}
{{- end -}}

{{/* The chart owns the Alertmanager checksum only when it renders the configuration Secret. */}}
{{- define "thanos.ruler.native.podAnnotations" -}}
{{- $rendered := include "common.tplvalues.render" (dict "value" .value "context" .context) -}}
{{- if .alertmanagersChecksum -}}
  {{- $annotations := fromYaml $rendered -}}
  {{- if hasKey $annotations "checksum/alertmanagers-configuration" -}}
    {{- with omit $annotations "checksum/alertmanagers-configuration" -}}
      {{- toYaml . -}}
    {{- end -}}
  {{- else -}}
    {{- $rendered -}}
  {{- end -}}
{{- else -}}
  {{- $rendered -}}
{{- end -}}
{{- end -}}

{{/* Leave room within a 63-character volume name for thanos-ruler-, -rulefiles- and the index. */}}
{{- define "thanos.ruler.operator.fullname" -}}
{{- $name := include "thanos.ruler.fullname" . -}}
{{- if gt (len $name) 32 -}}
  {{- printf "%s-%s" ($name | trunc 19 | trimSuffix "-") ($name | sha256sum | trunc 12) -}}
{{- else -}}
  {{- $name -}}
{{- end -}}
{{- end -}}

{{/* Standard metadata labels with the fixed Ruler component label. */}}
{{- define "thanos.ruler.labels" -}}
{{- $labels := include "common.labels.standard" . | fromYaml -}}
{{- set $labels "app.kubernetes.io/component" "ruler" | toYaml -}}
{{- end -}}

{{/* Match the Pods of this release's Ruler. */}}
{{- define "thanos.ruler.selector" -}}
{{- if include "thanos.ruler.operator.enabled" . -}}
app.kubernetes.io/name: thanos-ruler
thanos-ruler: {{ include "thanos.ruler.operator.fullname" . | quote }}
{{- else -}}
  {{- $podLabels := include "common.tplvalues.merge" (dict "values" (list .Values.ruler.podLabels .Values.commonLabels) "context" .) -}}
  {{- include "common.labels.matchLabels" (dict "customLabels" $podLabels "context" .) }}
app.kubernetes.io/component: ruler
{{- end -}}
{{- end -}}

{{/* Match the client Service, not the governing or additional headless Services. */}}
{{- define "thanos.ruler.monitorSelector" -}}
chpock.github.io/ruler-monitor: {{ include "thanos.ruler.fullname" . | quote }}
{{- end -}}

{{- define "thanos.ruler.operator.affinity" -}}
{{- $ruler := .Values.ruler -}}
{{- if $ruler.affinity -}}
  {{- include "common.tplvalues.render" (dict "value" $ruler.affinity "context" .) -}}
{{- else -}}
  {{- $affinity := dict -}}
  {{- $term := dict "topologyKey" "kubernetes.io/hostname" "labelSelector" (dict "matchLabels" (include "thanos.ruler.selector" . | fromYaml)) -}}
  {{- range $field, $preset := dict "podAffinity" $ruler.podAffinityPreset "podAntiAffinity" $ruler.podAntiAffinityPreset -}}
    {{- if eq $preset "hard" -}}
      {{- $_ := set $affinity $field (dict "requiredDuringSchedulingIgnoredDuringExecution" (list $term)) -}}
    {{- else if eq $preset "soft" -}}
      {{- $_ := set $affinity $field (dict "preferredDuringSchedulingIgnoredDuringExecution" (list (dict "weight" 1 "podAffinityTerm" $term))) -}}
    {{- end -}}
  {{- end -}}
  {{- with (include "common.affinities.nodes" $ruler.nodeAffinityPreset | fromYaml) -}}
    {{- $_ := set $affinity "nodeAffinity" . -}}
  {{- end -}}
  {{- toYaml $affinity -}}
{{- end -}}
{{- end -}}

{{- define "thanos.ruler.operator.containers" -}}
{{- $ruler := .context.Values.ruler -}}
{{- $scheme := ternary "HTTPS" "HTTP" (not (empty .webTLS)) -}}
{{- $main := dict "name" "thanos-ruler" -}}
{{- if $ruler.containerSecurityContext.enabled -}}
  {{- $_ := set $main "securityContext" (include "common.compatibility.renderSecurityContext" (dict "secContext" $ruler.containerSecurityContext "context" .context) | fromYaml) -}}
{{- end -}}
{{- $context := .context -}}
{{- with $ruler.extraEnvVars -}}
  {{- $env := include "common.tplvalues.render" (dict "value" . "context" $context) | fromYamlArray -}}
  {{- range $env -}}
    {{- if eq .name "POD_NAME" -}}{{- fail "ruler.extraEnvVars cannot replace the Operator's POD_NAME" -}}{{- end -}}
  {{- end -}}
  {{- /* Kubernetes expands env references in order; the Operator merge puts this patch first. */ -}}
  {{- $podName := dict "name" "POD_NAME" "valueFrom" (dict "fieldRef" (dict "fieldPath" "metadata.name")) -}}
  {{- $_ := set $main "env" (prepend $env $podName) -}}
{{- end -}}
{{- $envFrom := list -}}
{{- with $ruler.extraEnvVarsCM -}}
  {{- $envFrom = append $envFrom (dict "configMapRef" (dict "name" (tpl . $context))) -}}
{{- end -}}
{{- with $ruler.extraEnvVarsSecret -}}
  {{- $envFrom = append $envFrom (dict "secretRef" (dict "name" (tpl . $context))) -}}
{{- end -}}
{{- if $envFrom -}}{{- $_ := set $main "envFrom" $envFrom -}}{{- end -}}
{{- with $ruler.lifecycleHooks -}}
  {{- $_ := set $main "lifecycle" (include "common.tplvalues.render" (dict "value" . "context" $context) | fromYaml) -}}
{{- end -}}
{{- range $kind, $target := dict "liveness" "healthy" "readiness" "ready" "startup" "ready" -}}
  {{- $field := printf "%sProbe" $kind -}}
  {{- $customField := printf "custom%sProbe" (title $kind) -}}
  {{- $custom := index $ruler $customField -}}
  {{- $settings := index $ruler $field -}}
  {{- if $custom -}}
    {{- $probe := include "common.tplvalues.render" (dict "value" $custom "context" $context) | fromYaml -}}
    {{- with $probe.httpGet -}}
      {{- if and (has (toString .port) (list "http" "10902")) (ne (default "HTTP" .scheme) $scheme) -}}
        {{- fail (printf "ruler.%s.httpGet.scheme must be %s when probing the Operator Ruler web listener" $customField $scheme) -}}
      {{- end -}}
    {{- end -}}
    {{- $_ := set $main $field $probe -}}
  {{- else if $settings.enabled -}}
    {{- $probe := include "common.tplvalues.render" (dict "value" (omit $settings "enabled") "context" $context) | fromYaml -}}
    {{- $_ := set $probe "httpGet" (dict "port" "http" "path" (printf "/-/%s" $target) "scheme" $scheme) -}}
    {{- $_ := set $main $field $probe -}}
  {{- end -}}
{{- end -}}
{{- $sidecars := list -}}
{{- with $ruler.sidecars -}}
  {{- $sidecars = include "common.tplvalues.render" (dict "value" . "context" $context) | fromYamlArray -}}
{{- end -}}
{{- range $field, $containers := dict "initContainers" .initContainers "sidecars" $sidecars -}}
  {{- range $containers -}}
    {{- if has .name (list "thanos-ruler" "config-reloader") -}}
      {{- fail (printf "ruler.%s uses reserved Operator container name %s" $field .name) -}}
    {{- end -}}
  {{- end -}}
{{- end -}}
{{- if gt (len $main) 1 -}}{{- $sidecars = prepend $sidecars $main -}}{{- end -}}
{{- toYaml $sidecars -}}
{{- end -}}

{{/*
Return the proper Thanos storegateway fullname
*/}}
{{- define "thanos.storegateway.fullname" -}}
{{- printf "%s-%s" (include "common.names.fullname" .) "storegateway" | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/* Preserve valid client keys; move the purpose into the DNS prefix for longer names. */}}
{{- define "thanos.networkPolicy.clientLabelKey" -}}
{{- $key := printf "%s-client" . -}}
{{- if le (len $key) 63 -}}
  {{- $key -}}
{{- else -}}
  {{- printf "thanos-client.chpock.github.io/%s" . -}}
{{- end -}}
{{- end -}}

{{/*
Return the proper Thanos image name
*/}}
{{- define "thanos.image" -}}
{{- include "common.images.image" ( dict "imageRoot" .Values.image "global" .Values.global ) -}}
{{- end -}}

{{/*
Return the proper init container volume-permissions image name
*/}}
{{- define "thanos.volumePermissions.image" -}}
{{- include "common.images.image" ( dict "imageRoot" .Values.volumePermissions.image "global" .Values.global ) -}}
{{- end -}}

{{/*
Return the proper Docker Image Registry Secret Names
*/}}
{{- define "thanos.imagePullSecrets" -}}
{{- include "common.images.pullSecrets" (dict "images" (list .Values.image .Values.volumePermissions.image) "global" .Values.global) -}}
{{- end -}}

{{/*
Return the Thanos Objstore configuration secret.
*/}}
{{- define "thanos.objstoreSecretName" -}}
{{- if .Values.existingObjstoreSecret -}}
    {{- printf "%s" (tpl .Values.existingObjstoreSecret $) -}}
{{- else -}}
    {{- printf "%s-objstore-secret" (include "common.names.fullname" .) -}}
{{- end -}}
{{- end -}}

{{/*
Return the Thanos Objstore configuration secret key.
*/}}
{{- define "thanos.objstoreSecretKey" -}}
    {{- $defaultKey := "objstore.yml" -}}
    {{- $foundKey := "" -}}
    {{- range .Values.existingObjstoreSecretItems }}
      {{- if and (eq .path $defaultKey) (eq $foundKey "") }}
        {{- $foundKey = .key }}
      {{- end }}
    {{- end }}
    {{- default $defaultKey $foundKey }}
{{- end }}

{{/*
Return true if a secret object should be created
*/}}
{{- define "thanos.createObjstoreSecret" -}}
{{- if and .Values.objstoreConfig (not .Values.existingObjstoreSecret) }}
    {{- true -}}
{{- else -}}
{{- end -}}
{{- end -}}

{{/*
Return the object store config
*/}}
{{- define "thanos.objstoreConfig" -}}
{{- if and .Values.objstoreConfig (not .Values.existingObjstoreSecret) }}
objstore.yml: |-
  {{- include "common.tplvalues.render" (dict "value" .Values.objstoreConfig "context" $) | b64enc | nindent 2 }}
{{- end }}
{{- end -}}

{{/*
Return the storegateway config
*/}}
{{- define "thanos.storegatewayConfigMap" -}}
{{- if .Values.storegateway.config }}
config.yml: |-
  {{- include "common.tplvalues.render" (dict "value" .Values.storegateway.config "context" $) | nindent 2 }}
{{- end }}
{{- if .Values.indexCacheConfig }}
index-cache.yml: |-
  {{- include "common.tplvalues.render" (dict "value" .Values.indexCacheConfig "context" $) | nindent 2 }}
{{- end }}
{{- if .Values.bucketCacheConfig }}
bucket-cache.yml: |-
  {{- include "common.tplvalues.render" (dict "value" .Values.bucketCacheConfig "context" $) | nindent 2 }}
{{- end }}
{{- end -}}

{{/*
Return the ruler config
*/}}
{{- define "thanos.rulerConfigMap" -}}
{{- if and .Values.ruler.config (not .Values.ruler.existingConfigmap) }}
ruler.yml: |-
  {{- include "common.tplvalues.render" (dict "value" .Values.ruler.config "context" $) | nindent 2 }}
{{- end }}
{{- end -}}

{{/*
Return the receive config
*/}}
{{- define "thanos.receiveConfigMap" -}}
hashrings.json: |-
  {{- include "common.tplvalues.render" (dict "value" (include "thanos.receive.config" .) "context" .) | nindent 2 }}
{{- end -}}

{{/*
Return the query config
*/}}
{{- define "thanos.querySDConfigMap" -}}
{{- if and .Values.query.sdConfig (not .Values.query.existingSDConfigmap) }}
servicediscovery.yml: |-
  {{- include "common.tplvalues.render" (dict "value" .Values.query.sdConfig "context" $) | nindent 2 }}
{{- end }}
{{- end -}}

{{/*
Return the query frontend config
*/}}
{{- define "thanos.queryFrontendConfigMap" -}}
{{- if and .Values.queryFrontend.config (not .Values.queryFrontend.existingConfigmap) }}
config.yml: |-
  {{- include "common.tplvalues.render" (dict "value" .Values.queryFrontend.config "context" $) | nindent 2 }}
{{- end }}
{{- end -}}

{{/*
Return the Thanos HTTPS and basic auth configuration secret.
*/}}
{{- define "thanos.httpConfigEnabled" -}}
{{- if or .Values.existingHttpConfigSecret .Values.https.enabled .Values.auth.basicAuthUsers .Values.httpConfig }}
    {{- true -}}
{{- end -}}
{{- end -}}

{{/* Return the Ruler's automatic HTTP Query endpoint only for the chart's default HTTP listener. */}}
{{- define "thanos.ruler.queryDiscovery.endpoint" -}}
{{- if and .Values.query.enabled .Values.ruler.dnsDiscovery.enabled (not (include "thanos.httpConfigEnabled" .)) -}}
{{- printf "dnssrv+_http._tcp.%s.%s.svc.%s" (include "thanos.query.fullname" .) (include "common.names.namespace" .) .Values.clusterDomain -}}
{{- end -}}
{{- end -}}

{{/* Validate the declared evaluation endpoints without changing the values passed to Thanos. */}}
{{- define "thanos.ruler.validateQueries" -}}
{{- if not (or (kindIs "invalid" .queries) (kindIs "slice" .queries)) -}}
    {{- fail "ruler.queries must be a list of endpoint strings" -}}
{{- end -}}
{{- $seen := dict -}}
{{- range $index, $address := .queries -}}
    {{- if not (kindIs "string" $address) -}}
        {{- fail (printf "ruler.queries[%d] must be an endpoint string" $index) -}}
    {{- end -}}
    {{- if not $.typesOnly -}}
        {{- if not (trim $address) -}}
            {{- fail (printf "ruler.queries[%d] must not be blank" $index) -}}
        {{- end -}}
        {{- if eq $address $.discovered -}}
            {{- fail (printf "ruler.queries[%d] duplicates the automatic Query endpoint; remove the entry or set ruler.dnsDiscovery.enabled=false" $index) -}}
        {{- end -}}
        {{- if hasKey $seen $address -}}
            {{- fail (printf "ruler.queries[%d] duplicates ruler.queries[%d]" $index (get $seen $address)) -}}
        {{- end -}}
        {{- $_ := set $seen $address $index -}}
    {{- end -}}
{{- end -}}
{{- end -}}

{{/*
Return the Thanos HTTPS and basic auth configuration secret.
*/}}
{{- define "thanos.httpCertsSecretName" -}}
{{- if .Values.https.existingSecret -}}
    {{- printf "%s" (tpl .Values.https.existingSecret $) -}}
{{- else -}}
    {{- printf "%s-http-certs-secret" (include "common.names.fullname" .) -}}
{{- end -}}
{{- end -}}

{{/*
Return the Thanos HTTPS and basic auth configuration secret.
*/}}
{{- define "thanos.httpConfigSecretName" -}}
{{- if .Values.existingHttpConfigSecret -}}
    {{- printf "%s" (tpl .Values.existingHttpConfigSecret $) -}}
{{- else -}}
    {{- printf "%s-http-config-secret" (include "common.names.fullname" .) -}}
{{- end -}}
{{- end -}}

{{/*
Return true if a secret object should be created
*/}}
{{- define "thanos.createHttpConfigSecret" -}}
{{- if and (not .Values.existingHttpConfigSecret) (or .Values.https.enabled .Values.auth.basicAuthUsers .Values.httpConfig) }}
    {{- true -}}
{{- else -}}
{{- end -}}
{{- end -}}

{{/*
Return the Thanos Query Service Discovery configuration configmap.
*/}}
{{- define "thanos.query.SDConfigmapName" -}}
{{- if .Values.query.existingSDConfigmap -}}
    {{- printf "%s" (tpl .Values.query.existingSDConfigmap $) -}}
{{- else -}}
    {{- printf "%s-query-sd" (include "common.names.fullname" .) -}}
{{- end -}}
{{- end -}}

{{/*
Return true if a configmap object should be created
*/}}
{{- define "thanos.query.createSDConfigmap" -}}
{{- if and .Values.query.sdConfig (not .Values.query.existingSDConfigmap) }}
    {{- true -}}
{{- else -}}
{{- end -}}
{{- end -}}

{{/*
Return the Thanos Ruler configuration configmap.
*/}}
{{- define "thanos.ruler.configmapName" -}}
{{- if .Values.ruler.existingConfigmap -}}
    {{- printf "%s" (tpl .Values.ruler.existingConfigmap $) -}}
{{- else -}}
    {{- printf "%s-ruler" (include "common.names.fullname" .) -}}
{{- end -}}
{{- end -}}

{{/*
Return the alert source URL used by Thanos Query and Ruler, if available.
*/}}
{{- define "thanos.ruler.queryURL" -}}
{{- $routeHost := "" -}}
{{- if and .Values.queryFrontend.enabled .Values.queryFrontend.httpRoute.enabled -}}
    {{- $templateSeen := false -}}
    {{- range .Values.queryFrontend.httpRoute.hostnames -}}
        {{- if and (not $routeHost) (not $templateSeen) -}}
            {{- /* The route applies tpl to the whole list, so a template can remove later literal entries. */ -}}
            {{- if contains "{{" . -}}
                {{- $templateSeen = true -}}
            {{- else if and . (not (hasPrefix "*." .)) -}}
                {{- $routeHost = . -}}
            {{- end -}}
        {{- end -}}
    {{- end -}}
{{- end -}}
{{- if $routeHost -}}
    {{- printf "https://%s" $routeHost -}}
{{- else if and .Values.queryFrontend.enabled .Values.queryFrontend.ingress.enabled .Values.queryFrontend.ingress.hostname .Values.queryFrontend.ingress.overrideAlertQueryURL -}}
    {{- printf "%s://%s" (ternary "https" "http" .Values.queryFrontend.ingress.tls) (tpl .Values.queryFrontend.ingress.hostname .) -}}
{{- else if .Values.ruler.queryURL -}}
    {{- printf "%s" (tpl .Values.ruler.queryURL $) -}}
{{- else if and .Values.query.enabled (not (or .Values.query.args .Values.httpConfig .Values.existingHttpConfigSecret)) -}}
    {{- $scheme := ternary "https" "http" (not (empty .Values.https.enabled)) -}}
    {{- printf "%s://%s.%s.svc.%s:%d" $scheme (include "thanos.query.fullname" .) (include "common.names.namespace" .) .Values.clusterDomain (int .Values.query.service.ports.http) -}}
{{- end -}}
{{- end -}}

{{/*
Return true if a configmap object should be created
*/}}
{{- define "thanos.ruler.createConfigmap" -}}
{{- if and .Values.ruler.config (not .Values.ruler.existingConfigmap) }}
    {{- true -}}
{{- else -}}
{{- end -}}
{{- end -}}

{{/*
Return the Thanos storegateway configuration configmap.
*/}}
{{- define "thanos.storegateway.configmapName" -}}
{{- if .Values.storegateway.existingConfigmap -}}
    {{- printf "%s" (tpl .Values.storegateway.existingConfigmap $) -}}
{{- else -}}
    {{- printf "%s-storegateway" (include "common.names.fullname" .) -}}
{{- end -}}
{{- end -}}

{{/*
Return the Thanos Query Frontend configuration configmap.
*/}}
{{- define "thanos.queryFrontend.configmapName" -}}
{{- if .Values.queryFrontend.existingConfigmap -}}
    {{- printf "%s" (tpl .Values.queryFrontend.existingConfigmap $) -}}
{{- else -}}
    {{- printf "%s-query-frontend" (include "common.names.fullname" .) -}}
{{- end -}}
{{- end -}}

{{/*
Return true if a configmap object should be created
*/}}
{{- define "thanos.queryFrontend.createConfigmap" -}}
{{- if and .Values.queryFrontend.config (not .Values.queryFrontend.existingConfigmap) }}
    {{- true -}}
{{- else -}}
{{- end -}}
{{- end -}}

{{/*
Return true if a configmap object should be created
*/}}
{{- define "thanos.storegateway.createConfigmap" -}}
{{- if and (or .Values.storegateway.config .Values.indexCacheConfig .Values.bucketCacheConfig) (not .Values.storegateway.existingConfigmap) }}
    {{- true -}}
{{- else -}}
{{- end -}}
{{- end -}}

{{/*
Create the name of the service account to use (bucketweb)
*/}}
{{- define "thanos.bucketweb.serviceAccountName" -}}
{{- if .Values.bucketweb.serviceAccount.create -}}
    {{ default (include "thanos.bucketweb.fullname" .) .Values.bucketweb.serviceAccount.name }}
{{- else -}}
    {{ default "default" .Values.bucketweb.serviceAccount.name }}
{{- end -}}
{{- end -}}

{{/*
Create the name of the service account to use (compactor)
*/}}
{{- define "thanos.compactor.serviceAccountName" -}}
{{- if .Values.compactor.serviceAccount.create -}}
    {{ default (include "thanos.compactor.fullname" .) .Values.compactor.serviceAccount.name }}
{{- else -}}
    {{ default "default" .Values.compactor.serviceAccount.name }}
{{- end -}}
{{- end -}}

{{/*
Create the name of the service account to use (query)
*/}}
{{- define "thanos.query.serviceAccountName" -}}
{{- if .Values.query.serviceAccount.create -}}
    {{ default (include "thanos.query.fullname" .) .Values.query.serviceAccount.name }}
{{- else -}}
    {{ default "default" .Values.query.serviceAccount.name }}
{{- end -}}
{{- end -}}

{{/*
Create the name of the service account to use (queryFrontend)
*/}}
{{- define "thanos.query-frontend.serviceAccountName" -}}
{{- if .Values.queryFrontend.serviceAccount.create -}}
    {{ default (include "thanos.query-frontend.fullname" .) .Values.queryFrontend.serviceAccount.name }}
{{- else -}}
    {{ default "default" .Values.queryFrontend.serviceAccount.name }}
{{- end -}}
{{- end -}}

{{/*
Create the name of the service account to use (receive)
*/}}
{{- define "thanos.receive.serviceAccountName" -}}
{{- if .Values.receive.serviceAccount.create -}}
    {{ default (include "thanos.receive.fullname" .) .Values.receive.serviceAccount.name }}
{{- else -}}
    {{ default "default" .Values.receive.serviceAccount.name }}
{{- end -}}
{{- end -}}

{{/*
Create the name of the service account to use (receiveDistributor)
*/}}
{{- define "thanos.receive-distributor.serviceAccountName" -}}
{{- if .Values.receiveDistributor.serviceAccount.create -}}
    {{ default (include "thanos.receive-distributor.fullname" .) .Values.receiveDistributor.serviceAccount.name }}
{{- else -}}
    {{ default "default" .Values.receiveDistributor.serviceAccount.name }}
{{- end -}}
{{- end -}}

{{/*
Create the name of the service account to use (ruler)
*/}}
{{- define "thanos.ruler.serviceAccountName" -}}
{{- if .Values.ruler.serviceAccount.create -}}
    {{ default (include "thanos.ruler.fullname" .) .Values.ruler.serviceAccount.name }}
{{- else -}}
    {{ default "default" .Values.ruler.serviceAccount.name }}
{{- end -}}
{{- end -}}

{{/*
Create the name of the service account to use (storegateway)
*/}}
{{- define "thanos.storegateway.serviceAccountName" -}}
{{- if .Values.storegateway.serviceAccount.create -}}
    {{ default (include "thanos.storegateway.fullname" .) .Values.storegateway.serviceAccount.name }}
{{- else -}}
    {{ default "default" .Values.storegateway.serviceAccount.name }}
{{- end -}}
{{- end -}}

{{/*
Return the Thanos Compactor pvc name
*/}}
{{- define "thanos.compactor.pvcName" -}}
{{- if .Values.compactor.persistence.existingClaim -}}
    {{- printf "%s" (tpl .Values.compactor.persistence.existingClaim $) -}}
{{- else -}}
    {{- printf "%s-compactor" (include "common.names.fullname" .) -}}
{{- end -}}
{{- end -}}

{{/*
Check if there are rolling tags in the images
*/}}
{{- define "thanos.checkRollingTags" -}}
{{- include "common.warnings.rollingTag" .Values.image -}}
{{- include "common.warnings.rollingTag" .Values.volumePermissions.image -}}
{{- end -}}

{{/*
Compile all warnings into a single message, and call fail.
*/}}
{{- define "thanos.validateValues" -}}
{{- $messages := list -}}
{{- $messages := append $messages (include "thanos.validateValues.objstore" .) -}}
{{- $messages := append $messages (include "thanos.validateValues.ruler.alertmanagers" .) -}}
{{- $messages := append $messages (include "thanos.validateValues.ruler.config" .) -}}
{{- $messages := append $messages (include "thanos.validateValues.ruler.queryDiscovery" .) -}}
{{- $messages := append $messages (include "thanos.validateValues.ruler.remoteWriteToReceive" .) -}}
{{- $messages := append $messages (include "thanos.validateValues.sharded.service" .) -}}
{{- $messages := append $messages (include "thanos.validateValues.receive" .) -}}
{{- $messages := without $messages "" -}}
{{- $message := join "\n" $messages -}}

{{- if $message -}}
{{-   printf "\nVALUES VALIDATION:\n%s" $message | fail -}}
{{- end -}}
{{- end -}}

{{/* Validate values of Thanos - Objstore configuration */}}
{{- define "thanos.validateValues.objstore" -}}
{{- if and (or .Values.bucketweb.enabled .Values.compactor.enabled .Values.storegateway.enabled (include "thanos.ruler.usesObjstore" .)) (not (include "thanos.createObjstoreSecret" .)) (not .Values.existingObjstoreSecret) -}}
thanos: objstore configuration
    Bucket Web, Compactor, Store Gateway, file-based Ruler and Operator Ruler without remote write require object storage.
    There are two alternatives to provide it:
      1) Provide it using the 'objstoreConfig' parameter
      2) Provide it using an existing Secret and using the 'existingObjstoreSecret' parameter
{{- end -}}

{{- end -}}
{{/* Validate values of Thanos - Objstore configuration */}}
{{- define "thanos.validateValues.receive" -}}
{{- if and .Values.receive.enabled .Values.receive.autoscaling.enabled (eq .Values.receive.mode "standalone") -}}
thanos: receive configuration
    Thanos receive component cannot be enabled with autoscaling and standalone mode at the same time or the receive hashring will not be properly configured.
    To achieve autoscaling,
    1) Set the 'receive.mode' to 'dual-mode' (see ref: https://github.com/thanos-io/thanos/blob/release-0.22/docs/proposals-accepted/202012-receive-split.md)
    2) Set the 'receive.existingConfigMap' the same as here https://github.com/observatorium/thanos-receive-controller/blob/7140e9476289b57b815692c3ec2dfd95b5fb4b6b/examples/manifests/deployment.yaml#L29
    3) Set the 'receive.statefulsetLabels' to:
        controller.receive.thanos.io: thanos-receive-controller
        controller.receive.thanos.io/hashring: default (same as https://github.com/observatorium/thanos-receive-controller/blob/7140e9476289b57b815692c3ec2dfd95b5fb4b6b/examples/manifests/configmap.yaml#L6)
    4) Deploy Thanos Receive Controller as shown here: https://github.com/observatorium/thanos-receive-controller/tree/main/examples/manifests (remember to adjust the namespace according to your environment)
{{- end -}}
{{- end -}}

{{/* Validate values of Thanos - Ruler Alertmanager(s) */}}
{{- define "thanos.validateValues.ruler.alertmanagers" -}}
{{/* Check the emptiness of the values */}}
{{- if and .Values.ruler.enabled ( and (empty .Values.ruler.alertmanagers) (empty .Values.ruler.alertmanagersConfig)) -}}
thanos: ruler alertmanagers
    When enabling Ruler component, you must provide either alermanagers URL(s) or an alertmanagers configuration.
    See https://github.com/thanos-io/thanos/blob/ef94b7e6468d94e2c47943ebf5fc6db24c48d867/docs/components/rule.md#flags and https://github.com/thanos-io/thanos/blob/ef94b7e6468d94e2c47943ebf5fc6db24c48d867/docs/components/rule.md#Configuration for more information.
{{- end -}}
{{/* Check that the values are defined in a mutually exclusive manner */}}
{{- if and .Values.ruler.enabled .Values.ruler.alertmanagers .Values.ruler.alertmanagersConfig -}}
thanos: ruler alertmanagers
    Only one of the following can be used at one time:
        * .Values.ruler.alertmanagers
        * .Values.ruler.alertmanagersConfig
    Otherwise, the configurations will collide and Thanos will error out. Please consolidate your configuration
    into one of the above options.
{{- end -}}
{{- end -}}

{{/* Validate values of Thanos - Ruler configuration */}}
{{- define "thanos.validateValues.ruler.config" -}}
{{- if and (include "thanos.ruler.native.enabled" .) (not (include "thanos.ruler.createConfigmap" .)) (not .Values.ruler.existingConfigmap) -}}
thanos: ruler configuration
    When enabling Ruler component, you must provide a valid configuration.
    There are two alternatives to provide it:
      1) Provide it using the 'ruler.config' parameter
      2) Provide it using an existing Configmap and using the 'ruler.existingConfigmap' parameter
{{- end -}}
{{- end -}}

{{/* Diagnose the native setup only when the chart would previously have added a Query endpoint. */}}
{{- define "thanos.validateValues.ruler.queryDiscovery" -}}
{{- $ruler := .Values.ruler -}}
{{- if and (include "thanos.ruler.native.enabled" .) .Values.query.enabled $ruler.dnsDiscovery.enabled
  (not (include "thanos.ruler.queryDiscovery.endpoint" .))
  (not (or $ruler.queries $ruler.extraFlags $ruler.command $ruler.args)) -}}
thanos: ruler Query configuration
    The chart does not use automatic Query discovery with custom HTTP server configuration.
    Set ruler.queries or configure the Query client with ruler.extraFlags (for example, --query.config-file and its required file mounts).
{{- end -}}
{{- end -}}

{{/* Check the prerequisites even if the active Ruler backend is file-based. */}}
{{- define "thanos.validateValues.ruler.remoteWriteToReceive" -}}
{{- if .Values.ruler.enabled -}}
{{- $enabled := (default dict .Values.ruler.operator).remoteWriteToReceive -}}
{{- $receive := .Values.receive -}}
{{- if and (ne $enabled nil) (not (kindIs "bool" $enabled)) -}}
thanos: ruler.operator.remoteWriteToReceive must be a boolean
{{- else if $enabled -}}
  {{- if not (include "thanos.ruler.operator.enabled" .) -}}
thanos: ruler.operator.remoteWriteToReceive requires ruler.operator.enabled=true
  {{- else if or (not $receive.enabled) (ne $receive.mode "standalone") -}}
thanos: ruler.operator.remoteWriteToReceive requires receive.enabled=true and receive.mode=standalone
  {{- else if or $receive.command $receive.args -}}
thanos: ruler.operator.remoteWriteToReceive requires the default Receive command and arguments; clear receive.command and receive.args or use ruler.operator.spec.remoteWrite
  {{- else if and (eq $receive.service.type "ClusterIP") (eq $receive.service.clusterIP "None") -}}
thanos: ruler.operator.remoteWriteToReceive does not support a headless main Receive Service; use ruler.operator.spec.remoteWrite
  {{- else if $receive.service.labelSelectorsOverride -}}
thanos: ruler.operator.remoteWriteToReceive requires the chart-managed Receive Service selector; clear receive.service.labelSelectorsOverride or use ruler.operator.spec.remoteWrite
  {{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/* Validate values of Thanos - Ruler settings incompatible with Operator mode */}}
{{- define "thanos.ruler.operator.validateNativeSettings" -}}
{{- $ruler := .Values.ruler -}}
{{- $rollingUpdate := (default dict $ruler.updateStrategy).rollingUpdate | default dict -}}
{{- $unsupported := dict
  "config" $ruler.config "existingConfigmap" $ruler.existingConfigmap
  "autoscaling.enabled" $ruler.autoscaling.enabled "externalAutoscaler" $ruler.externalAutoscaler
  "command" $ruler.command "args" $ruler.args "extraFlags" $ruler.extraFlags "dataPath" $ruler.dataPath
  "persistence.existingClaim" (and $ruler.persistence.enabled $ruler.persistence.existingClaim)
  "persistentVolumeClaimRetentionPolicy.enabled" (and $ruler.persistence.enabled $ruler.persistentVolumeClaimRetentionPolicy.enabled)
  "updateStrategy.rollingUpdate.partition" $rollingUpdate.partition
-}}
{{- range $key, $value := $unsupported -}}
  {{- if $value -}}
    {{- fail (printf "ruler.%s is not supported with ruler.operator.enabled; see the supported settings in values.yaml" $key) -}}
  {{- end -}}
{{- end -}}
{{- if and .Values.volumePermissions.enabled $ruler.persistence.enabled -}}
  {{- fail "volumePermissions.enabled is not supported with ruler.operator.enabled; Operator manages the Ruler data mount" -}}
{{- end -}}
{{- /* Helm exposes the coalesced values, not whether an unchanged default was set explicitly. */ -}}
{{- range $key, $pair := dict
  "ruleFile" (list $ruler.ruleFile "/conf/rules/*.yml") "replicaLabel" (list $ruler.replicaLabel "replica")
  "revisionHistoryLimit" (list $ruler.revisionHistoryLimit 10)
  "containerPorts.http" (list $ruler.containerPorts.http 10902) "containerPorts.grpc" (list $ruler.containerPorts.grpc 10901)
-}}
  {{- if ne (toString (first $pair)) (toString (last $pair)) -}}
    {{- fail (printf "ruler.%s cannot be customized with ruler.operator.enabled; the Operator owns it" $key) -}}
  {{- end -}}
{{- end -}}
{{- end -}}

{{/* Validate the literal Operator-only fields before applying defaults. */}}
{{- define "thanos.ruler.operator.validateSpecFields" -}}
{{- if and (ne . nil) (not (kindIs "map" .)) -}}
  {{- fail "ruler.operator.spec must be a mapping" -}}
{{- end -}}
{{- $allowed := list "ruleSelector" "ruleNamespaceSelector" "labels" "remoteWrite" "queryConfig" "web" "grpcServerTlsConfig"
  "externalPrefix" "routePrefix" "serviceName" "version" -}}
{{- range $field, $value := . -}}
  {{- if not (has $field $allowed) -}}
    {{- fail (printf "ruler.operator.spec.%s is not supported; see ruler.operator.spec in values.yaml" $field) -}}
  {{- end -}}
  {{- if and (eq $field "remoteWrite") (ne $value nil) (not (kindIs "slice" $value)) -}}
    {{- fail "ruler.operator.spec.remoteWrite must be a list or null" -}}
  {{- end -}}
{{- end -}}
{{- end -}}

{{/* Validate the external labels before adding them beside the chart's ruler_cluster. */}}
{{- define "thanos.ruler.operator.validateExternalLabels" -}}
{{- if not (kindIs "invalid" .) -}}
  {{- if not (kindIs "map" .) -}}
    {{- fail "ruler.operator.spec.labels must be a mapping" -}}
  {{- end -}}
  {{- range $name, $value := . -}}
    {{- if or (not (regexMatch `^[A-Za-z_][A-Za-z0-9_]*$` $name)) (hasPrefix "__" $name) -}}
      {{- fail (printf "ruler.operator.spec.labels key %q must be a Prometheus label name matching [A-Za-z_][A-Za-z0-9_]* without the reserved __ prefix" $name) -}}
    {{- end -}}
    {{- if eq $name "ruler_cluster" -}}
      {{- fail "ruler.operator.spec.labels.ruler_cluster is chart-managed; set ruler.clusterName instead" -}}
    {{- end -}}
    {{- if eq $name "thanos_ruler_replica" -}}
      {{- fail "ruler.operator.spec.labels.thanos_ruler_replica is reserved by Prometheus Operator" -}}
    {{- end -}}
    {{- if or (not (kindIs "string" $value)) (empty $value) -}}
      {{- fail (printf "ruler.operator.spec.labels.%s must be a nonempty string" $name) -}}
    {{- end -}}
    {{- /* The Operator quotes values without escaping them for Thanos, and Kubernetes expands Pod arguments. */ -}}
    {{- if or (regexMatch `[[:cntrl:]"\\]` $value) (contains "$(" $value) (contains "$$" $value) -}}
      {{- fail (printf "ruler.operator.spec.labels.%s cannot be passed literally: avoid double quotes, backslashes, ASCII control characters, $( and $$" $name) -}}
    {{- end -}}
  {{- end -}}
{{- end -}}
{{- end -}}

{{/* Validate the optional Operator web settings before reading their nested fields. */}}
{{- define "thanos.ruler.operator.validateWebTypes" -}}
{{- if kindIs "map" . -}}
  {{- if not (or (kindIs "invalid" .tlsConfig) (kindIs "map" .tlsConfig)) -}}
    {{- fail "ruler.operator.spec.web.tlsConfig must be a mapping" -}}
  {{- end -}}
{{- else if not (kindIs "invalid" .) -}}
  {{- fail "ruler.operator.spec.web must be a mapping" -}}
{{- end -}}
{{- end -}}

{{/* Validate Operator settings against shared values and the selected Thanos version. */}}
{{- define "thanos.ruler.operator.validateSettings" -}}
{{- $values := .context.Values -}}
{{- $ruler := $values.ruler -}}
{{- $webTLS := .webTLS -}}
{{- $version := .version -}}
{{- if and .remoteWrite (lt ($version.Compare (semver "0.24.0")) 0) -}}
  {{- $field := ternary "ruler.operator.remoteWriteToReceive" "ruler.operator.spec.remoteWrite" .generatedRemoteWrite -}}
  {{- fail (printf "%s requires Thanos >= 0.24.0" $field) -}}
{{- end -}}
{{- if and (not $ruler.automountServiceAccountToken) (or (not $ruler.serviceAccount.create) $ruler.serviceAccount.automountServiceAccountToken) -}}
  {{- fail "ruler.automountServiceAccountToken=false cannot be enforced on Operator Pods; disable token automount on the chart-managed ruler.serviceAccount instead" -}}
{{- end -}}
{{- if or $values.httpConfig $values.existingHttpConfigSecret $values.auth.basicAuthUsers -}}
  {{- fail "httpConfig, existingHttpConfigSecret and auth.basicAuthUsers cannot be carried over to the Operator Ruler web server" -}}
{{- end -}}
{{- if and $values.https.enabled (not $webTLS) -}}
  {{- fail "https.enabled requires ruler.operator.spec.web.tlsConfig for the Operator Ruler; the chart HTTP configuration does not configure that server" -}}
{{- end -}}
{{- if and $webTLS (lt ($version.Compare (semver "0.21.0")) 0) -}}
  {{- fail "ruler.operator.spec.web.tlsConfig requires Thanos >= 0.21.0" -}}
{{- end -}}
{{- /* Exporter-toolkit accepts RequireClientCert as a legacy alias of RequireAnyClientCert. */ -}}
{{- $requiresClientCert := list "RequireAnyClientCert" "RequireClientCert" "RequireAndVerifyClientCert" -}}
{{- if and $webTLS (has $webTLS.clientAuthType $requiresClientCert) -}}
  {{- fail "ruler.operator.spec.web.tlsConfig.clientAuthType must not require a client certificate: the Operator's config-reloader does not send one" -}}
{{- end -}}
{{- if and $values.https.enabled $values.https.clientAuthType (ne $webTLS.clientAuthType $values.https.clientAuthType) -}}
  {{- fail "https.clientAuthType requires the same ruler.operator.spec.web.tlsConfig.clientAuthType setting" -}}
{{- end -}}
{{- $tls := .grpcTLS -}}
{{- if ne $tls nil -}}
  {{- if not (and (kindIs "map" $tls) (kindIs "string" $tls.certFile) (trim $tls.certFile) (kindIs "string" $tls.keyFile) (trim $tls.keyFile)) -}}
    {{- fail "ruler.operator.spec.grpcServerTlsConfig requires certFile and keyFile mounted in the Ruler container" -}}
  {{- end -}}
  {{- range $field := keys $tls | sortAlpha -}}
    {{- if not (has $field (list "caFile" "certFile" "keyFile" "minVersion" "cipherSuites" "curves")) -}}
      {{- fail (printf "ruler.operator.spec.grpcServerTlsConfig.%s is not supported by the Operator" $field) -}}
    {{- end -}}
  {{- end -}}
  {{- if and $tls.minVersion (lt ($version.Compare (semver "0.37.0")) 0) -}}
    {{- fail "ruler.operator.spec.grpcServerTlsConfig.minVersion requires Thanos >= 0.37.0" -}}
  {{- end -}}
  {{- if and (or $tls.cipherSuites $tls.curves) (lt ($version.Compare (semver "0.42.0")) 0) -}}
    {{- fail "ruler.operator.spec.grpcServerTlsConfig cipherSuites and curves require Thanos >= 0.42.0" -}}
  {{- end -}}
{{- end -}}
{{- end -}}

{{/* Verify the already rendered Operator client Service selector. */}}
{{- define "thanos.ruler.operator.validateServiceSelector" -}}
{{- $name := get (fromYaml .selector) "thanos-ruler" -}}
{{- if not (and (kindIs "string" $name) (eq $name .name)) -}}
  {{- fail (printf "ruler.service.labelSelectorsOverride must include thanos-ruler: %s in Operator mode" .name) -}}
{{- end -}}
{{- end -}}

{{/* Validate values of Thanos - number of sharded service properties */}}
{{- define "thanos.validateValues.sharded.service" -}}
{{- if and .Values.storegateway.sharded.enabled (not (empty .Values.storegateway.sharded.service.clusterIPs) ) -}}
{{- if eq "false" (include "thanos.validateValues.storegateway.sharded.length" (dict "property" $.Values.storegateway.sharded.service.clusterIPs "context" $) ) }}
thanos: storegateway.sharded.service.clusterIPs
    The number of shards does not match the number of ClusterIPs $.Values.storegateway.sharded.service.clusterIPs
{{- end -}}
{{- end -}}
{{- if and .Values.storegateway.sharded.enabled (not (empty .Values.storegateway.sharded.service.loadBalancerIPs) ) -}}
{{- if eq "false" (include "thanos.validateValues.storegateway.sharded.length" (dict "property" $.Values.storegateway.sharded.service.loadBalancerIPs "context" $) ) }}
thanos: storegateway.sharded.service.loadBalancerIPs
    The number of shards does not match the number of loadBalancerIPs $.Values.storegateway.sharded.service.loadBalancerIPs
{{- end -}}
{{- end -}}
{{- if and .Values.storegateway.sharded.enabled (not (empty .Values.storegateway.sharded.service.http.nodePorts) ) -}}
{{- if eq "false" (include "thanos.validateValues.storegateway.sharded.length" (dict "property" $.Values.storegateway.sharded.service.http.nodePorts "context" $) ) }}
thanos: storegateway.sharded.service.http.nodePorts
    The number of shards does not match the number of http.nodePorts $.Values.storegateway.sharded.service.http.nodePorts
{{- end -}}
{{- end -}}
{{- if and .Values.storegateway.sharded.enabled (not (empty .Values.storegateway.sharded.service.grpc.nodePorts) ) -}}
{{- if eq "false" (include "thanos.validateValues.storegateway.sharded.length" (dict "property" $.Values.storegateway.sharded.service.grpc.nodePorts "context" $) ) }}
thanos: storegateway.sharded.service.grpc.nodePorts
    The number of shards does not match the number of grpc.nodePorts $.Values.storegateway.sharded.service.grpc.nodePorts
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "thanos.validateValues.storegateway.sharded.length" -}}
{{/* Get number of shards */}}
{{- $shards := int 0 }}
{{- $hashShards := int 1 }}
{{- $timeShards := int 1 }}
{{- if .context.Values.storegateway.sharded.hashPartitioning.shards }}
  {{- $hashShards = int .context.Values.storegateway.sharded.hashPartitioning.shards }}
{{- end }}
{{- if not (empty .context.Values.storegateway.sharded.timePartitioning) }}
  {{- $timeShards = len .context.Values.storegateway.sharded.timePartitioning }}
{{- end }}
{{- $shards = mul $hashShards $timeShards }}
{{- $propertyLength := (len .property) -}}
{{/* Validate property */}}
{{- if ne $shards $propertyLength -}}
false
{{- end }}
{{- end }}

{{/*
Return true if a hashring configmap object should be created
*/}}
{{- define "thanos.receive.createConfigmap" -}}
{{- if and .Values.receive.enabled (not .Values.receive.existingConfigmap) }}
    {{- true -}}
{{- else -}}
{{- end -}}
{{- end -}}

{{/*
Return the Thanos receive hashring configuration configmap.
*/}}
{{- define "thanos.receive.configmapName" -}}
{{- if .Values.receive.existingConfigmap -}}
    {{- printf "%s" (tpl .Values.receive.existingConfigmap $) -}}
{{- else -}}
    {{- printf "%s-receive" (include "common.names.fullname" .) -}}
{{- end -}}
{{- end -}}

{{/* Return the proper pod fqdn of the replica.
Usage:
{{ include "thanos.receive.podFqdn" (dict "root" . "extra" $suffix ) }}
*/}}
{{- define "thanos.receive.podFqdn" -}}
{{- printf "%s-receive-%d.%s-receive-headless.%s.svc.%s" (include "common.names.fullname" .root ) .extra (include "common.names.fullname" .root ) (include "common.names.namespace" .root) .root.Values.clusterDomain -}}
{{- end -}}

{{/* Returns a proper configuration when no config is specified
Usage:
{{ include "thanos.receive.config" . }}
*/}}
{{- define "thanos.receive.config" -}}
{{- if not .Values.receive.existingConfigmap }}
{{- if not .Values.receive.config -}}
{{- $endpoints_list := list -}}
{{- $grpc_port := int .Values.receive.containerPorts.grpc -}}
{{- $capnproto_port := int .Values.receive.containerPorts.capnproto -}}
{{- if .Values.receive.service.additionalHeadless -}}
{{- $count := int .Values.receive.replicaCount -}}
{{- $root := . -}}
{{- range $i := until $count -}}
  {{- $podFqdn := (include "thanos.receive.podFqdn" (dict "root" $root "extra" $i)) -}}
  {{- $endpoint := dict "address" (printf "%s:%d" $podFqdn $grpc_port) "capnproto_address" (printf "%s:%d" $podFqdn $capnproto_port) -}}
  {{- $endpoints_list = append $endpoints_list $endpoint -}}
{{- end -}}
{{- else -}}
{{- $endpoint := dict "address" (printf "127.0.0.1:%d" $grpc_port) "capnproto_address" (printf "127.0.0.1:%d" $capnproto_port) -}}
{{- $endpoints_list = append $endpoints_list $endpoint -}}
{{- end -}}
{{- $config := list (dict "endpoints" $endpoints_list) -}}
{{- $config | toPrettyJson -}}
{{- else -}}
{{- if (typeIs "string" .Values.receive.config) }}
{{- .Values.receive.config -}}
{{- else -}}
{{- .Values.receive.config | toPrettyJson -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
Labels to use on serviceMonitor.spec.selector and svc.metadata.labels
*/}}
{{- define "thanos.servicemonitor.matchLabels" -}}
{{- if and .Values.metrics.enabled .Values.metrics.serviceMonitor.enabled -}}
prometheus-operator/monitor: 'true'
{{- end }}
{{- end }}

{{/*
Labels to use on serviceMonitor.spec.selector
*/}}
{{- define "thanos.servicemonitor.selector" -}}
{{- include "thanos.servicemonitor.matchLabels" $ }}
{{ if .Values.metrics.serviceMonitor.selector -}}
{{- include "common.tplvalues.render" (dict "value" .Values.metrics.serviceMonitor.selector "context" $)}}
{{- end -}}
{{- end -}}
