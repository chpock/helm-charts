# Operator-managed Thanos Ruler

Use Prometheus Operator when you want Thanos Ruler to discover `PrometheusRule` objects and reload the rules when those objects change.
The Thanos chart keeps the Ruler and its client Service in the same release as Query.
You do not need to define a `ThanosRuler` resource yourself or install the Ruler as part of a different Helm release.

## Enable the backend

Install Prometheus Operator and the `ThanosRuler` and `PrometheusRule` CRDs before installing the chart with this backend.
The Operator must watch the Ruler's namespace and the namespaces that contain its rules.
The chart does not install the Operator or its CRDs.
The mapping in this guide was checked against Prometheus Operator v0.93.1 and Thanos v0.39.2.
Use a CRD and Operator that support the fields you enable.
Helm `3.8.0` cannot render this backend. Use a recent Helm version, such as `3.18.6` or `4.3.2`, which were both tested.

| `ruler.enabled` | `ruler.operator.enabled` | Result |
| --- | --- | --- |
| `false` | Either | No Ruler workload |
| `true` | `false` (default) | Helm manages the StatefulSet; Ruler reads rule files |
| `true` | `true` | Helm manages a `ThanosRuler` resource; the Operator manages the StatefulSet, governing Service and rule files |

This values file runs a Ruler with one recording rule and uses the chart's Query Service.
Both backends require Alertmanager settings in the chart values. This example does not configure remote write, so it also needs object storage.
For this example, create a Secret named `thanos-objstore` in the release namespace with the object storage configuration in the `objstore.yml` key.
Set `ruler.alertmanagers` to the URL of your Alertmanager Service.

```yaml
existingObjstoreSecret: thanos-objstore
ruler:
  enabled: true
  alertmanagers:
    - http://alertmanager.monitoring.svc.cluster.local:9093
  operator:
    enabled: true
    spec:
      ruleSelector:
        matchLabels:
          rules.example.com/evaluator: thanos
metrics:
  enabled: true
  prometheusRule:
    enabled: true
    additionalLabels:
      rules.example.com/evaluator: thanos
    groups:
      - name: example
        rules:
          - record: example:ruler_eval
            expr: vector(1)
```

Save it as `ruler-values.yaml` and render with `helm template monitoring charts/thanos --namespace monitoring -f ruler-values.yaml` after building chart dependencies.
The label in the example selects the Kubernetes rule object; it does not label the recorded series.
You can also supply the rule objects independently of this chart.
The Operator chooses them using `ruler.operator.spec.ruleSelector` and `ruleNamespaceSelector`:

| Field | Omitted or `null` | `{}` |
| --- | --- | --- |
| `ruleSelector` | Select no rules | Select all rule objects in the selected namespaces |
| `ruleNamespaceSelector` | Search only the Ruler's namespace | Search all namespaces the Operator can watch |

If the release already has a saved selector, upgrade with a complete values file and `--reset-values` to remove it.
With `--reuse-values`, Helm may reuse previous keys, even when a new value is `null`.

## Settings shared with the file-based backend

