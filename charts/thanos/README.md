# Thanos Helm chart

This chart deploys Thanos components on Kubernetes.
The first downstream release, `18.0.0`, imported Bitnami chart `17.6.0` and kept Thanos at `0.39.2`.
See the [downstream changelog](CHANGELOG.md) for fixes to the Bitnami chart and upgrade notes.

## Prometheus Operator-managed Ruler

This chart can deploy Thanos Ruler through Prometheus Operator to load rules from `PrometheusRule` objects.
The file-based Ruler remains the default.
An Operator-managed Ruler with remote write uses a local write-ahead log (WAL) and needs no object storage.
See the [Operator Ruler guide](docs/operator-ruler.md) for setup, external labels, remote write to this release's Receive, and migration.

## Published packages

For a version listed on the [GitHub Releases page](https://github.com/chpock/helm-charts/releases), install `oci://ghcr.io/chpock/helm-charts/thanos` instead of the local `charts/thanos` directory and pass `--version <published-version>`. The package includes its chart dependencies. The image and storage requirements below still apply.

## Installing from source

Use Kubernetes 1.23 or later.
Use Helm 3.8 or later for the default installation or file-based Ruler. For Operator-managed Ruler, check [the Helm and Operator requirements](docs/operator-ruler.md#enable-the-backend).

Components that use persistent volumes need suitable storage. The cluster also needs access to the container images of the components you enable. Docker Hub returned HTTP 404 for an anonymous request for the default image manifest, `docker.io/bitnami/thanos:0.39.2-debian-12-r2`. Building the chart does not pull that image. Before deploying, verify access from your cluster and configure an accessible, compatible image under `image` in your values file if necessary.

If an enabled component needs object storage, set `objstoreConfig` to a YAML map or pass `--set-file objstoreConfig=objstore.yml` to Helm.
To use an existing Secret instead, set `existingObjstoreSecret`.

From the root of this repository:

```sh
helm dependency build charts/thanos
helm template monitoring charts/thanos --namespace monitoring
helm install monitoring charts/thanos --namespace monitoring --create-namespace
```

The first command fetches `common` and `minio` at the versions recorded in `Chart.lock`. The second lets you inspect the manifests without installing them. To supply your own settings, pass `-f my-values.yaml` to both `template` and `install`. Use `helm show values charts/thanos` to read the defaults and parameter descriptions.

## Upgrading and identifying the base

Rebuild dependencies after changing the source version.
Render the chart with the values, release name, and namespace used by your deployment.

An enabled Receive HTTPRoute exposes both the web endpoint and `/api/v1/receive` for remote write, like Receive Ingress.
Before upgrading an existing Receive HTTPRoute, check that your Gateway permits writes only from authorized clients; the web rule's filters do not apply to the built-in write rule.

The default dual-mode Receive Distributor does not use object storage. The chart no longer injects `OBJSTORE_CONFIG` into it.
If a custom Distributor command or argument needs `OBJSTORE_CONFIG`, define it in `receiveDistributor.extraEnvVars` before upgrading.
If that custom process reads the configuration only at startup, restart its Pods when the configuration changes.
Keep any object storage used by the ingesting Receive Pods configured as before.

To upgrade the release above with your own values file, run:

```sh
helm upgrade monitoring charts/thanos --namespace monitoring -f my-values.yaml
```

Use `helm show chart` on the chart directory or the `.tgz` to read the upstream commit and chart version from its annotations. The Git checkout also includes the original Bitnami instructions and release history under `upstream/`. That directory is excluded from the Helm package; the vendor license is included as `LICENSE`.

## Attribution

The upstream chart is distributed by Bitnami. Its original trademark notice reads:

> Trademarks: This software listing is packaged by Bitnami. The respective trademarks mentioned in the offering are owned by the respective companies, and use of them does not imply any affiliation or endorsement.
