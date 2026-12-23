# Thanos chart changelog

## Unreleased

## 18.2.1

- Default `objstoreConfig` to `null` to avoid Helm's `Not a table` warning when the supplied configuration is a YAML map.
  File input via `--set-file` and the rendered object storage configuration are unchanged.
  Upgrades with `--reuse-values` may still show the warning when Helm reads the previous chart's values.

## 18.2.0

This chart release keeps Thanos at `0.39.2`.
Before upgrading, review the changes below if you use an Operator-managed Ruler with remote write, an existing Receive HTTPRoute, or a custom Receive Distributor.

- Add `ruler.operator.spec.labels` for external labels on series and alerts from the Operator-managed Ruler.
  Use `ruler.clusterName` for `ruler_cluster`; Prometheus Operator owns `thanos_ruler_replica`.
- Add `ruler.operator.remoteWriteToReceive` to send recording-rule samples to this release's standalone Receive without specifying its Service URL.
  The option is disabled by default. When enabled, it runs Ruler in stateless mode and adds only the required remote-write allowances to restrictive chart NetworkPolicies.
- Route `/api/v1/receive` to the Receive Service's `remote` port whenever `receive.httpRoute.enabled` is true, matching Receive Ingress behavior.
  On upgrade, this also adds the write path to already enabled Receive HTTPRoutes, even if the web rule only matches `/metrics`.
  Web-rule filters and timeouts do not apply to the write rule; check your Gateway access controls before upgrading.
  Remove an equivalent manual rule from `receive.httpRoute.extraRules`. Keep intentional overrides: a manual rule precedes the built-in rule when their matches tie.
  Gateway API v1.4 allows up to 16 rules and 128 matches per HTTPRoute.
  Leave room for the built-in write rule: use at most 14 `extraRules` and 127 matches across the web and custom rules.
- Run the Operator-managed Ruler without object storage when remote write is configured, whether destinations are explicit or generated for Receive.
  Upgrading an existing stateless Ruler removes its object-storage configuration from the Pods; the local WAL volume and other components' storage settings are unchanged.
- Remove the unused object-storage Secret reference from the dual-mode Receive Distributor. Changes to the shared object-store configuration no longer roll the Distributor Pods.
  If a custom Distributor command or argument needs `OBJSTORE_CONFIG`, define it explicitly in `receiveDistributor.extraEnvVars` before upgrading.
  For startup-only settings, restart the custom Distributor Pods when their configuration changes. The ingesting Receive StatefulSet is unchanged.

## 18.1.0

This chart release keeps Thanos at `0.39.2` and adds an optional Prometheus Operator backend for Ruler.
Review the upgrade notes below before upgrading an existing release, especially if you use custom Query web settings, Ruler file-specific render commands, or restrictive NetworkPolicies.

- Add an opt-in Prometheus Operator backend for Thanos Ruler. Set `ruler.operator.enabled: true` alongside `ruler.enabled: true` to enable it while reusing common Ruler settings and the chart's client Service.
  Install Prometheus Operator and the `ThanosRuler` and `PrometheusRule` CRDs first. Set `ruler.operator.spec.ruleSelector` to select your rules; the default `null` selects none.
  Both backends use the same required chart-level object storage and Alertmanager settings.
  `ruler.operator.spec` accepts only the additional Operator settings listed in `values.yaml`.
  The chart sets the Operator's HTTP port name to `http` to match the file-based backend.
  Changes to web and remote write settings trigger a Pod rollout under `RollingUpdate`.
  The chart rejects nonempty remote write settings for Thanos versions below `0.24.0`.