| Settings | Operator backend behavior |
| --- | --- |
| `replicaCount`, `evalInterval`, `logLevel`, `logFormat` | Set replicas (including `0`), rule evaluation interval and logging. The chart still defaults to `1m`, not the Operator default of `15s`. |
| `resources`, `resourcesPreset` | Explicit resources take priority over the preset. The Operator adds a `200Mi` memory request if none is specified. |
| `clusterName` | Sets the `ruler_cluster` external label for recorded series and alerts. The Operator also adds `thanos_ruler_replica` and drops it from outgoing alerts. Native mode uses `replica` by default. For deduplication across Operator Ruler replicas, add `thanos_ruler_replica` to `query.replicaLabel` alongside your existing replica labels. |
| `persistence.enabled`, `storageClass`, `accessModes`, `size`, `annotations` | Set the Operator's claim template (8 GiB per replica by default), or `emptyDir` if persistence is disabled. The Operator mounts data at `/thanos/data`, not `/data`. It does not use the native PVCs. |
| `podLabels`, `podAnnotations`, `statefulsetLabels`, `statefulsetAnnotations` | Pod metadata maps to `spec.podMetadata`; StatefulSet metadata is passed through the resource's metadata. Operator-owned metadata takes precedence. Changing Pod labels can recreate the StatefulSet because those labels also form part of its selector. |
| Scheduling and Pod security | `affinity`, affinity presets, `nodeSelector`, `tolerations`, `topologySpreadConstraints`, `schedulerName`, `priorityClassName`, `hostAliases`, `dnsPolicy`, `dnsConfig` and `podSecurityContext` carry over. Pod affinity presets select Pods of this Operator-managed Ruler. If you set selectors in your own affinity or topology spread constraints, use labels the Operator sets. |
| `podManagementPolicy`, `updateStrategy` | The chart keeps its `OrderedReady` default instead of the Operator's `Parallel` default and passes supported update strategy fields. The Operator API does not support rolling update partitions. Changing the Pod management policy can recreate the StatefulSet. |
| Containers, probes and volumes | The chart applies `containerSecurityContext`, `extraEnvVars*`, `lifecycleHooks` and the probe settings to the `thanos-ruler` container. The Operator merges that patch with its own container. Probes and lifecycle hooks can use the same `http` port name as in native mode. `sidecars`, `initContainers`, `extraVolumes` and `extraVolumeMounts` are supported; do not use reserved container names or mount over Operator-managed paths. |
| `serviceAccount.*`, `pdb`, `networkPolicy` | The chart retains these resources. The Operator API has no Pod-level token automount field, so the ServiceAccount controls automount. The chart-managed account defaults to `ruler.serviceAccount.automountServiceAccountToken: false`; unlike the native Pods, Operator Pods do not override that default. |

The Operator reserves `POD_NAME` for replica labels. Values in `extraEnvVars` can reference it but must not replace it.
Custom HTTP probes that use the Ruler's web port must use the same HTTP or HTTPS scheme as its listener.
The chart's default probes use `/-/healthy` and `/-/ready`, even if the UI has a route prefix.

The image, pull policy and pull Secrets use the chart's image settings.
The chart sets `spec.version` to its Thanos app version, because the Operator checks that field when deciding which features to enable.
If you select a different Thanos version, set `ruler.operator.spec.version` to match the image, including when the new image is configured under `image`.
The Operator sets the Pod label `app.kubernetes.io/version` from that version.
The chart omits this key from the Pod labels it passes to the Operator, even if you set it in `commonLabels` or `ruler.podLabels`.
Otherwise the StatefulSet selector could require a different version from the one on its Pods.

### Restricted Pod Security

The default `ruler.containerSecurityContext` applies only to the main container.
In namespaces enforcing the Kubernetes Restricted policy, set these options at Pod level so they also apply to the Operator's `config-reloader`.
The v0.93.1 reloader image uses the name `nobody`.
Set a nonzero numeric `runAsUser` allowed by your cluster so the kubelet can verify that the reloader runs as a non-root user.

```yaml
ruler:
  podSecurityContext:
    runAsNonRoot: true
    runAsUser: 1001
    seccompProfile:
      type: RuntimeDefault
```

### Query, alerts and storage