- The file-based backend remains the default. See [Operator-managed Ruler](https://github.com/chpock/helm-charts/blob/release/thanos/18.1.0/charts/thanos/docs/operator-ruler.md) for supported settings and migration limits.
  Helm `3.8.0` cannot render the Operator backend. This backend was tested with Helm `3.18.6` and `4.3.2`.
- Roll both Ruler backends under `RollingUpdate` when the chart-managed `ruler.alertmanagersConfig` changes, so the Pods use the updated destinations.
  The first upgrade adds the checksum and rolls Pods that use this setting. With `OnDelete`, replace the Pods manually.
  In this configuration mode, Helm renders the Secret and Ruler workload from `templates/ruler/secret.yaml`; update any file-specific render commands.
- Honor `namespaceOverride` in generated Query and Ruler discovery addresses, the generated Receive hashring, the default internal alert link, and the Query connection details in Helm's notes.
  If the corrected namespace changes the generated hashring, the chart also updates the Pod template checksum for Receive and Receive Distributor.
- Make ServiceMonitors look for Services in their actual namespace. The namespace of the ServiceMonitor or PrometheusRule objects themselves does not change.
- In both Ruler backends, restricted egress rules for Query and Query Frontend match the destination Pod labels, including custom name and instance labels.
- Allow restricted Query egress to the Ruler's gRPC Pod port in either backend when automatic Ruler discovery is enabled.
- Allow gRPC ingress on both Ruler backends from automatically discovering Query Pods whose name or instance labels differ from the shared chart labels.
- With restricted Query egress, allow only TCP on the named `grpc` Pod port in the Receive rule, instead of all TCP ports on the selected Pods.
  If you relied on access to a different TCP port, allow the actual listener port in `query.networkPolicy.extraEgress`.
  This includes manual connections to a distributor whose listener differs from its declared `grpc` port.
- Fix invalid client label keys in restrictive NetworkPolicies for long component names.
  For component names of 57 to 63 characters, add `thanos-client.chpock.github.io/<fullname>: "true"` to client Pods that rely on the label rule.
  Shorter names keep their existing keys. See [NetworkPolicy client labels](https://github.com/chpock/helm-charts/blob/release/thanos/18.1.0/charts/thanos/docs/network-policies.md) for the exact keys and downgrade limits.
- Fix the Ruler Ingress backend for the main host and `extraHosts` when the chart shortens the Ruler Service name. This applies to both Ruler backends.
- Native Ruler no longer adds an automatic HTTP Query endpoint when custom HTTP server configuration is set, matching Operator mode.
  If your native Ruler relied on automatic discovery with those settings, set `ruler.queries` or supply a Query client configuration before upgrading, even if your server still uses plain HTTP.
  See [Query client configuration](https://github.com/chpock/helm-charts/blob/release/thanos/18.1.0/charts/thanos/docs/operator-ruler.md#query-client-configuration).
- Emit each label once on both Ruler Services and the ServiceMonitor, including its target selector, so custom labels no longer produce invalid YAML.
  Preserve chart-managed Service markers and existing explicit target selector overrides.
  Ruler selector templates must return a label mapping without YAML document markers. A null or empty result keeps the default selector.
- Select the main Ruler Service for scraping in either backend even when its standard name or instance label is customized.
  The chart now reserves `chpock.github.io/ruler-monitor` in both modes to distinguish the main Service from the additional headless Service. Use a separate ServiceMonitor to scrape other Services.
- Render each Ruler ServiceMonitor endpoint field once in either backend. Explicit fields in `metrics.serviceMonitor.extraParameters` replace generated values, including lists.
  An explicit metrics port on the main Service remains supported, and the Operator backend still checks that the scrape scheme matches its web listener.
- Use the actual Query Service name and HTTP or HTTPS scheme for the default alert link in Query and both Ruler modes.
  The chart does not supply a fallback URL when Query is disabled or when `query.args`, `httpConfig`, or `existingHttpConfigSecret` replaces the generated settings.
  Set `ruler.queryURL` or use a frontend override to keep an absolute link in generated arguments. If you replace `query.args`, set `--alert.query-url` in that list to configure the link in Query.
- Use the first concrete Query Frontend HTTPRoute hostname declared before any Helm template for alert links, skipping wildcard entries.
  If no such hostname exists, use the next available source: an enabled Ingress override, `ruler.queryURL`, or the internal Query URL. HTTPRoute rendering is unchanged.
- Reject blank, non-string or repeated `ruler.queries` entries in both Ruler modes when the chart generates the Query endpoints.
  Remove an entry that repeats the automatic Query endpoint, or disable `ruler.dnsDiscovery.enabled` to keep only the explicit entry.
  Quote an endpoint that YAML would otherwise read as a different type.
- Reject non-mapping `ruler.operator.spec.web` and `ruler.operator.spec.web.tlsConfig` values with a Helm error that names the setting when Operator-managed Ruler is enabled.
  Omitted and null settings remain optional, and empty mappings remain accepted.
- Correct the missing object storage configuration error to list only `objstoreConfig` and `existingObjstoreSecret`.
  The chart does not automatically load `files/conf/objstore.yml`.
- Correct the missing rules configuration error for file-based Ruler to list only `ruler.config` and `ruler.existingConfigmap`.
  The chart does not automatically load `files/conf/ruler.yml`.
- Correct the component label on the file-based Thanos Ruler HorizontalPodAutoscaler from `receive` to `ruler`.
  Update filters for this autoscaler to use `app.kubernetes.io/component=ruler`.
  The scale target and settings are unchanged.

## 18.0.0

- First release of the downstream Thanos chart. Chart `18.0.0` is based on Bitnami chart `17.6.0`; the Thanos application remains at `0.39.2`. The templates, default values, and image references are unchanged.
- Pull the chart and its bundled dependencies with `helm pull oci://ghcr.io/chpock/helm-charts/thanos --version 18.0.0`. The package includes installation instructions; `helm show chart` reports the upstream commit and chart version.
- Before installing, verify that your cluster can pull `docker.io/bitnami/thanos:0.39.2-debian-12-r2`, or configure a compatible image your cluster can access. Docker Hub returned HTTP 404 for an anonymous request for the default image manifest.