- In both Ruler modes, automatic DNS discovery finds the chart's Query Service only when no custom HTTP server configuration is set.
  The automatic address uses the Query Service namespace, including `namespaceOverride`.
  `ruler.dnsDiscovery.enabled: false` disables discovery in this direction only.
  See [Query client configuration](#query-client-configuration) for explicit endpoints and TLS.
- `ruler.queryURL` sets the base URL for alert links in Query and both Ruler backends when the chart supplies their arguments. It does not change rule evaluation endpoints.
  An enabled Query Frontend HTTPRoute takes precedence if the chart can select a concrete hostname for an HTTPS link.
  The chart skips wildcard entries and uses the first literal hostname before any Helm template in `queryFrontend.httpRoute.hostnames`.
  If there is no such hostname, the chart tries an Ingress with the alert URL override enabled, then `ruler.queryURL`.
  For a wildcard-only or template-generated route with no eligible literal hostname, set `ruler.queryURL` to a concrete URL if no Ingress override applies.
  If none of those sources supplies a link, the chart uses the main Query Service's name, namespace, HTTP port and configured HTTP or HTTPS scheme.
  The chart omits this automatic URL when Query is disabled, `query.args` replaces the Query arguments, or `httpConfig` or `existingHttpConfigSecret` replaces the generated web settings.
  Set `ruler.queryURL` or use a frontend override to keep an absolute link in generated arguments. Without one, Thanos uses its own link defaults.
  If you replace `query.args` or native `ruler.args`, set `--alert.query-url` in that list to configure the link for that workload.
  If custom Query flags change the listener, configure an explicit link rather than relying on the chart's web settings.
  Use a URL that alert recipients can reach and trust. The internal Service name may not be reachable from their browsers.
- Both backends require exactly one of `ruler.alertmanagers` (URLs) and `ruler.alertmanagersConfig` (configuration in a chart-managed Secret).
- The file-based backend and the Operator backend without remote write require `objstoreConfig` or `existingObjstoreSecret`.
  An Operator Ruler with remote write does not use the chart's object storage.

### Stateless Ruler with remote write

A nonempty `ruler.operator.spec.remoteWrite` list or an enabled `ruler.operator.remoteWriteToReceive` runs the Operator Ruler in stateless mode.
Prometheus Operator writes remote-write configuration as a list, a format Thanos added in `0.25.0`.
The examples in this guide use the chart's default Thanos `0.39.2`.
If `remoteWriteToReceive` is off and the destination list is missing, `null` or empty after Helm merges all values, Ruler runs in stateful mode and requires object storage.
To return to stateful mode with `helm upgrade --reuse-values`, set `ruler.operator.spec.remoteWrite: []` and `ruler.operator.remoteWriteToReceive: false`, and provide object storage.

In stateless mode, the chart does not pass `objstoreConfig` or `existingObjstoreSecret` to Ruler, even when other components in the release use them.
Keep object storage configured for components that need it, such as Store Gateway or Compactor.
Ruler still needs writable local storage for its write-ahead log (WAL).
Keep `ruler.persistence.enabled` on to retain queued samples across Pod replacement; an `emptyDir` is lost with the Pod.

Query and Alertmanager settings do not change.
Stateless Ruler does not serve recording-rule samples from a local TSDB over the Store API.
To query these samples, connect Query to the remote-write receiver or another store that serves the written data.
This change does not migrate historical blocks from a stateful Ruler.

### Remote write to Receive in this release

With the Operator-managed Ruler and `receive.enabled: true`, set `ruler.operator.remoteWriteToReceive: true` to send recording-rule samples to this release's standalone Receive.
The chart generates one HTTP destination using the main Receive Service's actual name, namespace and `remote` port, with `clusterDomain` and the `/api/v1/receive` path.
The main Service must not be headless. The additional headless Service does not affect this destination.

The generated destination is off by default. It does not change where Ruler queries data to evaluate rules.
Do not combine it with a nonempty `ruler.operator.spec.remoteWrite` list.
Use that explicit list instead for multiple destinations, Receive in `dual-mode`, or a main Service with `receive.service.labelSelectorsOverride`.
Also use an explicit list if you override `receive.command` or `receive.args`, or use `receive.extraFlags` to change the remote-write listener address or configure its TLS.

### Applying configuration changes

With the default `RollingUpdate` strategy, changes to `ruler.operator.spec.web` or the effective remote write configuration trigger a Pod rollout through checksum annotations.
This includes changes to the generated Receive URL, for example when the Receive Service port changes.
Changes to chart-managed object storage also roll a stateful Ruler, but not a stateless one.
On upgrade from a chart that supplied object storage to stateless Ruler, the first update removes that configuration from the Pods.
The Operator mounts the web configuration as a single file that does not receive Secret updates, and Thanos reads remote write configuration only at startup.
Reloading rules does not apply these changes.
Changes to the rendered `ruler.alertmanagersConfig` also trigger a rollout in both Ruler backends because Thanos reads the Alertmanager configuration at startup.
With `OnDelete`, replace the Pods manually after the update.

When `ruler.alertmanagersConfig` is set, `helm template --show-only templates/ruler/secret.yaml` renders both the Alertmanager Secret and the Ruler workload.
The `--output-dir` option writes them to the same file.
The standalone StatefulSet and ThanosRuler template paths emit no manifest in this mode.
To inspect only the workload, select it by Kubernetes kind and name from the full render without logging the Secret.
Using `ruler.alertmanagers` with URLs leaves the template paths unchanged.

The chart does not hash the contents of external Secrets.
If you change startup-only settings in an external Secret, restart the Ruler Pods to apply the new configuration.

## Services, monitoring and transport

The chart's Ruler Service selects only Pods of the `ThanosRuler` from this release.
The optional additional headless Service selects those same Pods by default and does not use `ruler.service.labelSelectorsOverride`.
Both Services target the Pod ports by name: `http` (10902) and `grpc` (10901).
You can change the exposed Service port numbers under `ruler.service.ports`.
Keep the `thanos-ruler: <resource name>` selector if you override the client Service selector.
Use the actual `ThanosRuler` name, which may differ from the Service name.
The chart shortens long CR names so the Operator can append its rule-volume suffix within Kubernetes' name limit.

Query can discover the Ruler's gRPC endpoint for the Rules API using `query.dnsDiscovery.enabled`; it uses the additional headless Service when enabled.
The SRV address uses the selected Service's namespace, including `namespaceOverride`.
HTTPRoute and the Ingress rules generated for the main host and `extraHosts` point to the main client Service by its rendered name.
The default Operator-owned headless Service, `thanos-ruler-operated`, is not the chart's client endpoint and can select several Rulers in a namespace.
The chart sets `ThanosRuler.spec.portName` to `http` instead of the Operator default `web`.
Other `ThanosRuler` objects sharing this Service must also use `http` for the Service to resolve the HTTP port on all selected Pods.
`ruler.operator.spec.serviceName` changes only the governing Service; if you set it, create that separate headless Service before the Ruler and use the Operator's required Pod selector.

Set `metrics.enabled` and `metrics.serviceMonitor.enabled` to scrape the main Service.
Install the `ServiceMonitor` CRD and configure Prometheus to select the monitor.
In both Ruler modes, the chart reserves `chpock.github.io/ruler-monitor` for the main Service.
The monitor uses this label to distinguish the main Service from the optional headless Service and the Operator's governing Service.
The monitor looks for the Service in the Service's namespace, including `namespaceOverride`.
The ServiceMonitor itself uses the Helm release namespace unless you set `metrics.serviceMonitor.namespace`.
The default selector does not depend on the Service's name and instance labels (`app.kubernetes.io/name` and `app.kubernetes.io/instance`).
If you set `metrics.serviceMonitor.selector`, the Service must still match your explicit filters.
Do not copy the reserved marker to other Services. To scrape another Service, create a separate ServiceMonitor.

The monitor uses the Service's `http` port by default. To scrape a different named port on that Service, set `metrics.serviceMonitor.extraParameters.port`.
Prometheus scrapes `/metrics` by default, even if `spec.routePrefix` changes the UI's route.
Set `metrics.serviceMonitor.extraParameters.path` to scrape a different path.
Use `metrics.serviceMonitor.extraParameters` for other scrape settings such as TLS trust.
In both Ruler modes, an explicit field in `metrics.serviceMonitor.extraParameters` replaces the generated field of the same name.
For example, `relabelings: []` clears the generated list.
Set `scheme` to match the listener if you supply custom web configuration for native Ruler.
For Operator-managed Ruler, an explicit `scheme` must agree with `ruler.operator.spec.web.tlsConfig`.
Install the Gateway API CRDs if using HTTPRoute.

The chart's shared `https.enabled` setting does not configure the Operator Ruler's web server.
If that setting is on, configure `ruler.operator.spec.web.tlsConfig`; the chart rejects a configuration that would leave the Ruler on HTTP.
The chart also rejects `httpConfig`, `existingHttpConfigSecret` and `auth.basicAuthUsers` in this mode: they configure the native web server and are not carried over.
Do not require a client certificate on the Ruler's HTTP listener: the Operator's rule reloader does not send one.
Use Secret references for web TLS certificate and key material so the Operator can mount them in both containers.
The chart cannot add file mounts to the Operator's reloader. `ruler.extraVolumeMounts` mounts files only into the main container.
For HTTPS, configure certificate trust for scrapers and for the Ingress or Gateway connection to the backend, separately from any TLS termination on the public endpoint.
For gRPC TLS, mount the server certificate and key in the Ruler container and set `ruler.operator.spec.grpcServerTlsConfig.certFile` and `keyFile`.
Configure Query with compatible gRPC credentials and trust separately from web TLS.

### Query client configuration

The chart does not infer evaluation endpoints if `https.enabled`, `auth.basicAuthUsers`, `httpConfig`, or `existingHttpConfigSecret` is set.
It does not inspect custom configuration or infer an HTTPS endpoint.
If you ran native Ruler with one of these settings and relied on automatic discovery, configure the evaluation endpoint before upgrading, even if the custom configuration still serves plain HTTP.

Set `ruler.queries` to explicit URLs when the default client settings are sufficient.
When the chart generates evaluation arguments, it rejects blank entries, non-string entries, exact repeats, and entries that repeat the automatic endpoint.
The chart does not check addresses supplied through custom native arguments or loaded from a Secret.
For HTTPS, use an address that matches the Query server certificate and make sure the client trusts its issuer.
The chart does not rewrite explicit URLs.

If Query requires a custom CA, client certificate, or other credentials, supply a Thanos Query client configuration.
In native mode, pass `--query.config-file=<path>` in `ruler.extraFlags` and mount the configuration and any files it references with `ruler.extraVolumes` and `ruler.extraVolumeMounts`.
In Operator mode, set `ruler.operator.spec.queryConfig` to a Secret name and key in the Ruler namespace, and mount any additional files the configuration references.
For either mode, leave `ruler.queries` empty and set `ruler.dnsDiscovery.enabled: false` if an automatic endpoint would otherwise be generated.

### Network policies

The chart's NetworkPolicies account for Operator Ruler Pod labels when allowing Ruler to query the chart's Query and when allowing Query to reach the Ruler.
In both Ruler backends, restricted Ruler egress selects Query and Query Frontend using the name and instance labels of the destination Pods.
If you use Helm template expressions for these labels, use values that resolve identically in the Pod templates, Services, and NetworkPolicies that share those labels.
If you override identity labels on Query, Query Frontend or Ruler, check the peer selectors in restrictive policies against the destination or source Pods.

If Query's NetworkPolicy is enabled with `query.networkPolicy.allowExternalEgress: false`, automatic Ruler discovery adds an egress rule for TCP on the named `grpc` port of this release's Ruler Pods.
This applies with either the main or the additional headless Service.
The chart does not add a separate allowance for the Service port number.
The rule does not follow a main Service selector override to other backends or infer destinations from manually configured Query endpoints.
For those destinations, specify the required rules with `query.networkPolicy.extraEgress`.
The Ruler's ingress policy must still allow the connection.
Check the main Service path on your cluster's network plugin if its published port differs from the Ruler Pod port.

If the Ruler's NetworkPolicy is enabled with `ruler.networkPolicy.allowExternal: false`, its shared ingress rule uses the chart-wide name and instance labels.
When the chart generates Query's automatic Ruler endpoint, it adds a separate ingress rule for TCP on the named `grpc` port if Query's effective name or instance label differs.
This rule selects only the chart's Query Pods in the same namespace, and it adds no HTTP access.
It does not change the shared rule or other existing permissions.
If you replace the generated arguments with `query.args` or disable automatic discovery, use `ruler.networkPolicy.extraIngress` if the existing rules do not allow Query to connect.

When `ruler.operator.remoteWriteToReceive` is enabled, a restricted Ruler egress policy allows writes to this release's standalone Receive Pods.
A restricted Receive ingress policy allows those writes from this release's Operator Ruler Pods.
Both rules are limited to TCP on the named `remote-write` Pod port, not the port number published by the Service.
The egress rule uses Receive's workload labels and does not follow a Service selector override to other backends.
The chart does not add these rules for a manually specified `ruler.operator.spec.remoteWrite` destination.
The restricted Ruler egress policy omits the built-in MinIO allowance in stateless mode. Explicit `ruler.networkPolicy.extraEgress` rules are unchanged.

If the Ruler queries the chart's Query Frontend and that policy has `queryFrontend.networkPolicy.allowExternal: false`, use `queryFrontend.networkPolicy.extraIngress` to allow HTTP from the Ruler Pods.
If `allowExternal` or `allowExternalEgress` is off, check your own rules for traffic from Gateway, Ingress or Prometheus Pods and to external Query, Alertmanager, object storage or remote-write destinations.

## Additional Operator settings and unsupported native settings

`ruler.operator.spec` accepts only the additional [ThanosRuler fields](https://prometheus-operator.dev/docs/api-reference/api/#monitoring.coreos.com/v1.ThanosRulerSpec) listed in `values.yaml`.
Use the chart's shared values for settings such as replicas, resources, storage and Alertmanager.
The chart rejects unsupported keys and does not evaluate template expressions in this map.
Each parameter is listed separately in `values.yaml`. A `null` value leaves the field unset, except `version`, which uses the chart's app version.

The chart rejects active native-only settings such as `config`, `existingConfigmap`, a changed `ruleFile`, `command`, `args`, `extraFlags`, `dataPath`, `autoscaling.enabled`, `externalAutoscaler`, a nonzero rolling update partition, and nondefault container ports, replica label or revision history limit.
An existing Ruler claim, native PVC retention and `volumePermissions.enabled` are not supported when `ruler.persistence.enabled` is on.
`listenLocal: true` is incompatible with the chart's HTTP Service.
Helm cannot tell whether an unchanged default was explicitly set, so checks apply to the effective values.

### External labels

Set `ruler.operator.spec.labels` to add external labels to series and alerts from the Operator-managed Ruler.
For example, add `labels: {rule_owner: thanos}` under `ruler.operator.spec`.
Prometheus Operator reads these labels from `ThanosRuler.spec.labels` and passes them to Thanos.
They do not label Kubernetes objects or affect which `PrometheusRule` objects the Operator selects.
An unset, null, or empty effective map adds no labels. The file-based Ruler does not use this map.
Helm merges values from multiple files, so a later `{}` does not clear entries from an earlier file.
To remove saved labels on upgrade, use `--reset-values` with a complete values file that leaves out those entries.

Use `ruler.clusterName` to set `ruler_cluster`.
The Operator sets `thanos_ruler_replica` from the Pod name and drops it from outgoing alerts.
The chart rejects both names in `ruler.operator.spec.labels`.
For other names, use `[A-Za-z_][A-Za-z0-9_]*` without the reserved `__` prefix.
Values must be nonempty strings. Quote names and values that Helm would otherwise read as another YAML type, such as `"on"` or `"42"`.
Do not use double quotes, backslashes, ASCII control characters, `$(`, or `$$` *inside* a value.
The Operator puts these strings into Thanos arguments without escaping, and Kubernetes expands variable references in those arguments.

When a rule produces a label with the same name as an external label, the external value takes precedence in outgoing alerts before alert relabeling.
In remote write, the recording series' existing value takes precedence before write relabeling.
Use a distinct label name if both outputs should consistently carry the configured external value.

## Switching an existing Ruler

Treat a backend switch as replacing the workload, not upgrading the same StatefulSet.
The new Pods, claims, data paths, rule files and replica labels differ.
The shared Service names do not preserve in-memory rule or alert state, move data, or guarantee continuous evaluation during the switch.
Plan for data retention and an interruption or a rehearsed handoff, and make sure two Rulers do not inadvertently evaluate the same alerting rules during the transition.

Before switching, render the complete release values and check the rules selected by the CR, the image and its availability, and any Alertmanager, remote-write and storage configuration.
On a canary, verify populated EndpointSlices, ready Pods, working scrapes and Rules API results, rule updates without a manual reload, actual evaluation, alert delivery, and remote-write samples if configured.
Check retained data and rehearse rollback separately.
A successful Helm render or upgrade alone does not verify any of these runtime results.
