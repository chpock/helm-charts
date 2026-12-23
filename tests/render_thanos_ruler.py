"""Use THANOS_CHART for a package or run `helm dependency build charts/thanos` first. Requires Helm and yq v4."""

import base64
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
CHART = os.environ.get("THANOS_CHART", "charts/thanos")
NAME = "preview-thanos-ruler"
RULER = ("ThanosRuler", NAME)


def helm(values, *args, chart=CHART, release="preview"):
    values = {"existingObjstoreSecret": "storage", **values}
    return subprocess.run(
        ["helm", "template", release, chart, "--namespace", "monitoring", *args, "-f", "-"],
        cwd=ROOT, input=json.dumps(values), text=True, capture_output=True,
    )


def parse(result):
    if result.returncode:
        raise AssertionError(result.stderr)
    parsed = subprocess.check_output(
        ["yq", "-o=json", "-I=0", "select(. != null)", "-"], input=result.stdout, text=True,
    )
    resources = {}
    # yq separates compact JSON documents with LF, not Unicode line separators inside strings.
    for line in parsed.split("\n"):
        if not line:
            continue
        doc = json.loads(line)
        key = doc["kind"], doc["metadata"]["name"]
        if key in resources:
            raise AssertionError(f"Duplicate rendered resource: {key}")
        resources[key] = doc
    return resources


def unique_yaml(result, kind, name, path):
    expression = f'select(.kind == "{kind}" and .metadata.name == "{name}") | {path}'
    raw = subprocess.check_output(["yq", "-o=json", "-I=0", expression, "-"], input=result.stdout, text=True)

    def unique_keys(pairs):
        duplicates = sorted(key for key, count in Counter(key for key, _ in pairs).items() if count > 1)
        if duplicates:
            raise AssertionError(f"Duplicate YAML keys in {kind} {name} {path}: {duplicates}")
        return dict(pairs)

    return json.loads(raw, object_pairs_hook=unique_keys)


def operator(spec=None, **ruler):
    return {"enabled": True, "operator": {"enabled": True, "spec": spec},
            "alertmanagers": ["http://alerts:9093"], **ruler}


def render(values, *args):
    return parse(helm(values, *args))


class ObjstoreRenderContracts(unittest.TestCase):
    def test_mapping_and_set_file_render_the_objstore_secret_without_warnings(self):
        config = {"type": "S3", "config": {"bucket": "data"}}
        values = {"existingObjstoreSecret": ""}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "objstore.yaml"
            path.write_text("type: S3\nconfig:\n  bucket: data\n")
            for source, overrides, args in (
                ("mapping", {"objstoreConfig": config}, ()),
                ("file", {}, ("--set-file", f"objstoreConfig={path}")),
            ):
                with self.subTest(source=source):
                    result = helm({**values, **overrides}, *args)
                    secret = parse(result)["Secret", "preview-thanos-objstore-secret"]
                    payload = base64.b64decode(secret["data"]["objstore.yml"], validate=True)
                    self.assertEqual(json.loads(subprocess.check_output(["yq", "-o=json", ".", "-"], input=payload)), config)
                    self.assertNotIn("objstoreConfig", result.stderr)


class RulerRenderContracts(unittest.TestCase):
    def test_backend_matrix(self):
        for backend in (False, True):
            with self.subTest(enabled=False, backend=backend):
                docs = render({"existingObjstoreSecret": "", "ruler": {"operator": {"enabled": backend}}})
                self.assertNotIn(RULER, docs)
                self.assertNotIn(("StatefulSet", NAME), docs)
        legacy = render({"ruler": {
            "enabled": True, "config": "groups: []", "alertmanagers": ["http://alerts:9093"],
        }})
        self.assertNotIn(RULER, legacy)
        pod = legacy["StatefulSet", NAME]["spec"]["template"]["spec"]
        self.assertIn("--rule-file=/conf/rules/*.yml", pod["containers"][0]["args"])
        self.assertEqual(next(v["secret"]["secretName"] for v in pod["volumes"] if v["name"] == "objstore-config"),
                         "storage")
        self.assertEqual(legacy["ConfigMap", NAME]["data"]["ruler.yml"], "groups: []")
        managed = render({"ruler": operator()})
        self.assertNotIn(("StatefulSet", NAME), managed)
        self.assertNotIn(("ConfigMap", NAME), managed)
        self.assertEqual(managed[RULER]["apiVersion"], "monitoring.coreos.com/v1")
        self.assertEqual(managed[RULER]["spec"]["objectStorageConfig"], {"name": "storage", "key": "objstore.yml"})
        for kind in ("Service", "ServiceAccount", "PodDisruptionBudget", "NetworkPolicy"):
            self.assertIn((kind, NAME), managed)

    def test_native_ruler_hpa_has_ruler_component_label(self):
        autoscaling = {"enabled": True, "minReplicas": 1, "maxReplicas": 3, "targetCPU": 70}
        docs = render({
            "ruler": {"enabled": True, "config": "groups: []", "alertmanagers": ["http://alerts:9093"],
                      "autoscaling": autoscaling},
            "receive": {"enabled": True, "mode": "dual-mode", "existingConfigmap": "receive-hashring",
                        "autoscaling": autoscaling},
        })
        component = "app.kubernetes.io/component"
        for name, expected in ((NAME, "ruler"), ("preview-thanos-receive", "receive")):
            with self.subTest(component=expected):
                hpa = docs["HorizontalPodAutoscaler", name]
                workload = docs["StatefulSet", name]
                self.assertEqual(hpa["spec"]["scaleTargetRef"], {
                    "apiVersion": workload["apiVersion"], "kind": "StatefulSet", "name": name,
                })
                self.assertEqual(hpa["metadata"]["labels"][component], expected)

    def test_stateful_ruler_backends_require_chart_object_storage(self):
        cases = {
            "native": {"enabled": True, "config": "groups: []", "alertmanagers": ["http://alerts:9093"]},
            "operator without destinations": operator(),
            "operator with null destinations": operator({"remoteWrite": None}),
            "operator with no destinations": operator({"remoteWrite": []}),
        }
        for mode, ruler in cases.items():
            with self.subTest(mode=mode):
                result = helm({"ruler": ruler, "existingObjstoreSecret": ""})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("thanos: objstore configuration", result.stderr)
                self.assertIn("'objstoreConfig'", result.stderr)
                self.assertIn("'existingObjstoreSecret'", result.stderr)
                self.assertNotIn("files/conf/", result.stderr)

    def test_stateless_operator_ruler_does_not_use_shared_object_storage(self):
        target = [{"url": "http://write.example.org/api/v1/receive"}]
        checksum = "checksum/objstore-configuration"
        for generated in (False, True):
            for config_file in (False, True):
                with self.subTest(generated=generated, alertmanager_config=config_file):
                    ruler = operator({"remoteWrite": None if generated else target})
                    ruler["operator"]["remoteWriteToReceive"] = generated
                    if config_file:
                        ruler.update(alertmanagers=[], alertmanagersConfig={
                            "alertmanagers": [{"static_configs": ["alerts:9093"]}],
                        })
                    cases = (None, {"existingObjstoreSecret": "external"}, *(
                        {"objstoreConfig": f"type: S3\nconfig:\n  bucket: {bucket}\n"}
                        for bucket in ("first", "second")
                    ))
                    rendered = []
                    for storage in cases:
                        with self.subTest(storage=storage):
                            docs = render({
                                "ruler": ruler, "receive": {"enabled": generated},
                                "storegateway": {"enabled": storage is not None},
                                "existingObjstoreSecret": "", **(storage or {}),
                            })
                            cr = docs[RULER]
                            spec = cr["spec"]
                            self.assertNotIn("objectStorageConfig", spec)
                            self.assertNotIn("objectStorageConfigFile", spec)
                            annotations = spec["podMetadata"]["annotations"]
                            self.assertNotIn(checksum, annotations)
                            self.assertIn("checksum/ruler-remote-write", annotations)
                            self.assertEqual("checksum/alertmanagers-configuration" in annotations, config_file)
                            self.assertTrue(spec["remoteWrite"])
                            secret = ("Secret", "preview-thanos-objstore-secret")
                            self.assertEqual(secret in docs, storage is not None and "objstoreConfig" in storage)
                            if storage is not None:
                                store = docs["StatefulSet", "preview-thanos-storegateway"]["spec"]["template"]
                                objstore, = (v["secret"] for v in store["spec"]["volumes"]
                                             if v["name"] == "objstore-config")
                                self.assertEqual(objstore["secretName"], storage.get("existingObjstoreSecret", secret[1]))
                                rendered.append((cr, store["metadata"].get("annotations", {}).get(checksum)))
                            else:
                                rendered.append((cr, None))
                    if len(rendered) == len(cases):
                        self.assertTrue(all(cr == rendered[0][0] for cr, _ in rendered[1:]))
                        self.assertIsNotNone(rendered[2][1])
                        self.assertIsNotNone(rendered[3][1])
                        self.assertNotEqual(rendered[2][1], rendered[3][1])

    def test_stateless_ruler_does_not_waive_other_object_storage_requirements(self):
        for component in ("compactor", "storegateway", "bucketweb"):
            with self.subTest(component=component):
                result = helm({
                    "ruler": operator({"remoteWrite": [{"url": "http://write.example.org/write"}]}),
                    "existingObjstoreSecret": "", component: {"enabled": True},
                })
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("thanos: objstore configuration", result.stderr)

    def test_operator_remote_write_must_be_a_list_before_mode_selection(self):
        field = "ruler.operator.spec.remoteWrite"
        for generated in (False, True):
            for value in ("private-target", {"url": "private-target"}, {}, "", False, True, 0, 1):
                with self.subTest(generated=generated, value=value):
                    ruler = operator({"remoteWrite": value})
                    ruler["operator"]["remoteWriteToReceive"] = generated
                    result = helm({"ruler": ruler, "receive": {"enabled": generated}, "existingObjstoreSecret": ""})
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(f"{field} must be a list", result.stderr)
                    self.assertNotIn("thanos: objstore configuration", result.stderr)
                    self.assertNotIn("private-target", result.stderr)
        invalid_spec = {"remoteWrite": False}
        for ruler in ({"operator": {"enabled": True, "spec": invalid_spec}}, {
            "enabled": True, "alertmanagers": ["http://alerts:9093"], "config": "groups: []",
            "operator": {"enabled": False, "spec": invalid_spec},
        }):
            with self.subTest(ruler=ruler):
                self.assertNotIn(RULER, render({"ruler": ruler}))

    def test_ruler_object_storage_follows_merged_remote_write_values(self):
        target = [{"url": "http://write.example.org/write"}]
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory) / "base.json"
            base.write_text(json.dumps({"ruler": operator({"remoteWrite": target})}))
            for overlay, stateless in (({}, True), ({"remoteWrite": []}, False), ({"remoteWrite": None}, False)):
                with self.subTest(overlay=overlay):
                    values = {"ruler": {"operator": {"spec": overlay}}}
                    spec = render(values, "-f", str(base))[RULER]["spec"]
                    self.assertEqual(bool(spec.get("remoteWrite")), stateless)
                    self.assertEqual("objectStorageConfig" not in spec, stateless)
                    result = helm({**values, "existingObjstoreSecret": ""}, "-f", str(base))
                    if stateless:
                        self.assertEqual(parse(result)[RULER]["spec"]["remoteWrite"], target)
                    else:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn("thanos: objstore configuration", result.stderr)
            for clear in ([], None):
                with self.subTest(clear=clear, generated=True):
                    spec = render({
                        "existingObjstoreSecret": "", "receive": {"enabled": True},
                        "ruler": {"operator": {"remoteWriteToReceive": True, "spec": {"remoteWrite": clear}}},
                    }, "-f", str(base))[RULER]["spec"]
                    self.assertEqual(spec["remoteWrite"], [{
                        "name": "thanos-receive",
                        "url": "http://preview-thanos-receive.monitoring.svc.cluster.local:19291/api/v1/receive",
                    }])
                    self.assertNotIn("objectStorageConfig", spec)

    def test_stateless_ruler_omits_only_the_chart_minio_egress(self):
        extra = {"ports": [{"port": 9011}], "to": [{"podSelector": {
            "matchLabels": {"app.kubernetes.io/name": "minio"},
        }}]}
        settings = {"enabled": True, "allowExternalEgress": False, "extraEgress": [extra]}
        values = {"minio": {"enabled": True}, "ruler": operator(networkPolicy=settings)}
        key = "NetworkPolicy", NAME
        stateful = render(values)[key]
        egress = stateful["spec"]["egress"]
        builtin, = (rule for rule in egress if rule != extra and any(
            peer.get("podSelector", {}).get("matchLabels", {}).get("app.kubernetes.io/name") == "minio"
            for peer in rule.get("to", [])
        ))
        egress.remove(builtin)
        values["ruler"]["operator"]["spec"] = {"remoteWrite": [{"url": "http://write.example.org/write"}]}
        actual = render(values)[key]
        self.assertIn(extra, actual["spec"]["egress"])
        self.assertEqual(actual, stateful)

    def test_native_ruler_missing_rules_lists_supported_settings(self):
        result = helm({"ruler": {"enabled": True, "alertmanagers": ["http://alerts:9093"]}})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("thanos: ruler configuration", result.stderr)
        self.assertIn("'ruler.config'", result.stderr)
        self.assertIn("'ruler.existingConfigmap'", result.stderr)
        self.assertNotIn("files/conf/", result.stderr)


    def test_both_backends_require_exactly_one_shared_alertmanager_source(self):
        config = {"alertmanagers": [{"static_configs": ["alerts:9093"]}]}
        backends = {
            "native": {"enabled": True, "config": "groups: []"},
            "operator": operator(),
        }
        for mode, ruler in backends.items():
            for both_set in (False, True):
                with self.subTest(mode=mode, both_set=both_set):
                    result = helm({"ruler": {
                        **ruler, "alertmanagers": ["http://alerts:9093"] if both_set else [],
                        "alertmanagersConfig": config if both_set else {},
                    }})
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("thanos: ruler alertmanagers", result.stderr)
                    message = "Only one of the following" if both_set else "must provide either"
                    self.assertIn(message, result.stderr)

    def test_legacy_explicit_query_url_without_query_service(self):
        docs = render({
            "query": {"enabled": False, "service": None}, "queryFrontend": {"enabled": False},
            "ruler": {
                "enabled": True, "config": "groups: []", "queryURL": "https://query.example.com",
                "queries": ["https://query.example.com"], "alertmanagers": ["http://alerts:9093"],
            },
        })
        pod = docs["StatefulSet", NAME]["spec"]["template"]["spec"]
        self.assertIn("--alert.query-url=https://query.example.com", pod["containers"][0]["args"])

    def test_shared_values_and_defaults(self):
        docs = render({"ruler": operator()})
        spec = docs[RULER]["spec"]
        self.assertEqual(spec["version"], "0.39.2")
        self.assertEqual(spec["replicas"], 1)
        self.assertEqual(spec["evaluationInterval"], "1m")
        self.assertIn("memory", spec["resources"]["requests"])
        self.assertEqual(spec["storage"]["volumeClaimTemplate"]["spec"]["resources"]["requests"]["storage"], "8Gi")
        self.assertEqual(spec["serviceAccountName"], NAME)
        self.assertEqual(spec["queryEndpoints"], ["dnssrv+_http._tcp.preview-thanos-query.monitoring.svc.cluster.local"])
        custom = {"requests": {"cpu": "60m", "memory": "250Mi"}}
        docs = render({"ruler": operator(
            replicaCount=0, evalInterval="40s", resources=custom, logLevel="debug", logFormat="json",
            clusterName="example", queries=["http://external-query:9090"], dnsDiscovery={"enabled": False},
            queryURL="https://query.example.com", alertmanagers=["http://alerts:9093"],
            persistence={"enabled": False}, podAnnotations={"team.example.com/name": "metrics"},
            serviceAccount={"create": False, "name": "external"}, nodeSelector={"pool": "metrics"},
        )})
        spec = docs[RULER]["spec"]
        for key, expected in {
            "replicas": 0, "evaluationInterval": "40s", "resources": custom,
            "logLevel": "debug", "logFormat": "json", "labels": {"ruler_cluster": "example"},
            "queryEndpoints": ["http://external-query:9090"], "alertQueryUrl": "https://query.example.com",
            "alertmanagersUrl": ["http://alerts:9093"], "storage": {"emptyDir": {}},
            "nodeSelector": {"pool": "metrics"}, "serviceAccountName": "external",
        }.items():
            self.assertEqual(spec[key], expected, key)
        self.assertEqual(spec["podMetadata"]["annotations"]["team.example.com/name"], "metrics")
        self.assertNotIn(("ServiceAccount", NAME), docs)

    def test_storage_affinity_and_container_preferences(self):
        docs = render({"global": {"defaultStorageClass": "gp"}, "ruler": operator(
            persistence={"size": "2Gi", "annotations": {"keep": "true"}},
            podAntiAffinityPreset="hard", extraEnvVars=[{"name": "EXAMPLE", "value": "$(POD_NAME)"}],
            extraEnvVarsSecret="environment", lifecycleHooks={"preStop": {"exec": {"command": ["true"]}}},
            startupProbe={"enabled": True}, readinessProbe={"enabled": False},
        )})
        spec = docs[RULER]["spec"]
        pvc = spec["storage"]["volumeClaimTemplate"]
        self.assertEqual(pvc["metadata"]["annotations"], {"keep": "true"})
        self.assertEqual(pvc["spec"]["storageClassName"], "gp")
        self.assertEqual(pvc["spec"]["resources"]["requests"], {"storage": "2Gi"})
        anti = spec["affinity"]["podAntiAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"][0]
        self.assertEqual(anti["labelSelector"]["matchLabels"]["thanos-ruler"], NAME)
        container = next(c for c in spec["containers"] if c["name"] == "thanos-ruler")
        pod_name, dependent = container["env"]
        self.assertEqual(pod_name, {"name": "POD_NAME", "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}}})
        self.assertEqual(dependent, {"name": "EXAMPLE", "value": "$(POD_NAME)"})
        self.assertEqual(container["envFrom"], [{"secretRef": {"name": "environment"}}])
        self.assertEqual(container["securityContext"]["runAsUser"], 1001)
        self.assertIn("preStop", container["lifecycle"])
        self.assertNotIn("readinessProbe", container)
        self.assertEqual(container["startupProbe"]["httpGet"]["path"], "/-/ready")
        self.assertNotIn("args", container)

    def test_operator_spec_rejects_shared_and_unknown_fields(self):
        for field, value in {
            "replicas": 0,
            "resources": {},
            "podMetadata": None,
            "storage": {"emptyDir": {}},
            "image": "other.example/ruler:v0.39.2",
            "alertmanagersUrl": ["http://other-alerts:9093"],
            "alertmanagersConfig": {"name": "other-alerts", "key": "alertmanagers.yml"},
            "objectStorageConfig": {"name": "storage", "key": "objstore.yml"},
            "objectStorageConfigFile": "/mounted/objstore.yml",
            "alertQueryUrl": "https://example.com",
            "queryEndpoints": [],
            "portName": "web",
            "notAThanosRulerField": None,
        }.items():
            with self.subTest(field=field):
                result = helm({"ruler": operator({field: value})})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"ruler.operator.spec.{field} is not supported", result.stderr)

    def test_operator_spec_adds_only_literal_operator_settings(self):
        settings = {
            "ruleSelector": {}, "ruleNamespaceSelector": {},
            "remoteWrite": [{"url": "https://write.example.com/api/v1/receive",
                             "headers": {"X-Example": "{{ .Release.Name }}"}}],
            "version": "0.39.3", "serviceName": "rules-governing",
            "externalPrefix": "https://rules.example.com/rules/",
        }
        spec = render({"ruler": operator(settings, replicaCount=0)})[RULER]["spec"]
        self.assertEqual(spec["replicas"], 0)
        for key, expected in settings.items():
            self.assertEqual(spec[key], expected, key)
        for values in (None, {}, {"ruleSelector": None, "ruleNamespaceSelector": None}):
            with self.subTest(values=values):
                ruler = operator(values)
                if values is None:
                    del ruler["operator"]["spec"]
                spec = render({"ruler": ruler})[RULER]["spec"]
                self.assertNotIn("ruleSelector", spec)
                self.assertNotIn("ruleNamespaceSelector", spec)
        spec = render({"ruler": operator({"remoteWrite": []})})[RULER]["spec"]
        self.assertEqual(spec["remoteWrite"], [])
        self.assertIn("must be a mapping", helm({"ruler": operator("replicas: 1")}).stderr)

    def test_operator_external_labels_change_only_thanosruler_spec_labels(self):
        user_labels = {"rule_owner": "thanos", "team": "metrics west", "numeric_text": "42",
                       "true": "grüße=$5,west", "literal": "{{ .Release.Name }}",
                       "unicode": "left\u0085right"}
        for cluster_name, use_alert_config in (("", False), ("canary", True)):
            with self.subTest(cluster_name=cluster_name, use_alert_config=use_alert_config):
                settings = {"ruleSelector": {"matchLabels": {"rule.owner": "thanos"}}}
                ruler = {"clusterName": cluster_name, "podLabels": {"rule_owner": "pod-team"}}
                if use_alert_config:
                    ruler.update(alertmanagers=[], alertmanagersConfig="- static_configs: ['alerts:9093']")
                expected = render({"ruler": operator(settings, **ruler)})
                expected[RULER]["spec"]["labels"] = {"ruler_cluster": cluster_name, **user_labels}
                result = helm({"ruler": operator({**settings, "labels": user_labels}, **ruler)})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(unique_yaml(result, *RULER, ".spec")["labels"],
                                 expected[RULER]["spec"]["labels"])
                self.assertEqual(parse(result), expected)

    def test_unset_operator_external_labels_do_not_change_ruler_rendering(self):
        settings = {"ruleSelector": {}}
        for cluster_name in ("", "canary"):
            before = helm({"ruler": operator(settings, clusterName=cluster_name)})
            self.assertEqual(parse(before)[RULER]["spec"]["labels"], {"ruler_cluster": cluster_name})
            for labels in (None, {}):
                with self.subTest(cluster_name=cluster_name, labels=labels):
                    result = helm({"ruler": operator({**settings, "labels": labels}, clusterName=cluster_name)})
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout, before.stdout)

        for ruler in ({"enabled": False, "operator": {"enabled": True}},
                      {"enabled": True, "operator": {"enabled": False}, "config": "groups: []",
                       "alertmanagers": ["http://alerts:9093"]}):
            with self.subTest(ruler=ruler):
                result = helm({"ruler": {**ruler, "operator": {**ruler["operator"], "spec": {"labels": False}}}})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, helm({"ruler": ruler}).stdout)

    def test_operator_external_labels_reject_invalid_inputs(self):
        cases = [
            *[(value, "labels", "must be a mapping") for value in (False, 0, "", [])],
            *[({name: "owner"}, "labels", "Prometheus label name") for name in ("", "rule.owner", "__name__")],
            ({"ruler_cluster": "override"}, "labels.ruler_cluster", "ruler.clusterName"),
            ({"thanos_ruler_replica": "constant"}, "labels.thanos_ruler_replica", "reserved"),
            *[({"rule_owner": value}, "labels.rule_owner", "nonempty string")
              for value in (None, False, 1, [], {}, "")],
            *[({"rule_owner": value}, "labels.rule_owner", "cannot be passed literally")
              for value in ('a"b', r'a\b', "a\nb", "a\x00b", "$(POD_NAME)", "a$$b")],
        ]
        for labels, path, message in cases:
            with self.subTest(labels=labels):
                result = helm({"ruler": operator({"labels": labels})})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"ruler.operator.spec.{path}", result.stderr)
                self.assertIn(message, result.stderr)

    def test_remote_write_requires_a_supported_version_only_when_active(self):
        target = [{"url": "https://write.example.org/api/v1/receive"}]
        for version in ("0.23.0", "0.24.0-rc.1"):
            with self.subTest(version=version):
                result = helm({"ruler": operator({"version": version, "remoteWrite": target}),
                               "existingObjstoreSecret": ""})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("ruler.operator.spec.remoteWrite requires Thanos >= 0.24.0", result.stderr)
                self.assertNotIn("thanos: objstore configuration", result.stderr)
        for version, destinations in (("0.23.0", []), ("0.24.0", target)):
            settings = {"version": version, "remoteWrite": destinations}
            self.assertEqual(render({"ruler": operator(settings)})[RULER]["spec"]["remoteWrite"], destinations)

    def test_operator_remote_write_to_receive_uses_the_rendered_service(self):
        checksum = "checksum/ruler-remote-write"
        for overrides, ports, explicit in (({}, (19291, 19291), None),
                                            ({"fullnameOverride": "metrics", "namespaceOverride": "observability",
                                              "clusterDomain": "cluster.test"}, (12008, 13008), [])):
            with self.subTest(overrides=overrides):
                hashes = set()
                for service_port in (ports[0], ports[0] + 1):
                    ruler = operator({"remoteWrite": explicit})
                    ruler["operator"]["remoteWriteToReceive"] = True
                    receive = {"enabled": True, "containerPorts": {"remote": ports[1]},
                               "service": {"additionalHeadless": True, "ports": {"remote": service_port}}}
                    result = helm({"ruler": ruler, "receive": receive, **overrides})
                    docs = parse(result)
                    base = overrides.get("fullnameOverride", "preview-thanos")
                    service = docs["Service", f"{base}-receive"]
                    headless = docs["Service", f"{base}-receive-headless"]
                    port = next(p for p in service["spec"]["ports"] if p["name"] == "remote")
                    self.assertEqual(port["port"], service_port)
                    self.assertNotIn("remote", {p["name"] for p in headless["spec"]["ports"]})
                    url = (f"http://{service['metadata']['name']}.{service['metadata']['namespace']}.svc."
                           f"{overrides.get('clusterDomain', 'cluster.local')}:{port['port']}/api/v1/receive")
                    spec = unique_yaml(result, "ThanosRuler", f"{base}-ruler", ".spec")
                    self.assertIn("remoteWrite", spec)
                    self.assertEqual(spec["remoteWrite"], [{"name": "thanos-receive", "url": url}])
                    hashes.add(spec["podMetadata"]["annotations"][checksum])
                self.assertEqual(len(hashes), 2, "changing the Service port must roll the Ruler Pods")

    def test_operator_remote_write_to_receive_rejects_incompatible_settings(self):
        target = [{"url": "https://write.example.org/api/v1/receive"}]
        for receive, operator_settings, spec, message in (
            ({"enabled": False}, {}, {}, "receive.enabled"),
            ({"mode": "dual-mode"}, {}, {}, "standalone"),
            ({"args": ["receive"]}, {}, {}, "receive.args"),
            ({"command": ["not-thanos"]}, {}, {}, "receive.command"),
            ({"service": {"clusterIP": "None"}}, {}, {}, "headless"),
            ({"service": {"labelSelectorsOverride": {"app.kubernetes.io/name": "unrelated"}}}, {}, {},
             "receive.service.labelSelectorsOverride"),
            ({}, {"enabled": False}, {}, "ruler.operator.enabled"),
            ({}, {"remoteWriteToReceive": "false"}, {}, "boolean"),
            ({}, {}, {"remoteWrite": target}, "ruler.operator.spec.remoteWrite"),
            ({}, {}, {"version": "0.23.0"}, "requires Thanos >= 0.24.0"),
        ):
            with self.subTest(receive=receive, operator=operator_settings, spec=spec):
                ruler = operator(spec, existingConfigmap="rules", networkPolicy={"enabled": False})
                if operator_settings.get("enabled", True):
                    del ruler["existingConfigmap"]
                ruler["operator"].update({"remoteWriteToReceive": True, **operator_settings})
                storage = "" if (ruler["operator"]["enabled"] and ruler["operator"]["remoteWriteToReceive"] is True) else "storage"
                result = helm({"ruler": ruler, "receive": {"enabled": True, **receive}, "existingObjstoreSecret": storage})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("ruler.operator.remoteWriteToReceive", result.stderr)
                self.assertIn(message, result.stderr)
                self.assertNotIn("thanos: objstore configuration", result.stderr)

    def test_operator_remote_write_to_receive_checks_effective_listener_flags(self):
        target = [{"url": "https://write.example.org/api/v1/receive"}]
        harmless = "--receive.default-tenant-id=metrics"
        for flags in (["--remote-write.address=127.0.0.1:13008"],
                      ["--remote-write.server-tls-cert=/certs/cert", "--remote-write.server-tls-key=/certs/key"],
                      ['{{ if hasSuffix "/receive/statefulset.yaml" .Template.Name }}'
                       '{{ "--remote-write.address=127.0.0.1:13008" }}{{ else }}' + harmless + '{{ end }}']):
            with self.subTest(flags=flags):
                ruler = operator()
                ruler["operator"]["remoteWriteToReceive"] = True
                values = {"ruler": ruler, "receive": {"enabled": True, "extraFlags": flags}}
                result = helm(values)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("ruler.operator.remoteWriteToReceive", result.stderr)
                self.assertIn("receive.extraFlags", result.stderr)
                ruler["operator"].update(remoteWriteToReceive=False, spec={"remoteWrite": target})
                self.assertEqual(render(values)[RULER]["spec"]["remoteWrite"], target)

        ruler = operator()
        ruler["operator"]["remoteWriteToReceive"] = True
        values = {"ruler": ruler, "receive": {"enabled": True, "extraFlags": [harmless]}}
        workload = render(values)["StatefulSet", "preview-thanos-receive"]
        self.assertIn(harmless, workload["spec"]["template"]["spec"]["containers"][0]["args"])

    def test_operator_remote_write_to_receive_only_allows_the_named_pod_port(self):
        port = {"port": "remote-write", "protocol": "TCP"}
        receive_name = "preview-thanos-receive"
        target = [{"url": "https://write.example.org/api/v1/receive"}]
        for egress, ingress in (("restricted", "restricted"), ("open", "open"),
                                ("disabled", "restricted"), ("restricted", "disabled")):
            with self.subTest(egress=egress, ingress=ingress):
                def rendered(opt_in):
                    ruler = operator({"remoteWrite": None if opt_in else target}, networkPolicy={
                        "enabled": egress != "disabled", "allowExternalEgress": egress == "open",
                    })
                    ruler["operator"]["remoteWriteToReceive"] = opt_in
                    receive = {"enabled": True, "podLabels": {"app.kubernetes.io/name": "custom-receive",
                                                                "app.kubernetes.io/instance": "custom-release"},
                               "containerPorts": {"remote": 13008}, "service": {"ports": {"remote": 12008}},
                               "networkPolicy": {"enabled": ingress != "disabled",
                                                 "allowExternal": ingress == "open"}}
                    return render({"ruler": ruler, "receive": receive, "namespaceOverride": "observability"})

                baseline, actual = rendered(False), rendered(True)
                workload = actual["StatefulSet", receive_name]
                receiver = workload["spec"]["selector"]["matchLabels"]
                ruler_pods = {"app.kubernetes.io/name": "thanos-ruler",
                              "thanos-ruler": actual[RULER]["metadata"]["name"]}
                self.assertEqual(baseline[RULER]["spec"]["remoteWrite"], target)
                for name, state, direction, peer, selector in (
                    (NAME, egress, "egress", "to", receiver),
                    (receive_name, ingress, "ingress", "from", ruler_pods),
                ):
                    with self.subTest(policy=name):
                        key = "NetworkPolicy", name
                        if state == "disabled":
                            self.assertNotIn(key, actual)
                            continue
                        policy = actual[key]
                        self.assertEqual(policy["metadata"]["namespace"], workload["metadata"]["namespace"])
                        if state == "restricted":
                            rule = {"ports": [port], peer: [{"podSelector": {"matchLabels": selector}}]}
                            self.assertIn(rule, policy["spec"][direction])
                            policy["spec"][direction].remove(rule)
                        self.assertEqual(policy, baseline[key])

    def test_operator_remote_write_to_receive_keeps_inactive_modes_unchanged(self):
        receive = {"enabled": True, "networkPolicy": {"allowExternal": False}}
        for spec in (None, {"remoteWrite": []}):
            ruler = operator(spec, networkPolicy={"allowExternalEgress": False})
            baseline = helm({"ruler": ruler, "receive": receive})
            ruler["operator"]["remoteWriteToReceive"] = False
            explicit_false = helm({"ruler": ruler, "receive": receive})
            self.assertEqual(baseline.returncode, 0, baseline.stderr)
            self.assertEqual(explicit_false.returncode, 0, explicit_false.stderr)
            self.assertEqual(explicit_false.stdout, baseline.stdout)
            spec_actual = parse(explicit_false)[RULER]["spec"]
            if spec is None:
                self.assertNotIn("remoteWrite", spec_actual)
            else:
                self.assertEqual(spec_actual["remoteWrite"], [])
        disabled = helm({"ruler": {"operator": {"remoteWriteToReceive": True}}})
        self.assertEqual(disabled.returncode, 0, disabled.stderr)
        self.assertNotIn(RULER, parse(disabled))

    def test_operator_owns_pod_version_but_not_other_labels_or_annotations(self):
        version = "app.kubernetes.io/version"
        for common in (False, True):
            with self.subTest(common=common):
                labels = {version: "v0.39.2", "team": "metrics"}
                values = {"ruler": operator(podAnnotations={version: "note"})}
                if common:
                    values["commonLabels"] = labels
                else:
                    values["ruler"]["podLabels"] = labels
                cr = render(values)[RULER]
                pod = cr["spec"]["podMetadata"]
                self.assertEqual(pod["labels"], {"team": "metrics"})
                self.assertEqual(pod["annotations"][version], "note")
                if common:
                    self.assertEqual(cr["metadata"]["labels"][version], "v0.39.2")

    def test_operator_rolls_pods_on_web_policy_and_remote_write_changes(self):
        def annotations(minimum="TLS12", receiver="first", selector=None):
            settings = {
                "web": {"tlsConfig": {"minVersion": minimum,
                                      "cert": {"secret": {"name": "cert", "key": "tls.crt"}},
                                      "keySecret": {"name": "cert", "key": "tls.key"}}},
                "remoteWrite": [{"url": f"https://{receiver}.example.org/api/v1/receive"}],
                "ruleSelector": selector,
            }
            values = {"ruler": operator(settings, podAnnotations={"team": "metrics"}),
                      "existingObjstoreSecret": "", "objstoreConfig": "type: S3\nconfig:\n  bucket: data\n"}
            return render(values)[RULER]["spec"]["podMetadata"]["annotations"]

        before = annotations()
        self.assertEqual(before, annotations())
        self.assertEqual(before, annotations(selector={}))
        for change in ({"minimum": "TLS13"}, {"receiver": "second"}):
            with self.subTest(change=change):
                after = annotations(**change)
                self.assertNotEqual(before, after)
                self.assertEqual(after["team"], "metrics")
                self.assertNotIn("checksum/objstore-configuration", after)

    def test_alertmanager_rollout_uses_the_rendered_secret_bytes_in_both_backends(self):
        key = "checksum/alertmanagers-configuration"
        secret_name = f"{NAME}-alertmanagers-config"
        secret_key = "alertmanagers_config.yml"
        backends = {
            "native": {"enabled": True, "config": "groups: []"},
            "operator": operator(),
        }
        for mode, ruler in backends.items():
            with self.subTest(mode=mode):
                def snapshot(host="alerts-first", template="{{ .Values.global.alertmanagerHost }}:9093"):
                    docs = render({"global": {"alertmanagerHost": host}, "ruler": {
                        **ruler, "alertmanagers": [], "podAnnotations": {"team": "metrics"},
                        "alertmanagersConfig": {"alertmanagers": [{"static_configs": [template]}]},
                    }})
                    data = base64.b64decode(docs["Secret", secret_name]["data"][secret_key])
                    if mode == "operator":
                        spec = docs[RULER]["spec"]
                        self.assertEqual(spec["alertmanagersConfig"], {"name": secret_name, "key": secret_key})
                        annotations = spec["podMetadata"]["annotations"]
                    else:
                        pod = docs["StatefulSet", NAME]["spec"]["template"]
                        volumes = {volume["name"]: volume for volume in pod["spec"]["volumes"]}
                        self.assertEqual(volumes["alertmanagers-config"]["secret"]["secretName"], secret_name)
                        annotations = pod["metadata"]["annotations"]
                    self.assertEqual(annotations["team"], "metrics")
                    return data, annotations

                before, before_annotations = snapshot()
                self.assertEqual((before, before_annotations), snapshot())
                after, after_annotations = snapshot("alerts-second")
                self.assertIn(b"alerts-first:9093", before)
                self.assertIn(b"alerts-second:9093", after)
                self.assertNotEqual(before_annotations, after_annotations)
                for data, annotations in ((before, before_annotations), (after, after_annotations)):
                    self.assertEqual(annotations[key], hashlib.sha256(data).hexdigest())

                # The same expression evaluated separately can produce different bytes.
                data, annotations = snapshot(template='alerts-{{ randAlphaNum 24 | lower }}:9093')
                self.assertEqual(annotations[key], hashlib.sha256(data).hexdigest())

                urls_only = render({"ruler": {**ruler, "alertmanagers": ["http://alerts:9093"]}})
                if mode == "operator":
                    annotations = urls_only[RULER]["spec"].get("podMetadata", {}).get("annotations", {})
                else:
                    annotations = urls_only["StatefulSet", NAME]["spec"]["template"]["metadata"].get("annotations", {})
                self.assertNotIn(key, annotations)
                self.assertNotIn(("Secret", secret_name), urls_only)

    def test_alertmanager_rollout_keeps_context_and_strategy_without_exposing_secret(self):
        key = "checksum/alertmanagers-configuration"
        backends = {
            "statefulset.yaml": (("StatefulSet", NAME), {"enabled": True, "config": "groups: []"}),
            "thanosruler.yaml": (RULER, operator()),
        }
        for filename, (workload, ruler) in backends.items():
            with self.subTest(workload=workload[0]):
                values = {"ruler": {
                    **ruler, "alertmanagers": [], "updateStrategy": {"type": "OnDelete", "rollingUpdate": None},
                    "podAnnotations": {key: "manual", "example.org/template": "{{ .Template.Name }}"},
                    "alertmanagersConfig": {"alertmanagers": [{
                        "static_configs": ['alerts-{{ base .Template.Name | trimSuffix ".yaml" }}:9093'],
                    }]},
                }}
                result = helm(values, "--show-only", "templates/ruler/secret.yaml")
                docs = parse(result)
                secret = ("Secret", f"{NAME}-alertmanagers-config")
                self.assertEqual(set(docs), {workload, secret})
                payload = base64.b64decode(docs[secret]["data"]["alertmanagers_config.yml"])
                self.assertIn(b"alerts-secret:9093", payload)
                spec = docs[workload]["spec"]
                self.assertEqual(spec["updateStrategy"]["type"], "OnDelete")
                self.assertIsNone(spec["updateStrategy"].get("rollingUpdate"))
                pod_meta = spec["podMetadata"] if workload == RULER else spec["template"]["metadata"]
                self.assertEqual(pod_meta["annotations"]["example.org/template"], f"thanos/templates/ruler/{filename}")
                self.assertEqual(pod_meta["annotations"][key], hashlib.sha256(payload).hexdigest())
                self.assertEqual(result.stdout.count(f"{key}:"), 1)

                path = f"templates/ruler/{filename}"
                result = helm(values, "--show-only", path)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("kind: Secret", result.stdout)
                urls_only = {"ruler": {**ruler, "alertmanagers": ["http://alerts:9093"]}}
                self.assertEqual(set(render(urls_only, "--show-only", path)), {workload})

    def test_alertmanager_secret_and_monitor_keep_their_template_context(self):
        config = {"alertmanagers": [{"static_configs": ["alerts:9093"]}]}
        docs = render({
            "ruler": operator(alertmanagers=[], alertmanagersConfig=config),
            "commonAnnotations": {"example.org/template": "{{ .Template.Name }}"},
            "metrics": {"enabled": True, "serviceMonitor": {"enabled": True}},
        })
        ref = docs[RULER]["spec"]["alertmanagersConfig"]
        secret = docs["Secret", ref["name"]]
        self.assertIn(ref["key"], secret["data"])
        for kind, resource, path in (("Secret", secret, "secret.yaml"),
                                    ("ServiceMonitor", docs["ServiceMonitor", NAME], "servicemonitor.yaml")):
            with self.subTest(kind=kind):
                self.assertEqual(resource["metadata"]["annotations"]["example.org/template"],
                                 f"thanos/templates/ruler/{path}")

    def test_ruler_evaluation_discovery_uses_the_query_service_namespace(self):
        explicit = "http://external-query:9090"
        domain = "cluster.example"
        backends = {
            "native": {"enabled": True, "config": "groups: []", "alertmanagers": ["http://alerts:9093"]},
            "operator": operator(),
        }
        for mode, ruler in backends.items():
            for override in ("", "observability"):
                for discovery in (False, True):
                    with self.subTest(mode=mode, namespace_override=override, discovery=discovery):
                        docs = render({"namespaceOverride": override, "clusterDomain": domain, "ruler": {
                            **ruler, "queries": [explicit], "dnsDiscovery": {"enabled": discovery},
                        }})
                        service = docs["Service", "preview-thanos-query"]["metadata"]
                        self.assertEqual(service["namespace"], override or "monitoring")
                        if mode == "operator":
                            endpoints = docs[RULER]["spec"]["queryEndpoints"]
                        else:
                            containers = docs["StatefulSet", NAME]["spec"]["template"]["spec"]["containers"]
                            args = next(container["args"] for container in containers if container["name"] == "ruler")
                            endpoints = [flag.removeprefix("--query=") for flag in args if flag.startswith("--query=")]
                        expected = [explicit]
                        if discovery:
                            service_dns = f"{service['name']}.{service['namespace']}.svc.{domain}"
                            expected.insert(0, f"dnssrv+_http._tcp.{service_dns}")
                        self.assertEqual(endpoints, expected)

    def test_query_config_does_not_override_shared_endpoints(self):
        no_discovery = {"enabled": False}
        result = helm({"ruler": operator(dnsDiscovery=no_discovery)})
        self.assertIn("ruler.queries or ruler.operator.spec.queryConfig", result.stderr)
        config = {"name": "query-client", "key": "query.yml"}
        spec = render({"ruler": operator({"queryConfig": config}, dnsDiscovery=no_discovery)})[RULER]["spec"]
        self.assertEqual(spec["queryConfig"], config)
        self.assertNotIn("queryEndpoints", spec)
        for shared in ({}, {"dnsDiscovery": no_discovery, "queries": ["https://query:9090"]},
                       {"dnsDiscovery": no_discovery, "queries": [""]}):
            result = helm({"ruler": operator({"queryConfig": config}, **shared)})
            self.assertIn("cannot be combined", result.stderr)
        result = helm({"ruler": operator({"queryConfig": config}, dnsDiscovery=no_discovery, queries=[9090])})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ruler.queries[0] must be an endpoint string", result.stderr)
        result = helm({"ruler": operator({"queryConfig": {"name": "missing-key"}}, dnsDiscovery=no_discovery)})
        self.assertIn("ruler.operator.spec.queryConfig requires a Secret name and key", result.stderr)

    def test_shared_workload_metadata_and_default_update_partition(self):
        docs = render({"commonLabels": {"team": "platform"}, "ruler": operator(
            statefulsetLabels={"workload": "rules"}, statefulsetAnnotations={"example.org/owner": "{{ .Release.Name }}"},
            updateStrategy={"type": "RollingUpdate", "rollingUpdate": {"partition": 0, "maxUnavailable": 1}},
        )})
        self.assertEqual(docs[RULER]["metadata"]["labels"], {"team": "platform", "workload": "rules"})
        self.assertEqual(docs[RULER]["metadata"]["annotations"], {"example.org/owner": "preview"})
        self.assertEqual(docs[RULER]["spec"]["updateStrategy"], {
            "type": "RollingUpdate", "rollingUpdate": {"maxUnavailable": 1},
        })

    def test_operator_on_delete_does_not_require_rolling_update_settings(self):
        docs = render({"ruler": operator(updateStrategy={"type": "OnDelete", "rollingUpdate": None})})
        self.assertEqual(docs[RULER]["spec"]["updateStrategy"], {"type": "OnDelete"})

    def test_only_effective_chart_managed_object_store_is_hashed(self):
        key = "checksum/objstore-configuration"
        cfg = "type: S3\nconfig:\n  bucket: first\n"
        values = {"ruler": operator(podAnnotations={"keep": "yes"}),
                  "existingObjstoreSecret": "", "objstoreConfig": cfg}
        docs = render(values)
        spec = docs[RULER]["spec"]
        ref = spec["objectStorageConfig"]
        first = spec["podMetadata"]["annotations"][key]
        self.assertIn(ref["key"], docs["Secret", ref["name"]]["data"])
        self.assertEqual(spec["podMetadata"]["annotations"]["keep"], "yes")
        changed = render({**values, "objstoreConfig": cfg.replace("first", "second")})[RULER]["spec"]
        self.assertNotEqual(changed["podMetadata"]["annotations"][key], first)
        spec = render({**values, "existingObjstoreSecret": "external", "existingObjstoreSecretItems": [
            {"path": "objstore.yml", "key": "custom"},
        ]})[RULER]["spec"]
        self.assertEqual(spec["objectStorageConfig"], {"name": "external", "key": "custom"})
        self.assertNotIn(key, spec["podMetadata"]["annotations"])

    def test_ruler_query_endpoints_must_be_a_list_of_strings(self):
        native = {"enabled": True, "config": "groups: []", "alertmanagers": ["http://alerts:9093"]}
        scalar = "http://user:scalar-password@query:9090"
        for mode, ruler in (("native", native), ("operator", operator())):
            for endpoints, message in (
                (scalar, "ruler.queries must be a list of endpoint strings"),
                (False, "ruler.queries must be a list of endpoint strings"),
                (["http://query:9090", 9090], "ruler.queries[1] must be an endpoint string"),
                ([None], "ruler.queries[0] must be an endpoint string"),
            ):
                with self.subTest(mode=mode, endpoints=endpoints):
                    result = helm({"ruler": {**ruler, "queries": endpoints}})
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(message, result.stderr)
                    self.assertNotIn("scalar-password", result.stderr)

    def test_ruler_rejects_blank_and_repeated_query_endpoints(self):
        native = {"enabled": True, "config": "groups: []", "alertmanagers": ["http://alerts:9093"]}
        first, second = "http://user:example-password@query:9090", "http://other-query:9090"
        inferred = "dnssrv+_http._tcp.preview-thanos-query.observability.svc.cluster.example"
        for mode, ruler in (("native", native), ("operator", operator())):
            for case, endpoints, message in (
                ("empty", [""], "ruler.queries[0] must not be blank"),
                ("whitespace", [first, " \t "], "ruler.queries[1] must not be blank"),
                ("repeat", [first, second, first], "ruler.queries[2] duplicates ruler.queries[0]"),
                ("discovery collision", [first, inferred], "ruler.queries[1] duplicates the automatic Query endpoint"),
            ):
                with self.subTest(mode=mode, case=case):
                    result = helm({"namespaceOverride": "observability", "clusterDomain": "cluster.example",
                                   "ruler": {**ruler, "queries": endpoints}})
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(message, result.stderr)
                    self.assertNotIn("example-password", result.stderr)
                    self.assertNotIn(inferred, result.stderr)
            docs = render({"namespaceOverride": "observability", "clusterDomain": "cluster.example",
                           "ruler": {**ruler, "queries": [inferred, "query:9090", "http://query:9090"],
                                     "dnsDiscovery": {"enabled": False}}})
            if mode == "operator":
                endpoints = docs[RULER]["spec"]["queryEndpoints"]
            else:
                args = docs["StatefulSet", NAME]["spec"]["template"]["spec"]["containers"][0]["args"]
                endpoints = [arg.removeprefix("--query=") for arg in args if arg.startswith("--query=")]
            self.assertEqual(endpoints, [inferred, "query:9090", "http://query:9090"])

    def test_ruler_only_validates_endpoints_used_to_generate_arguments(self):
        native = {"enabled": True, "config": "groups: []", "alertmanagers": ["http://alerts:9093"]}
        args = ["rule", "--query=http://manual-query:9090"]
        for endpoints in ([""], [9090]):
            for mode, ruler in (("native", native), ("operator", operator())):
                with self.subTest(mode=mode, enabled=False, endpoints=endpoints):
                    docs = render({"ruler": {**ruler, "enabled": False, "queries": endpoints}})
                    self.assertNotIn(RULER, docs)
                    self.assertNotIn(("StatefulSet", NAME), docs)
            with self.subTest(custom_args=True, endpoints=endpoints):
                docs = render({"ruler": {**native, "args": args, "queries": endpoints}})
                main = docs["StatefulSet", NAME]["spec"]["template"]["spec"]["containers"][0]
                self.assertEqual(main["args"], args)
        result = helm({"ruler": {**native, "command": ["/custom-entrypoint"], "queries": [""]}})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ruler.queries[0] must not be blank", result.stderr)

    def test_shared_lifecycle_http_hooks_keep_named_ports(self):
        hooks = {
            "preStop": {"httpGet": {"port": "http", "path": "/drain"}},
            "postStart": {"httpGet": {"port": "http", "path": "/start"}},
        }
        spec = render({"ruler": operator(lifecycleHooks=hooks)})[RULER]["spec"]
        main = next(c for c in spec["containers"] if c["name"] == "thanos-ruler")
        self.assertEqual(main["lifecycle"], hooks)

    def test_release_service_targets_only_its_operator_pods(self):
        for fullname in ("metrics-a", "metrics-b"):
            with self.subTest(fullname=fullname):
                docs = render({"fullnameOverride": fullname, "ruler": operator(
                    service={"ports": {"http": 9080, "grpc": 9081}, "additionalHeadless": True},
                    httpRoute={"enabled": True}, ingress={"enabled": True},
                ), "commonLabels": {"chpock.github.io/ruler-monitor": "not-this-release"},
                    "metrics": {"enabled": True, "serviceMonitor": {
                        "enabled": True, "selector": {"chpock.github.io/ruler-monitor": "not-this-release"},
                    }}})
                name = fullname + "-ruler"
                service = docs["Service", name]
                headless = docs["Service", name + "-headless"]
                self.assertEqual(service["spec"]["selector"]["thanos-ruler"], name)
                self.assertEqual(headless["spec"]["selector"], service["spec"]["selector"])
                backend = docs["HTTPRoute", name]["spec"]["rules"][0]["backendRefs"][0]
                self.assertEqual((backend["name"], backend["port"]), (name, 9080))
                ingress = docs["Ingress", name]["spec"]["rules"][0]["http"]["paths"][0]["backend"]["service"]
                self.assertEqual(ingress["name"], name)
                monitor = docs["ServiceMonitor", name]["spec"]
                self.assertEqual(monitor["namespaceSelector"], {"matchNames": [service["metadata"]["namespace"]]})
                self.assertEqual(monitor["endpoints"][0]["port"], "http")
                self.assertTrue(all(service["metadata"]["labels"].get(k) == v for k, v in
                                    monitor["selector"]["matchLabels"].items()))
                self.assertFalse(all(headless["metadata"]["labels"].get(k) == v for k, v in
                                     monitor["selector"]["matchLabels"].items()))
                self.assertEqual(docs["PodDisruptionBudget", name]["spec"]["selector"]["matchLabels"]["thanos-ruler"], name)

    def test_ruler_services_and_monitor_emit_unique_label_keys(self):
        component = "app.kubernetes.io/component"
        marker = "prometheus-operator/monitor"
        ruler_marker = "chpock.github.io/ruler-monitor"
        instance = "app.kubernetes.io/instance"
        common = {component: "common-component", ruler_marker: "common-marker", "custom": "common"}
        service = {component: "service-component", marker: "false", ruler_marker: "service-marker",
                   "custom": "{{ base .Template.Name }}", "service-only": "keep"}
        monitor = {component: "monitor-component", "custom": "monitor"}
        selector = {component: "other-component", marker: "false", ruler_marker: "user-marker",
                    instance: "", "custom": "{{ .Release.Name }}"}
        backends = (
            (False, {"enabled": True, "config": "groups: []", "alertmanagers": ["http://alerts:9093"]}),
            (True, operator()),
        )
        for managed, ruler in backends:
            for metrics, service_monitor in ((True, True), (False, True), (True, False)):
                with self.subTest(operator=managed, metrics=metrics, service_monitor=service_monitor):
                    result = helm({"commonLabels": common,
                                   "ruler": {**ruler, "service": {"labels": service, "additionalHeadless": True}},
                                   "metrics": {"enabled": metrics, "serviceMonitor": {
                                       "enabled": service_monitor, "labels": monitor, "selector": selector}}})
                    self.assertEqual(result.returncode, 0, result.stderr)
                    active = metrics and service_monitor
                    expected = {
                        ("Service", NAME, ".metadata.labels"): {
                            component: "ruler", marker: "true" if active else "false",
                            ruler_marker: NAME if active else None,
                            "custom": "service.yaml", "service-only": "keep",
                        },
                        ("Service", NAME + "-headless", ".metadata.labels"): {
                            component: "ruler", marker: None, ruler_marker: None,
                            "custom": "common", "service-only": None,
                        },
                    }
                    if active:
                        expected["ServiceMonitor", NAME, ".metadata.labels"] = {
                            component: "ruler", "custom": "monitor", ruler_marker: "common-marker",
                        }
                        expected["ServiceMonitor", NAME, ".spec.selector.matchLabels"] = {
                            **selector, "custom": "preview", ruler_marker: NAME,
                        }
                    for target, labels in expected.items():
                        with self.subTest(mapping=target):
                            actual = unique_yaml(result, *target)
                            for key, value in labels.items():
                                if value is None:
                                    self.assertNotIn(key, actual)
                                else:
                                    self.assertEqual(actual[key], value, key)
                    if not active:
                        self.assertNotIn(("ServiceMonitor", NAME), parse(result))

    def test_ruler_monitor_matches_main_service_with_custom_identity(self):
        instance = "app.kubernetes.io/instance"
        app = "app.kubernetes.io/name"
        native = {"enabled": True, "config": "groups: []", "alertmanagers": ["http://alerts:9093"]}
        for managed, ruler in ((False, native), (True, operator())):
            for case, common, service, selector, matches in (
                ("default", {}, {}, {}, True),
                ("service overrides", {}, {instance: "custom", app: "custom-ruler"}, {}, True),
                ("template context", {instance: '{{ trimSuffix ".yaml" (base .Template.Name) }}'}, {}, {}, True),
                ("matching explicit filter", {}, {instance: "custom"}, {instance: "custom"}, True),
                ("excluding explicit filter", {}, {}, {instance: ""}, False),
            ):
                with self.subTest(operator=managed, case=case):
                    docs = render({"commonLabels": common,
                                   "ruler": {**ruler, "service": {"labels": service}},
                                   "metrics": {"enabled": True, "serviceMonitor": {
                                       "enabled": True, "selector": selector}}})
                    labels = docs["Service", NAME]["metadata"]["labels"]
                    if case == "template context":
                        self.assertEqual(labels[instance], "service")
                    filters = docs["ServiceMonitor", NAME]["spec"]["selector"]["matchLabels"]
                    self.assertEqual(all(labels.get(k) == v for k, v in filters.items()), matches)

    def test_ruler_monitor_excludes_headless_and_neighbor_services(self):
        instance = "app.kubernetes.io/instance"
        marker = "chpock.github.io/ruler-monitor"
        neighbor = "neighbor-thanos-ruler"
        native = {"enabled": True, "config": "groups: []", "alertmanagers": ["http://alerts:9093"]}
        for managed, ruler in ((False, native), (True, operator())):
            with self.subTest(operator=managed):
                values = {"commonLabels": {instance: "shared", "prometheus-operator/monitor": "true"},
                          "query": {"enabled": False}, "queryFrontend": {"enabled": False},
                          "ruler": {**ruler, "queries": ["http://query:9090"],
                                    "service": {"additionalHeadless": True}},
                          "metrics": {"enabled": True, "serviceMonitor": {"enabled": True}}}
                neighbor_service = parse(helm(values, release="neighbor"))["Service", neighbor]
                values["commonLabels"]['{{ printf "chpock.github.io/ruler-monitor" }}'] = NAME
                docs = render(values)
                svc = docs["Service", NAME]
                headless = docs["Service", NAME + "-headless"]
                filters = docs["ServiceMonitor", NAME]["spec"]["selector"]["matchLabels"]
                matches = [s["metadata"]["name"] for s in (svc, headless, neighbor_service)
                           if all(s["metadata"]["labels"].get(k) == v for k, v in filters.items())]
                self.assertEqual(matches, [NAME])
                self.assertNotIn(marker, headless["metadata"]["labels"])

    def test_ruler_monitor_excludes_query_with_inherited_marker(self):
        marker = "chpock.github.io/ruler-monitor"
        native = {"enabled": True, "config": "groups: []", "alertmanagers": ["http://alerts:9093"]}
        for managed, ruler in ((False, native), (True, operator())):
            with self.subTest(operator=managed):
                result = helm({"ruler": ruler, "commonLabels": {'{{ printf "chpock.github.io/ruler-monitor" }}': NAME},
                               "metrics": {"enabled": True, "serviceMonitor": {"enabled": True}}})
                docs = parse(result)
                main_labels = docs["Service", NAME]["metadata"]["labels"]
                query_labels = unique_yaml(result, "Service", "preview-thanos-query", ".metadata.labels")
                self.assertEqual(query_labels[marker], NAME)
                filters = docs["ServiceMonitor", NAME]["spec"]["selector"]["matchLabels"]
                self.assertTrue(all(main_labels.get(k) == v for k, v in filters.items()))
                self.assertFalse(all(query_labels.get(k) == v for k, v in filters.items()))

    def test_ruler_monitor_endpoint_applies_each_extra_field_once(self):
        web = {"tlsConfig": {"cert": {"secret": {"name": "cert", "key": "tls.crt"}},
                             "keySecret": {"name": "cert", "key": "tls.key"}}}
        native = {"enabled": True, "config": "groups: []", "alertmanagers": ["http://alerts:9093"]}
        port = "sidecar-metrics"
        extras = {"port": port, "targetPort": 19101, "scheme": "https", "path": "/custom/metrics",
                  "interval": "45s", "scrapeTimeout": "12s", "tlsConfig": {"serverName": "metrics.example"},
                  "metricRelabelings": [], "relabelings": [{"targetLabel": "extra"}], "honorLabels": False}
        for mode, ruler, https in (("native", native, {"enabled": True, "existingSecret": "cert"}),
                                   ("operator", operator({"web": web}), {})):
            with self.subTest(mode=mode):
                result = helm({"query": {"enabled": False}, "queryFrontend": {"enabled": False}, "https": https,
                               "ruler": {**ruler, "queries": ["http://query:9090"], "service": {
                                   "extraPorts": [{"name": port, "port": 19100, "targetPort": port}]},
                                   "sidecars": [{"name": "exporter", "image": "example.invalid/exporter:1",
                                                 "ports": [{"name": port, "containerPort": 19100}]}]},
                               "metrics": {"enabled": True, "serviceMonitor": {
                                   "enabled": True, "interval": "30s", "scrapeTimeout": "10s",
                                   "metricRelabelings": [{"targetLabel": "base_metric"}],
                                   "relabelings": [{"targetLabel": "base_target"}], "extraParameters": extras}}})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(unique_yaml(result, "ServiceMonitor", NAME, ".spec.endpoints"), [extras])
                service = parse(result)["Service", NAME]
                self.assertIn(port, {p["name"] for p in service["spec"]["ports"]})

    def test_ruler_monitor_endpoint_defaults_and_native_scheme_overrides(self):
        native = {"enabled": True, "config": "groups: []", "alertmanagers": ["http://alerts:9093"]}
        tls = {"enabled": True, "existingSecret": "cert"}
        monitor = {"enabled": True, "interval": "30s", "scrapeTimeout": "10s",
                   "metricRelabelings": [{"targetLabel": "base_metric"}],
                   "relabelings": [{"targetLabel": "base_target"}]}
        expected = {"port": "http", **{k: v for k, v in monitor.items() if k != "enabled"}}
        for case, ruler, web, extras, scheme in (
            ("native default", native, {}, {}, {}),
            ("native default TLS", native, {"https": tls}, {}, {"scheme": "https"}),
            ("operator default", operator(), {}, {}, {}),
            ("operator explicit HTTP", operator(), {}, {"scheme": "http"}, {"scheme": "http"}),
            ("native external TLS", native, {"existingHttpConfigSecret": "custom-web"},
             {"scheme": "https"}, {"scheme": "https"}),
            ("native custom HTTP", native, {"https": tls,
                                            "httpConfig": {"http_server_config": {"headers": {"X-Test": "custom"}}}},
             {"scheme": "http"}, {"scheme": "http"}),
        ):
            with self.subTest(case=case):
                result = helm({**web, "query": {"enabled": False}, "queryFrontend": {"enabled": False},
                               "ruler": {**ruler, "queries": ["http://query:9090"]},
                               "metrics": {"enabled": True, "serviceMonitor": {**monitor, "extraParameters": extras}}})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(unique_yaml(result, "ServiceMonitor", NAME, ".spec.endpoints"),
                                 [{**expected, **scheme}])

    def test_ruler_monitor_selector_accepts_a_templated_mapping(self):
        selector = 'app.kubernetes.io/instance: "{{ .Release.Name }}-custom"\nError: keep\n'
        for ruler in ({"enabled": True, "config": "groups: []", "alertmanagers": ["http://alerts:9093"]},
                      operator()):
            with self.subTest(operator="operator" in ruler):
                result = helm({"ruler": ruler, "metrics": {"enabled": True, "serviceMonitor": {
                    "enabled": True, "selector": selector,
                }}})
                self.assertEqual(result.returncode, 0, result.stderr)
                labels = unique_yaml(result, "ServiceMonitor", NAME, ".spec.selector.matchLabels")
                self.assertEqual(labels["app.kubernetes.io/instance"], "preview-custom")
                self.assertEqual(labels["Error"], "keep")
                self.assertEqual(labels["prometheus-operator/monitor"], "true")

    def test_ruler_monitor_selector_accepts_a_mapping_fragment_or_null(self):
        values = {key: {"enabled": False} for key in ("query", "queryFrontend", "bucketweb", "compactor",
                                                     "storegateway", "receive", "receiveDistributor")}
        native = {"enabled": True, "config": "groups: []", "alertmanagers": ["http://alerts:9093"]}
        target = ("ServiceMonitor", NAME, ".spec.selector.matchLabels")
        for ruler in (native, operator()):
            def render_selector(selector):
                return helm({**values, "ruler": {**ruler, "queries": ["http://query:9090"]},
                             "metrics": {"enabled": True, "serviceMonitor": {"enabled": True, "selector": selector}}})

            default = unique_yaml(render_selector({}), *target)
            for selector in ('{{ "" }}', "# comment\n", "{{ `null` }}", "{}"):
                with self.subTest(operator="operator" in ruler, selector=selector):
                    result = render_selector(selector)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(unique_yaml(result, *target), default)
            for selector in ("---", "---\n{}", "Error: keep\n...", "Error: keep\n---\nother: keep",
                             "label: [", "not-a-map", '""', False, 0, [], "false", "0", "[]"):
                with self.subTest(operator="operator" in ruler, selector=selector):
                    result = render_selector(selector)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("metrics.serviceMonitor.selector must render to a YAML mapping", result.stderr)

    def test_both_services_target_the_same_named_ports_in_both_modes(self):
        native = {"enabled": True, "config": "groups: []", "alertmanagers": ["http://alerts:9093"]}
        service = {"ports": {"http": 9080, "grpc": 9081}, "additionalHeadless": True}
        for mode, ruler in (("native", native), ("operator", operator())):
            with self.subTest(mode=mode):
                docs = render({"ruler": {**ruler, "service": service}})
                if mode == "operator":
                    self.assertEqual(docs[RULER]["spec"]["portName"], "http")
                else:
                    pod = docs["StatefulSet", NAME]["spec"]["template"]["spec"]
                    self.assertEqual({p["name"] for p in pod["containers"][0]["ports"]}, {"http", "grpc"})
                for name in (NAME, NAME + "-headless"):
                    ports = docs["Service", name]["spec"]["ports"]
                    self.assertEqual([(p["name"], p["port"], p["targetPort"]) for p in ports],
                                     [("http", 9080, "http"), ("grpc", 9081, "grpc")])

    def test_operator_service_validates_the_selector_it_renders(self):
        service = {"labelSelectorsOverride": {"thanos-ruler": (
            '{{ if hasSuffix "/thanosruler.yaml" .Template.Name }}preview-thanos-ruler'
            '{{ else }}another-release{{ end }}'
        )}}
        result = helm({"ruler": operator(service=service)})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ruler.service.labelSelectorsOverride", result.stderr)
        service["labelSelectorsOverride"]["thanos-ruler"] = (
            '{{ if hasSuffix "/service.yaml" .Template.Name }}preview-thanos-ruler'
            '{{ else }}another-release{{ end }}'
        )
        self.assertEqual(render({"ruler": operator(service=service)})["Service", NAME]["spec"]["selector"],
                         {"thanos-ruler": NAME})

    def test_operator_client_service_override_does_not_narrow_headless_discovery(self):
        pod_name = "statefulset.kubernetes.io/pod-name"
        override = {"thanos-ruler": NAME, pod_name: f"thanos-ruler-{NAME}-0"}
        docs = render({"ruler": operator(service={"additionalHeadless": True, "labelSelectorsOverride": override})})
        main = docs["Service", NAME]["spec"]["selector"]
        headless = docs["Service", NAME + "-headless"]["spec"]["selector"]
        self.assertEqual(main, override)
        self.assertEqual(headless["thanos-ruler"], NAME)
        self.assertNotIn(pod_name, headless)

    def test_query_discovers_operator_ruler_service_in_release_namespace(self):
        for additional_headless in (False, True):
            with self.subTest(additional_headless=additional_headless):
                docs = render({"ruler": operator(service={"additionalHeadless": additional_headless})})
                service_name = NAME + ("-headless" if additional_headless else "")
                namespace = docs["Service", service_name]["metadata"]["namespace"]
                query = docs["Deployment", "preview-thanos-query"]["spec"]["template"]["spec"]["containers"][0]
                self.assertEqual([a for a in query["args"] if a.startswith("--endpoint=") and "ruler" in a],
                                 [f"--endpoint=dnssrv+_grpc._tcp.{service_name}.{namespace}.svc.cluster.local"])

    def test_long_ruler_names_leave_room_for_operator_rule_volumes(self):
        names = []
        for suffix in ("a", "b"):
            fullname = "metrics-" + "x" * 52 + suffix
            docs = render({"fullnameOverride": fullname, "queryFrontend": {"enabled": False}, "ruler": operator()})
            name = next(name for kind, name in docs if kind == "ThanosRuler")
            names.append(name)
            self.assertLessEqual(len(f"thanos-ruler-{name}-rulefiles-0"), 63)
            service = (fullname + "-ruler")[:63].rstrip("-")
            self.assertEqual(docs["Service", service]["spec"]["selector"]["thanos-ruler"], name)
        self.assertNotEqual(*names)

    def test_restrictive_network_policies_select_operator_ruler_and_query(self):
        policy = {"allowExternalEgress": False, "allowExternal": False}
        docs = render({"query": {"networkPolicy": policy}, "ruler": operator(networkPolicy=policy)})
        query = docs["NetworkPolicy", "preview-thanos-query"]["spec"]
        ruler = docs["NetworkPolicy", NAME]["spec"]
        self.assertEqual(ruler["podSelector"]["matchLabels"]["thanos-ruler"], NAME)
        for rules, side, label, value, port in [
            (query["ingress"], "from", "thanos-ruler", NAME, 9090),
            (ruler["egress"], "to", "app.kubernetes.io/component", "query", 9090),
            (ruler["ingress"], "from", "thanos-ruler", NAME, 10901),
        ]:
            self.assertTrue(any(
                port in [p["port"] for p in rule.get("ports", [])]
                and any(peer.get("podSelector", {}).get("matchLabels", {}).get(label) == value
                        for peer in rule.get(side, [])) for rule in rules
            ), (side, label, port))

    def test_restricted_ruler_ingress_allows_discovering_query_on_grpc(self):
        policy_key = "NetworkPolicy", NAME
        identity = ("app.kubernetes.io/name", "app.kubernetes.io/instance")
        extra = {"ports": [{"port": 8443}], "from": [{"ipBlock": {"cidr": "192.0.2.0/24"}}]}
        for managed in (False, True):
            for headless in (False, True):
                for key in identity:
                    with self.subTest(operator=managed, headless=headless, overridden_label=key):
                        ruler = operator() if managed else {
                            "enabled": True, "config": "groups: []", "alertmanagers": ["http://alerts:9093"],
                        }
                        ruler.update(
                            queries=["http://evaluation:9090"], dnsDiscovery={"enabled": False},
                            service={"additionalHeadless": headless, "ports": {"http": 29090, "grpc": 10902}},
                            networkPolicy={"allowExternal": False, "allowExternalEgress": False,
                                           "ingressNSMatchLabels": {"team": "platform"},
                                           "ingressNSPodMatchLabels": {"role": "monitoring"},
                                           "extraIngress": [extra]},
                        )
                        if not managed:
                            ruler["containerPorts"] = {"grpc": 19001}
                        values = {"namespaceOverride": "observability", "ruler": ruler,
                                  "commonLabels": dict(zip(identity, ("shared-name", "shared-instance")))}
                        query = {"podLabels": {key: "{{ .Release.Name }}-query"}}
                        automatic = render({**values, "query": query})
                        manual = render({**values, "query": {**query, "dnsDiscovery": {"enabled": False}}})
                        deployment = automatic["Deployment", "preview-thanos-query"]
                        pod = deployment["spec"]["template"]
                        selector = deployment["spec"]["selector"]["matchLabels"]
                        self.assertTrue(all(pod["metadata"]["labels"].get(k) == v for k, v in selector.items()))
                        self.assertEqual(selector[key], "preview-query")

                        service_name = NAME + ("-headless" if headless else "")
                        service = automatic["Service", service_name]
                        namespace = service["metadata"]["namespace"]
                        self.assertIn(f"--endpoint=dnssrv+_grpc._tcp.{service_name}.{namespace}.svc.cluster.local",
                                      pod["spec"]["containers"][0]["args"])
                        self.assertEqual(automatic[policy_key]["metadata"]["namespace"], namespace)
                        self.assertEqual(deployment["metadata"]["namespace"], namespace)
                        grpc = next(port for port in service["spec"]["ports"] if port["name"] == "grpc")
                        self.assertEqual(grpc["targetPort"], "grpc")
                        if not managed:
                            ports = automatic["StatefulSet", NAME]["spec"]["template"]["spec"]["containers"][0]["ports"]
                            self.assertIn({"name": "grpc", "containerPort": 19001, "protocol": "TCP"}, ports)

                        original = manual[policy_key]["spec"]
                        current = automatic[policy_key]["spec"]
                        self.assertEqual(current["egress"], original["egress"])
                        self.assertEqual(current["podSelector"], original["podSelector"])
                        self.assertIn(extra, original["ingress"])
                        expected = {"ports": [{"port": grpc["targetPort"], "protocol": "TCP"}],
                                    "from": [{"podSelector": {"matchLabels": selector}}]}
                        self.assertIn(expected, current["ingress"], "generated Ruler endpoint needs Query ingress")
                        self.assertEqual([rule for rule in current["ingress"] if rule != expected], original["ingress"])
                        self.assertEqual(current["ingress"].count(expected), 1)

    def test_ruler_query_ingress_respects_identity_and_discovery_switches(self):
        policy_key = "NetworkPolicy", NAME
        instance = "app.kubernetes.io/instance"
        for managed in (False, True):
            base = operator() if managed else {"enabled": True, "config": "groups: []",
                                               "alertmanagers": ["http://alerts:9093"]}
            ruler = {**base, "queries": ["http://evaluation:9090"], "networkPolicy": {"allowExternal": False}}
            labels = {"commonLabels": {instance: "shared-instance"}}
            baseline = render({**labels, "ruler": ruler, "query": {"dnsDiscovery": {"enabled": False}}})
            original = baseline[policy_key]["spec"]["ingress"]
            custom = {"podLabels": {instance: "custom-query"}}
            for case, query, ruler_overrides in (
                ("shared identity", {"podLabels": {"team": "evaluation"}}, {}),
                ("same effective instance",
                 {"podLabels": {instance: '{{ index .Values.commonLabels "app.kubernetes.io/instance" }}'}}, {}),
                ("discovery disabled", {**custom, "dnsDiscovery": {"enabled": False},
                                        "stores": ["external-ruler:10901"]}, {}),
                ("explicit args", {**custom, "args": ["query", "--endpoint=external-ruler:10901"]}, {}),
                ("query disabled", {**custom, "enabled": False}, {}),
                ("ingress unrestricted", custom, {"networkPolicy": {"allowExternal": True}}),
                ("policy disabled", custom, {"networkPolicy": {"enabled": False, "allowExternal": False}}),
                ("ruler disabled", custom, {"enabled": False}),
            ):
                with self.subTest(operator=managed, case=case):
                    docs = render({**labels, "query": query, "ruler": {**ruler, **ruler_overrides}})
                    if case in ("policy disabled", "ruler disabled"):
                        self.assertNotIn(policy_key, docs)
                    elif case == "ingress unrestricted":
                        self.assertEqual(docs[policy_key]["spec"]["ingress"], [{"ports": original[0]["ports"]}])
                    else:
                        self.assertEqual(docs[policy_key]["spec"]["ingress"], original)


    def test_restricted_ruler_egress_selects_the_destination_pods(self):
        name = "app.kubernetes.io/name"
        instance = "app.kubernetes.io/instance"
        component = "app.kubernetes.io/component"
        label_cases = (
            ("defaults", {}, {}, {}, {}),
            ("separate", {}, {name: "rules", instance: "rules-instance"},
             {name: "evaluation", instance: "query-instance"}, {name: "frontend", instance: "frontend-instance"}),
            ("overrides", {name: "shared-name", instance: "shared-instance"}, {},
             {name: "{{ .Release.Name }}-evaluation"}, {instance: "frontend-instance"}),
        )
        for backend in (False, True):
            for case, common, ruler_labels, query_labels, frontend_labels in label_cases:
                docs = render({
                    "commonLabels": common, "namespaceOverride": "observability",
                    "ruler": {"enabled": True, "operator": {"enabled": backend},
                              "config": "" if backend else "groups: []", "podLabels": ruler_labels,
                              "alertmanagers": ["http://alerts:9093"], "networkPolicy": {"allowExternalEgress": False}},
                    "query": {"podLabels": query_labels, "containerPorts": {"http": 19090, "grpc": 19091},
                              "service": {"ports": {"http": 29090}}, "serviceGrpc": {"ports": {"grpc": 29091}}},
                    "queryFrontend": {"enabled": True, "podLabels": frontend_labels,
                                      "containerPorts": {"http": 39090}, "service": {"ports": {"http": 49090}}},
                })
                policy = docs["NetworkPolicy", NAME]
                pods = {c: docs["Deployment", f"preview-thanos-{c}"] for c in ("query", "query-frontend")}
                for target, deployment in pods.items():
                    with self.subTest(operator=backend, labels=case, target=target):
                        selector = deployment["spec"]["selector"]["matchLabels"]
                        self.assertEqual(policy["metadata"]["namespace"], deployment["metadata"]["namespace"])
                        labels = deployment["spec"]["template"]["metadata"]["labels"]
                        self.assertTrue(all(labels.get(k) == v for k, v in selector.items()))
                        rules = [rule for rule in policy["spec"]["egress"] if any(
                            peer.get("podSelector", {}).get("matchLabels", {}).get(component) == target
                            for peer in rule.get("to", []))]
                        self.assertEqual(len(rules), 1)
                        self.assertEqual(rules[0]["to"], [{"podSelector": {"matchLabels": selector}}])
                        workload = deployment["spec"]["template"]["spec"]["containers"][0]
                        service_names = [f"preview-thanos-{target}"]
                        if target == "query":
                            service_names.append("preview-thanos-query-grpc")
                        ports = [p["containerPort"] for p in workload["ports"] if p["name"] in ("http", "grpc")]
                        ports.extend(p["port"] for svc in service_names for p in docs["Service", svc]["spec"]["ports"])
                        self.assertCountEqual([(p["port"], p.get("protocol", "TCP")) for p in rules[0]["ports"]],
                                              [(port, "TCP") for port in ports])

    def test_ruler_egress_respects_policy_and_destination_switches(self):
        for backend in (False, True):
            for enabled, allow_all, query, frontend in (
                (False, False, True, True), (True, True, True, True),
                (True, False, False, True), (True, False, True, False), (True, False, False, False),
            ):
                with self.subTest(operator=backend, enabled=enabled, allow_all=allow_all, query=query, frontend=frontend):
                    docs = render({
                        "ruler": {"enabled": True, "operator": {"enabled": backend},
                                  "config": "" if backend else "groups: []", "queries": ["http://external-query:9090"],
                                  "alertmanagers": ["http://alerts:9093"],
                                  "networkPolicy": {"enabled": enabled, "allowExternalEgress": allow_all}},
                        "query": {"enabled": query}, "queryFrontend": {"enabled": frontend},
                    })
                    if not enabled:
                        self.assertNotIn(("NetworkPolicy", NAME), docs)
                        continue
                    egress = docs["NetworkPolicy", NAME]["spec"]["egress"]
                    if allow_all:
                        self.assertEqual(egress, [{}])
                        continue
                    peers = {peer.get("podSelector", {}).get("matchLabels", {}).get("app.kubernetes.io/component")
                             for rule in egress for peer in rule.get("to", [])}
                    targets = {component for component, active in (("query", query), ("query-frontend", frontend))
                               if active}
                    self.assertEqual(peers & {"query", "query-frontend"}, targets)

    def test_restricted_query_egress_allows_only_discovered_ruler_grpc(self):
        query_name = "preview-thanos-query"
        policy_key = "NetworkPolicy", query_name
        instance = "app.kubernetes.io/instance"
        extra = {"ports": [{"port": 8443}], "to": [{"ipBlock": {"cidr": "192.0.2.0/24"}}]}

        def ruler_identity(docs, name, managed):
            if managed:
                cr = docs["ThanosRuler", name]
                # Prometheus Operator assigns these two labels to the generated Pods.
                selector = {"app.kubernetes.io/name": "thanos-ruler", "thanos-ruler": cr["metadata"]["name"]}
                labels = {**cr["spec"].get("podMetadata", {}).get("labels", {}), **selector}
                return selector, labels
            sts = docs["StatefulSet", name]["spec"]
            return sts["selector"]["matchLabels"], sts["template"]["metadata"]["labels"]

        for managed in (False, True):
            ruler = operator() if managed else {
                "enabled": True, "config": "groups: []", "alertmanagers": ["http://alerts:9093"],
            }
            foreign = parse(helm({"namespaceOverride": "observability", "ruler": {
                **ruler, "podLabels": {"team": "rules"},
            }}, release="another"))
            _, other_labels = ruler_identity(foreign, "another-thanos-ruler", managed)
            for headless in (False, True):
                for custom in (False, True):
                    with self.subTest(operator=managed, headless=headless, custom=custom):
                        service = {"additionalHeadless": headless}
                        if custom:
                            override = {"team": "rules"}
                            if managed:
                                override["thanos-ruler"] = NAME
                            service = {**service, "ports": {"http": 29090, "grpc": 10902},
                                       "labelSelectorsOverride": override}
                        ruler_values = {**ruler, "service": service, "networkPolicy": {"enabled": not custom}}
                        if custom:
                            ruler_values["podLabels"] = {"team": "rules"}
                            if not managed:
                                ruler_values["podLabels"][instance] = "custom-ruler"
                                ruler_values["containerPorts"] = {"grpc": 19001}
                        query = {"podLabels": {instance: "query-only"} if custom else {},
                                 "networkPolicy": {"allowExternalEgress": False, "extraEgress": [extra]}}
                        values = {"namespaceOverride": "observability", "ruler": ruler_values}
                        docs = render({**values, "query": query})
                        manual = render({**values, "query": {**query, "dnsDiscovery": {"enabled": False},
                                                           "stores": ["external-ruler:10901"]}})

                        service_name = NAME + ("-headless" if headless else "")
                        destination = docs["Service", service_name]
                        namespace = destination["metadata"]["namespace"]
                        selector, labels = ruler_identity(docs, NAME, managed)
                        self.assertTrue(all(labels.get(k) == v for k, v in destination["spec"]["selector"].items()))
                        service_port = next(p for p in destination["spec"]["ports"] if p["name"] == "grpc")
                        self.assertEqual(service_port["targetPort"], "grpc")
                        if not managed:
                            pod = docs["StatefulSet", NAME]["spec"]["template"]["spec"]
                            grpc = next(p for p in pod["containers"][0]["ports"] if p["name"] == "grpc")
                            self.assertEqual(grpc["containerPort"], 19001 if custom else 10901)

                        deployment = docs["Deployment", query_name]
                        args = deployment["spec"]["template"]["spec"]["containers"][0]["args"]
                        self.assertIn(f"--endpoint=dnssrv+_grpc._tcp.{service_name}.{namespace}.svc.cluster.local", args)
                        self.assertEqual(docs[policy_key]["metadata"]["namespace"], namespace)
                        only_chart_egress = manual[policy_key]["spec"]["egress"]
                        egress = docs[policy_key]["spec"]["egress"]
                        added = [rule for rule in egress if rule not in only_chart_egress]
                        self.assertEqual(len(added), 1, "automatic discovery needs one Ruler egress rule")
                        rule = added[0]
                        self.assertEqual([r for r in egress if r is not rule], only_chart_egress)
                        self.assertIn(extra, only_chart_egress)
                        self.assertEqual(docs[policy_key]["spec"]["ingress"], manual[policy_key]["spec"]["ingress"])
                        self.assertEqual([(p["port"], p.get("protocol", "TCP")) for p in rule["ports"]],
                                         [(service_port["targetPort"], "TCP")])
                        self.assertEqual(rule["to"], [{"podSelector": {"matchLabels": selector}}])
                        self.assertTrue(all(labels.get(k) == v for k, v in selector.items()))
                        query_labels = deployment["spec"]["template"]["metadata"]["labels"]
                        for unrelated in (other_labels, query_labels):
                            self.assertFalse(all(unrelated.get(k) == v for k, v in selector.items()))

    def test_query_ruler_egress_respects_policy_and_ruler_switches(self):
        policy = "NetworkPolicy", "preview-thanos-query"
        restrictive = {"networkPolicy": {"allowExternalEgress": False}}
        without_ruler = render({"query": restrictive})[policy]["spec"]["egress"]
        for ruler in (operator(), {"enabled": True, "config": "groups: []", "alertmanagers": ["http://alerts:9093"]}):
            for case, query in (
                ("query disabled", {**restrictive, "enabled": False}),
                ("policy disabled", {"networkPolicy": {"enabled": False, "allowExternalEgress": False}}),
                ("allow all", {"networkPolicy": {"allowExternalEgress": True}}),
                ("manual discovery", {**restrictive, "dnsDiscovery": {"enabled": False},
                                      "stores": ["external-ruler:10901"]}),
                ("ruler disabled", restrictive),
            ):
                with self.subTest(operator="operator" in ruler, case=case):
                    docs = render({"query": query, "ruler": {**ruler, "enabled": case != "ruler disabled",
                                                            "queries": ["http://external-query:9090"]}})
                    if case in ("query disabled", "policy disabled"):
                        self.assertNotIn(policy, docs)
                    else:
                        expected = [{}] if case == "allow all" else without_ruler
                        self.assertEqual(docs[policy]["spec"]["egress"], expected)


    def test_incompatible_native_inputs_fail_with_value_path(self):
        for path, values in [
            ("ruler.config", {"config": "groups: []"}),
            ("ruler.autoscaling.enabled", {"autoscaling": {"enabled": True}}),
            ("ruler.containerPorts.http", {"containerPorts": {"http": 3000}}),
            ("ruler.persistence.existingClaim", {"persistence": {"existingClaim": "old-data"}}),
            ("ruler.ruleFile", {"ruleFile": "/native/*.yml"}),
            ("ruler.args", {"args": ["rule"]}),
        ]:
            with self.subTest(path=path):
                result = helm({"ruler": operator(**values)})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(path, result.stderr)
        self.assertIn("listenLocal", helm({"ruler": operator({"listenLocal": True})}).stderr)

    def test_operator_init_containers_and_sidecars_do_not_replace_managed_containers(self):
        init = {"name": "{{ .Release.Name }}-setup", "image": "example/setup"}
        sidecar = {"name": "helper", "image": "example/helper"}
        spec = render({"ruler": operator(initContainers=[init], sidecars=[sidecar])})[RULER]["spec"]
        self.assertEqual(spec["initContainers"], [{**init, "name": "preview-setup"}])
        self.assertIn(sidecar, spec["containers"])
        for field in ("initContainers", "sidecars"):
            for name in ("thanos-ruler", "config-reloader"):
                with self.subTest(field=field, name=name):
                    container = {"name": f'{{{{ print "{name}" }}}}', "image": "example/helper"}
                    result = helm({"ruler": operator(**{field: [container]})})
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(f"ruler.{field} uses reserved Operator container name {name}", result.stderr)

    def test_operator_grpc_tls_requires_mounted_certificate_and_key(self):
        config = {"certFile": "/tls/tls.crt", "keyFile": "/tls/tls.key", "minVersion": "TLS12"}
        spec = render({"ruler": operator({"grpcServerTlsConfig": config})})[RULER]["spec"]
        self.assertEqual(spec["grpcServerTlsConfig"], config)
        for tls, expected in (
            ({"cert": {"secret": {"name": "certs", "key": "tls.crt"}}}, "certFile and keyFile"),
            ({**config, "keySecret": {"name": "certs", "key": "tls.key"}}, "keySecret"),
            ({**config, "keyFile": ""}, "certFile and keyFile"),
            ({**config, "curves": ["X25519"]}, "Thanos >= 0.42.0"),
        ):
            with self.subTest(tls=tls):
                result = helm({"ruler": operator({"grpcServerTlsConfig": tls})})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expected, result.stderr)

    def test_null_operator_version_uses_chart_app_version(self):
        spec = render({"ruler": operator({"version": None})})[RULER]["spec"]
        self.assertEqual(spec["version"], "0.39.2")

    def test_operator_web_types_report_the_invalid_value_path(self):
        marker = "not-a-web-config"
        invalid = (marker, [marker], False, 0, "", [])
        for alert_config, monitor in ((False, False), (True, False), (True, True)):
            alerts = ({"alertmanagers": [], "alertmanagersConfig": {"alertmanagers": [
                {"static_configs": ["alerts:9093"]},
            ]}} if alert_config else {})
            metrics = {"enabled": monitor, "serviceMonitor": {"enabled": monitor}}
            for value in invalid:
                for path, web in (("web", value), ("web.tlsConfig", {"tlsConfig": value})):
                    with self.subTest(alert_config=alert_config, monitor=monitor, path=path, value=value):
                        result = helm({"ruler": operator({"web": web}, **alerts), "metrics": metrics})
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn(f"ruler.operator.spec.{path} must be a mapping", result.stderr)
                        self.assertNotIn("can't evaluate field", result.stderr)
                        self.assertNotIn(marker, result.stderr)

    def test_operator_web_type_error_precedes_service_monitor_scheme_check(self):
        for tls, scheme in (("invalid", "http"), (False, "https")):
            with self.subTest(tls=tls, scheme=scheme):
                result = helm({
                    "ruler": operator({"web": {"tlsConfig": tls}}, alertmanagers=[],
                                      alertmanagersConfig={"alertmanagers": [{"static_configs": ["alerts:9093"]}]}),
                    "metrics": {"enabled": True, "serviceMonitor": {"enabled": True,
                                "extraParameters": {"scheme": scheme}}},
                })
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("ruler.operator.spec.web.tlsConfig must be a mapping", result.stderr)
                self.assertNotIn("metrics.serviceMonitor.extraParameters.scheme", result.stderr)


    def test_operator_web_preserves_optional_mappings_and_listener_scheme(self):
        tls = {"cert": {"secret": {"name": "cert", "key": "tls.crt"}},
               "keySecret": {"name": "cert", "key": "tls.key"}}
        metrics = {"enabled": True, "serviceMonitor": {"enabled": True}}
        for fields, scheme in (
            ({}, "http"), ({"web": None}, "http"), ({"web": {}}, "http"),
            ({"web": {"httpConfig": {"http2": False}}}, "http"),
            ({"web": {"tlsConfig": None}}, "http"), ({"web": {"tlsConfig": {}}}, "http"),
            ({"web": {"tlsConfig": tls}}, "https"),
        ):
            with self.subTest(fields=fields):
                docs = render({"ruler": operator(fields), "metrics": metrics})
                spec = docs[RULER]["spec"]
                if fields.get("web") is None:
                    self.assertNotIn("web", spec)
                else:
                    self.assertEqual(spec["web"], fields["web"])
                main = next(c for c in spec["containers"] if c["name"] == "thanos-ruler")
                self.assertEqual(main["readinessProbe"]["httpGet"]["scheme"], scheme.upper())
                monitor = docs["ServiceMonitor", NAME]["spec"]["endpoints"][0]
                self.assertEqual(monitor.get("scheme", "http"), scheme)

    def test_operator_web_types_are_ignored_without_an_operator_ruler(self):
        metrics = {"enabled": True, "serviceMonitor": {"enabled": True}}
        for mode, native, enabled in (("native", True, True), ("disabled", False, False)):
            for web in ("invalid", {"tlsConfig": "invalid"}):
                with self.subTest(mode=mode, web=web):
                    ruler = operator({"web": web}, enabled=enabled)
                    if native:
                        ruler["config"] = "groups: []"
                        ruler["operator"]["enabled"] = False
                    docs = render({"ruler": ruler, "metrics": metrics})
                    self.assertNotIn(RULER, docs)
                    self.assertEqual(("StatefulSet", NAME) in docs, native)
                    self.assertEqual(("ServiceMonitor", NAME) in docs, native)


    def test_tls_query_requires_explicit_address_and_operator_web_configuration(self):
        tls = {"enabled": True, "existingSecret": "query-certs"}
        web = {"tlsConfig": {"cert": {"secret": {"name": "cert", "key": "tls.crt"}},
                             "keySecret": {"name": "cert", "key": "tls.key"}}}
        for secret in ({"autoGenerated": True}, {"existingSecret": "query-certs"}):
            with self.subTest(secret=secret):
                result = helm({"https": {"enabled": True, **secret}, "ruler": operator({"web": web})})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("ruler.queries or ruler.operator.spec.queryConfig", result.stderr)
        endpoints = ["https://preview-thanos-query.monitoring.svc.cluster.local:9090"]
        no_tls = helm({"https": tls, "ruler": operator(queries=endpoints)})
        self.assertNotEqual(no_tls.returncode, 0)
        self.assertIn("web.tlsConfig", no_tls.stderr)
        docs = render({"https": tls, "ruler": operator({"web": web, "routePrefix": "/rules"}, queries=endpoints),
                       "metrics": {"enabled": True, "serviceMonitor": {"enabled": True}}})
        self.assertEqual(docs[RULER]["spec"]["queryEndpoints"], endpoints)
        self.assertEqual(docs["ServiceMonitor", NAME]["spec"]["endpoints"][0]["scheme"], "https")
        main = next(c for c in docs[RULER]["spec"]["containers"] if c["name"] == "thanos-ruler")
        self.assertEqual(main["readinessProbe"]["httpGet"], {"port": "http", "path": "/-/ready", "scheme": "HTTPS"})
        for policy in ("RequireAnyClientCert", "RequireClientCert", "RequireAndVerifyClientCert"):
            with self.subTest(policy=policy):
                tls_config = {**web["tlsConfig"], "clientAuthType": policy}
                result = helm({"ruler": operator({"web": {"tlsConfig": tls_config}})})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("config-reloader", result.stderr)
        result = helm({"ruler": operator({"web": web}), "metrics": {"enabled": True, "serviceMonitor": {
            "enabled": True, "extraParameters": {"scheme": "http"},
        }}})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("metrics.serviceMonitor.extraParameters.scheme", result.stderr)

    def test_tls_query_accepts_an_explicit_client_config_secret(self):
        web = {"tlsConfig": {"cert": {"secret": {"name": "cert", "key": "tls.crt"}},
                             "keySecret": {"name": "cert", "key": "tls.key"}}}
        https = {"enabled": True, "existingSecret": "query-certs", "extraTlsServerConfig": {
            "client_auth_type": "RequireAndVerifyClientCert",
        }}
        config = {"name": "query-client", "key": "query.yml"}
        spec = render({"https": https, "ruler": operator({"web": web, "queryConfig": config})})[RULER]["spec"]
        self.assertEqual(spec["queryConfig"], config)
        self.assertNotIn("queryEndpoints", spec)

    def test_native_ruler_skips_automatic_query_for_custom_web_configuration(self):
        for web in (
            {"https": {"enabled": True, "existingSecret": "query-certs"}},
            {"auth": {"basicAuthUsers": {"example": "test-password"}}},
            {"httpConfig": "http_server_config:\n  headers:\n    X-Content-Type-Options: nosniff\n"},
            {"existingHttpConfigSecret": "query-web"},
        ):
            with self.subTest(web=list(web)):
                ruler = {"enabled": True, "config": "groups: []", "alertmanagers": ["http://alerts:9093"]}
                result = helm({**web, "ruler": ruler})
                with self.subTest(explicit=False):
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("automatic Query discovery", result.stderr)
                    self.assertIn("ruler.queries", result.stderr)
                    self.assertIn("ruler.extraFlags", result.stderr)
                with self.subTest(explicit=True):
                    addresses = ["https://query.example.test:9443/path", "http://other.example.test:9090"]
                    docs = render({**web, "ruler": {**ruler, "queries": addresses}})
                    pod = docs["StatefulSet", NAME]["spec"]["template"]["spec"]
                    query_args = [arg for arg in pod["containers"][0]["args"] if arg.startswith("--query=")]
                    self.assertEqual(query_args, [f"--query={address}" for address in addresses])

    def test_native_ruler_keeps_user_supplied_query_client_configuration(self):
        tls = {"enabled": True, "existingSecret": "query-certs"}
        ruler = {"enabled": True, "config": "groups: []", "alertmanagers": ["http://alerts:9093"]}
        mount = {"name": "query-client", "mountPath": "/query-client", "readOnly": True}
        volume = {"name": "query-client", "secret": {"secretName": "query-client"}}
        flag = "--query.config-file=/query-client/query.yml"
        for dns_discovery in (True, False):
            for custom_args in (True, False):
                with self.subTest(dns_discovery=dns_discovery, custom_args=custom_args):
                    args = {"args": ["rule", flag]} if custom_args else {"extraFlags": [flag]}
                    docs = render({"https": tls, "ruler": {**ruler, **args, "dnsDiscovery": {"enabled": dns_discovery},
                                   "extraVolumeMounts": [mount], "extraVolumes": [volume]}})
                    pod = docs["StatefulSet", NAME]["spec"]["template"]["spec"]
                    self.assertIn(volume, pod["volumes"])
                    main = pod["containers"][0]
                    self.assertIn(mount, main["volumeMounts"])
                    if custom_args:
                        self.assertEqual(main["args"], ["rule", flag])
                    else:
                        self.assertEqual([arg for arg in main["args"] if arg.startswith(("--query=", "--query.config"))],
                                         [flag])

    def test_custom_probe_cannot_use_wrong_scheme_on_ruler_listener(self):
        web = {"tlsConfig": {"cert": {"secret": {"name": "cert", "key": "tls.crt"}},
                             "keySecret": {"name": "cert", "key": "tls.key"}}}
        for settings, expected, wrong in (({}, "HTTP", "HTTPS"), ({"web": web}, "HTTPS", "HTTP")):
            for port in ("http", 10902):
                with self.subTest(scheme=expected, port=port):
                    probe = {"httpGet": {"path": "/-/ready", "port": port, "scheme": wrong}}
                    values = {"ruler": operator(settings, customReadinessProbe=probe)}
                    result = helm(values)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(f"ruler.customReadinessProbe.httpGet.scheme must be {expected}", result.stderr)
                    probe["httpGet"]["scheme"] = expected
                    spec = render(values)[RULER]["spec"]
                    main = next(c for c in spec["containers"] if c["name"] == "thanos-ruler")
                    self.assertEqual(main["readinessProbe"]["httpGet"], probe["httpGet"])


class AlertLinkRenderContracts(unittest.TestCase):
    def ruler(self, managed, spec=None, **values):
        config = {"queries": ["http://evaluation.example.test:9090"], "dnsDiscovery": {"enabled": False}, **values}
        if managed:
            return operator(spec, **config)
        return {"enabled": True, "config": "groups: []", "alertmanagers": ["http://alerts:9093"], **config}

    def assert_alert_links(self, docs, managed, expected, *, query_enabled=True):
        def flags(doc):
            args = doc["spec"]["template"]["spec"]["containers"][0]["args"]
            return [arg for arg in args if arg.startswith("--alert.query-url=")]

        args = [] if expected is None else [f"--alert.query-url={expected}"]
        deployments = [doc for (kind, _), doc in docs.items() if kind == "Deployment"
                       and doc["metadata"]["labels"].get("app.kubernetes.io/component") == "query"]
        self.assertEqual(len(deployments), int(query_enabled))
        if query_enabled:
            with self.subTest(consumer="Query"):
                self.assertEqual(flags(deployments[0]), args)
        with self.subTest(consumer="Ruler"):
            if managed:
                spec, = (doc["spec"] for (kind, _), doc in docs.items() if kind == "ThanosRuler")
                if expected is None:
                    self.assertNotIn("alertQueryUrl", spec)
                else:
                    self.assertEqual(spec["alertQueryUrl"], expected)
            else:
                workload, = (doc for (kind, _), doc in docs.items() if kind == "StatefulSet"
                             and doc["metadata"]["labels"].get("app.kubernetes.io/component") == "ruler")
                self.assertEqual(flags(workload), args)

    def test_default_alert_link_uses_the_actual_service_and_generated_scheme(self):
        tls = {"enabled": True, "existingSecret": "query-certs"}
        web = {"tlsConfig": {"cert": {"secret": {"name": "cert", "key": "tls.crt"}},
                             "keySecret": {"name": "cert", "key": "tls.key"}}}
        cases = (
            ("HTTP", {}, "http"),
            ("long name", {"fullnameOverride": "x" * 61}, "http"),
            ("chart HTTPS", {"https": tls}, "https"),
        )
        auth = ("chart Basic Auth", {"auth": {"basicAuthUsers": {"viewer": "test-password"}}}, "http")
        for managed in (False, True):
            for case, extra, scheme in cases + (() if managed else (auth,)):
                with self.subTest(operator=managed, case=case):
                    docs = render({**extra, "namespaceOverride": "observability", "clusterDomain": "cluster.example",
                                   "queryFrontend": {"enabled": False}, "query": {"service": {"ports": {"http": 19100}}},
                                   "ruler": self.ruler(managed, {"web": web} if scheme == "https" else None)})
                    query, = (doc for (kind, _), doc in docs.items() if kind == "Deployment")
                    service = docs["Service", query["metadata"]["name"]]
                    meta = service["metadata"]
                    port, = (p["port"] for p in service["spec"]["ports"] if p["name"] == "http")
                    url = f"{scheme}://{meta['name']}.{meta['namespace']}.svc.cluster.example:{port}"
                    self.assert_alert_links(docs, managed, url)

    def test_omit_default_alert_link_without_chart_query_or_known_web_settings(self):
        custom_args = ["query", "--http-address=0.0.0.0:9090"]
        cases = (
            ("Query disabled", {"query": {"enabled": False}}, False),
            ("Service settings removed", {"query": {"enabled": False, "service": None}}, False),
            ("custom Query args", {"query": {"args": custom_args}}, True),
        )
        custom_web = (
            ("inline web configuration replaces chart TLS",
             {"https": {"enabled": True, "existingSecret": "query-certs"},
              "httpConfig": "http_server_config:\n  headers:\n    X-Content-Type-Options: nosniff\n"}, True),
            ("existing web Secret", {"existingHttpConfigSecret": "query-web"}, True),
        )
        for managed in (False, True):
            for case, extra, query_enabled in cases + (() if managed else custom_web):
                with self.subTest(operator=managed, case=case):
                    docs = render({**extra, "ruler": self.ruler(managed), "queryFrontend": {"enabled": False}})
                    self.assert_alert_links(docs, managed, None, query_enabled=query_enabled)
                    if case == "custom Query args":
                        args = docs["Deployment", "preview-thanos-query"]["spec"]["template"]["spec"]["containers"][0]["args"]
                        self.assertEqual(args, custom_args)

    def test_frontend_and_explicit_alert_links_preserve_precedence(self):
        ingress = {"enabled": True, "hostname": "ingress.example.test", "tls": True,
                   "overrideAlertQueryURL": True}
        route = {"enabled": True, "hostnames": ["route.example.test"]}
        for managed in (False, True):
            ruler = self.ruler(managed, queryURL="https://{{ .Release.Name }}.example.test/thanos")
            for case, extra, expected, query_enabled in (
                ("route", {"queryFrontend": {"httpRoute": route, "ingress": ingress}}, "https://route.example.test", True),
                ("ingress", {"queryFrontend": {"ingress": ingress}}, "https://ingress.example.test", True),
                ("explicit before fallback", {"queryFrontend": {"enabled": False}}, "https://preview.example.test/thanos", True),
                ("explicit, no Query", {"queryFrontend": {"enabled": False}, "query": {"enabled": False, "service": None}},
                 "https://preview.example.test/thanos", False),
            ):
                with self.subTest(operator=managed, case=case):
                    docs = render({**extra, "ruler": ruler})
                    self.assert_alert_links(docs, managed, expected, query_enabled=query_enabled)
        url = "https://query.example.test/thanos"
        docs = render({"httpConfig": {"http_server_config": {"headers": {"X-Test": "custom"}}},
                       "queryFrontend": {"enabled": False}, "ruler": self.ruler(False, queryURL=url)})
        self.assert_alert_links(docs, False, url)

    def test_route_alert_link_uses_first_concrete_hostname_before_templates(self):
        for managed in (False, True):
            for case, hosts, route_hosts in (
                ("skip wildcard", ["*.example.test", "first.example.test", "second.example.test"],
                 ["*.example.test", "first.example.test", "second.example.test"]),
                ("preserve literal before template", ["first.example.test", "{{ .Release.Name }}.example.test"],
                 ["first.example.test", "preview.example.test"]),
            ):
                with self.subTest(operator=managed, case=case):
                    docs = render({"queryFrontend": {"httpRoute": {"enabled": True, "hostnames": hosts}},
                                   "ruler": self.ruler(managed, queryURL="https://fallback.example.test")})
                    route = docs["HTTPRoute", "preview-thanos-query-frontend"]
                    self.assertEqual(route["spec"]["hostnames"], route_hosts)
                    self.assert_alert_links(docs, managed, "https://first.example.test")

    def test_route_without_literal_candidate_preserves_other_alert_link_sources(self):
        ingress = {"enabled": True, "hostname": "ingress.example.test", "tls": True,
                   "overrideAlertQueryURL": True}
        explicit = "https://explicit.example.test"
        internal = "http://preview-thanos-query.monitoring.svc.cluster.local:9090"
        for managed in (False, True):
            for case, hosts, route_hosts, use_ingress, query_url, query_enabled, expected in (
                ("empty to Ingress", [], [], True, explicit, True, "https://ingress.example.test"),
                ("null to internal", None, None, False, "", True, internal),
                ("wildcard to explicit", ["*.example.test"], ["*.example.test"], False, explicit, True, explicit),
                ("template to internal", ["{{ .Release.Name }}.example.test"], ["preview.example.test"],
                 False, "", True, internal),
                ("conditional before literal", ["{{ if false }}ignored.example.test", "removed.example.test",
                                                "{{ end }}actual.example.test"], ["actual.example.test"],
                 False, explicit, True, explicit),
                ("no other source", [], [], False, "", False, None),
            ):
                with self.subTest(operator=managed, case=case):
                    frontend = {"httpRoute": {"enabled": True, "hostnames": hosts}}
                    if use_ingress:
                        frontend["ingress"] = ingress
                    docs = render({"queryFrontend": frontend, "query": {"enabled": query_enabled},
                                   "ruler": self.ruler(managed, queryURL=query_url)})
                    route = docs["HTTPRoute", "preview-thanos-query-frontend"]
                    self.assertEqual(route["spec"].get("hostnames"), route_hosts)
                    self.assert_alert_links(docs, managed, expected, query_enabled=query_enabled)


class NamespaceRenderContracts(unittest.TestCase):
    domain = "cluster.example"

    @staticmethod
    def main_container(workload):
        return workload["spec"]["template"]["spec"]["containers"][0]

    def service_dns(self, service):
        meta = service["metadata"]
        return f"{meta['name']}.{meta['namespace']}.svc.{self.domain}"

    def query_endpoints(self, docs):
        args = self.main_container(docs["Deployment", "preview-thanos-query"])["args"]
        return [arg for arg in args if arg.startswith(("--endpoint=", "--endpoint-group="))]

    def test_query_discovers_ruler_and_receive_services(self):
        native = {"enabled": True, "config": "groups: []", "alertmanagers": ["http://alerts:9093"]}
        explicit = "--endpoint=external-query:10901"
        for ruler in (native, operator()):
            for headless, discovery in ((False, True), (True, True), (True, False)):
                with self.subTest(operator="operator" in ruler, headless=headless, discovery=discovery):
                    service = {"additionalHeadless": headless}
                    docs = render({
                        "namespaceOverride": "observability", "clusterDomain": self.domain,
                        "ruler": {**ruler, "service": service}, "receive": {"enabled": True, "service": service},
                        "query": {"stores": ["external-query:10901"], "dnsDiscovery": {
                            "enabled": discovery, "sidecarsService": "prometheus", "sidecarsNamespace": "prom-metrics",
                        }},
                    })
                    expected = [explicit]
                    if discovery:
                        expected.append(f"--endpoint=dnssrv+_grpc._tcp.prometheus.prom-metrics.svc.{self.domain}")
                        for component in ("ruler", "receive"):
                            name = f"preview-thanos-{component}" + ("-headless" if headless else "")
                            svc = docs["Service", name]
                            self.assertEqual(svc["metadata"]["namespace"], "observability")
                            expected.append(f"--endpoint=dnssrv+_grpc._tcp.{self.service_dns(svc)}")
                    self.assertCountEqual(self.query_endpoints(docs), expected)

    def test_query_discovers_store_gateway_services(self):
        cases = (
            # sharded, headless, discovery, endpoint group
            (False, False, True, False), (False, True, True, True), (False, False, False, False),
            (True, False, True, False), (True, False, False, False), (True, False, True, True),
        )
        for sharded, headless, discovery, group in cases:
            with self.subTest(sharded=sharded, headless=headless, discovery=discovery, group=group):
                docs = render({
                    "namespaceOverride": "observability", "clusterDomain": self.domain,
                    "query": {"dnsDiscovery": {"enabled": discovery}},
                    "storegateway": {"enabled": True, "useEndpointGroup": group,
                                     "service": {"additionalHeadless": headless, "ports": {"grpc": 19001}},
                                     "sharded": {"enabled": sharded, "hashPartitioning": {"shards": 2}}},
                })
                expected = []
                if discovery or sharded:
                    suffixes = ("-0", "-1") if sharded else ("-headless" if headless else "",)
                    for suffix in suffixes:
                        service = docs["Service", "preview-thanos-storegateway" + suffix]
                        self.assertEqual(service["metadata"]["namespace"], "observability")
                        host = self.service_dns(service)
                        port = next(p["port"] for p in service["spec"]["ports"] if p["name"] == "grpc")
                        if group:
                            expected.append(f"--endpoint-group={host}:{port}")
                        elif discovery:
                            expected.append(f"--endpoint=dnssrv+_grpc._tcp.{host}")
                        else:
                            expected.append(f"--endpoint={host}:{port}")
                self.assertCountEqual(self.query_endpoints(docs), expected)

    def test_receive_hashring_uses_the_receive_pod_dns(self):
        for mode, headless in (("standalone", True), ("dual-mode", True), ("standalone", False)):
            with self.subTest(mode=mode, headless=headless):
                name = "preview-thanos-receive"
                docs = render({
                    "namespaceOverride": "observability", "clusterDomain": self.domain,
                    "receive": {"enabled": True, "mode": mode, "replicaCount": 2 if headless else 1,
                                "service": {"additionalHeadless": headless}},
                    "receiveDistributor": {"enabled": mode == "dual-mode"},
                })
                sts = docs["StatefulSet", name]
                container = self.main_container(sts)
                ports = {p["name"]: p["containerPort"] for p in container["ports"]}
                expected_hosts = ["127.0.0.1"]
                if headless:
                    service = docs["Service", sts["spec"]["serviceName"]]
                    self.assertEqual(service["metadata"]["namespace"], sts["metadata"]["namespace"])
                    expected_hosts = [f"{name}-{i}.{self.service_dns(service)}" for i in range(2)]
                ring = json.loads(docs["ConfigMap", name]["data"]["hashrings.json"])
                self.assertEqual(ring, [{"endpoints": [
                    {"address": f"{host}:{ports['grpc']}", "capnproto_address": f"{host}:{ports['capnproto']}"}
                    for host in expected_hosts
                ]}])

    def test_service_monitors_select_services_in_their_namespace(self):
        components = ("bucketweb", "compactor", "query", "query-frontend", "receive",
                      "receive-distributor", "ruler", "storegateway")
        for override, monitor_namespace in (("", ""), ("observability", ""), ("observability", "monitors")):
            docs = render({
                "namespaceOverride": override, "ruler": operator(), "receiveDistributor": {"enabled": True},
                "receive": {"enabled": True, "mode": "dual-mode", "service": {"additionalHeadless": True}},
                **{name: {"enabled": True} for name in ("bucketweb", "compactor", "queryFrontend", "storegateway")},
                "metrics": {"enabled": True, "serviceMonitor": {"enabled": True, "namespace": monitor_namespace}},
            })
            for component in components:
                with self.subTest(component=component, override=override, monitor_namespace=monitor_namespace):
                    monitor = docs["ServiceMonitor", f"preview-thanos-{component}"]
                    self.assertEqual(monitor["metadata"]["namespace"], monitor_namespace or "monitoring")
                    spec = monitor["spec"]
                    labels = spec["selector"]["matchLabels"]
                    service_namespaces = {doc["metadata"]["namespace"] for (kind, _), doc in docs.items()
                                          if kind == "Service" and all(doc["metadata"]["labels"].get(k) == v
                                                                       for k, v in labels.items())}
                    self.assertEqual(service_namespaces, {override or "monitoring"})
                    self.assertEqual(spec["namespaceSelector"]["matchNames"], list(service_namespaces))

    def test_default_alert_link_uses_the_query_service_namespace(self):
        native = {"enabled": True, "config": "groups: []", "alertmanagers": ["http://alerts:9093"]}
        for ruler in (native, operator()):
            with self.subTest(operator="operator" in ruler):
                docs = render({"namespaceOverride": "observability", "clusterDomain": self.domain, "ruler": ruler})
                service = docs["Service", "preview-thanos-query"]
                port = next(p["port"] for p in service["spec"]["ports"] if p["name"] == "http")
                url = f"http://{self.service_dns(service)}:{port}"
                flag = f"--alert.query-url={url}"
                query = docs["Deployment", "preview-thanos-query"]
                self.assertIn(flag, self.main_container(query)["args"])
                if "operator" in ruler:
                    self.assertEqual(docs[RULER]["spec"]["alertQueryUrl"], url)
                else:
                    self.assertIn(flag, self.main_container(docs["StatefulSet", NAME])["args"])

    def test_helm_notes_point_to_the_query_service_namespace(self):
        with tempfile.TemporaryDirectory() as tmp:
            chart = Path(tmp) / "thanos"
            source = ROOT / CHART
            if source.is_dir():
                shutil.copytree(source, chart)
            else:
                with tarfile.open(source) as archive:
                    archive.extractall(tmp, filter="data")
            # helm template omits NOTES.txt from its output. Render the original template through a test-only manifest.
            (chart / "templates" / "rendered-notes.yaml").write_text(
                'apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: rendered-notes\ndata:\n  text: |\n'
                '    {{- include "thanos/templates/NOTES.txt" . | nindent 4 }}\n', encoding="utf-8",
            )
            for service_type in ("ClusterIP", "NodePort", "LoadBalancer"):
                with self.subTest(service_type=service_type):
                    values = {"namespaceOverride": "observability", "clusterDomain": self.domain,
                              "query": {"service": {"type": service_type}}}
                    docs = parse(helm(values, "--show-only", "templates/rendered-notes.yaml",
                                      "--show-only", "templates/query/service.yaml", chart=str(chart)))
                    service = docs["Service", "preview-thanos-query"]
                    name, namespace = service["metadata"]["name"], service["metadata"]["namespace"]
                    notes = docs["ConfigMap", "rendered-notes"]["data"]["text"]
                    self.assertIn(self.service_dns(service), notes)
                    commands = [line for line in notes.splitlines() if "kubectl " in line and name in line]
                    self.assertTrue(commands)
                    for command in commands:
                        self.assertIn(f"--namespace {namespace} ", command)


class QueryNetworkPolicyRenderContracts(unittest.TestCase):
    def test_receive_egress_uses_only_the_grpc_pod_port(self):
        policy_key = "NetworkPolicy", "preview-thanos-query"
        extra = {"ports": [{"port": 8443}], "to": [{"ipBlock": {"cidr": "192.0.2.0/24"}}]}
        network_policy = {"allowExternalEgress": False, "extraEgress": [extra]}
        query = {"networkPolicy": network_policy}
        control = render({"query": query})[policy_key]["spec"]
        self.assertIn(extra, control["egress"])

        for mode, headless in (("standalone", False), ("standalone", True), ("dual-mode", False)):
            kind, suffix = ("Deployment", "-distributor") if mode == "dual-mode" else ("StatefulSet", "")
            for custom in (False, True):
                with self.subTest(mode=mode, headless=headless, custom=custom):
                    receive = {"enabled": True, "mode": mode, "service": {"additionalHeadless": headless}}
                    if custom:
                        receive["service"] = {"additionalHeadless": headless, "ports": {"grpc": 12001}}
                        receive["containerPorts"] = {"grpc": 13001}
                    docs = render({"query": query, "receive": receive})
                    workload = docs[kind, f"preview-thanos-receive{suffix}"]["spec"]
                    pod = workload["template"]["spec"]
                    service_name = "preview-thanos-receive" + ("-headless" if headless else "")
                    service_ports = docs["Service", service_name]["spec"]["ports"]
                    service_grpc = next(port for port in service_ports if port["name"] == "grpc")
                    grpc = next(port for port in pod["containers"][0]["ports"]
                                if port["name"] == service_grpc["targetPort"])
                    if custom and mode == "standalone":
                        self.assertNotEqual(service_grpc["port"], grpc["containerPort"])

                    policy = docs[policy_key]["spec"]
                    added = [rule for rule in policy["egress"] if rule not in control["egress"]]
                    self.assertEqual(len(added), 1)
                    rule = added[0]
                    self.assertEqual([r for r in policy["egress"] if r is not rule], control["egress"])
                    self.assertEqual(rule["to"], [{"podSelector": workload["selector"]}])
                    self.assertEqual([(p.get("port"), p.get("protocol", "TCP")) for p in rule["ports"]],
                                     [(grpc["name"], grpc["protocol"])])

    def test_receive_egress_keeps_existing_scope(self):
        policy_key = "NetworkPolicy", "preview-thanos-query"
        receive = {"enabled": True}
        restrictive = {"allowExternalEgress": False}
        automatic = render({"receive": receive, "query": {"networkPolicy": restrictive}})[policy_key]
        explicit = render({"receive": receive, "query": {"dnsDiscovery": {"enabled": False},
                          "stores": ["preview-thanos-receive:10901"], "networkPolicy": restrictive}})[policy_key]
        self.assertEqual(explicit, automatic)

        for policy in ({"enabled": False, **restrictive}, {"allowExternalEgress": True}):
            with self.subTest(policy=policy):
                docs = render({"receive": receive, "query": {"networkPolicy": policy}})
                if policy.get("enabled") is False:
                    self.assertNotIn(policy_key, docs)
                else:
                    self.assertEqual(docs[policy_key]["spec"]["egress"], [{}])


class ClientLabelRenderContracts(unittest.TestCase):
    components = {"bucketweb", "compactor", "query", "query-frontend", "receive", "ruler", "storegateway"}
    prefix = "thanos-client.chpock.github.io/"

    def policies(self, fullname, *, managed=False, enabled=True, allow_external=False, frontend=True):
        policy = {"enabled": enabled, "allowExternal": allow_external}
        values = {"fullnameOverride": fullname, **{
            component: {"enabled": True, "networkPolicy": policy}
            for component in self.components - {"query-frontend", "ruler"}
        }}
        values["queryFrontend"] = {"enabled": frontend, "networkPolicy": policy}
        values["ruler"] = operator(networkPolicy=policy) if managed else {
            "enabled": True, "networkPolicy": policy, "config": "groups: []",
            "alertmanagers": ["http://alerts:9093"],
        }
        return {doc["metadata"]["labels"]["app.kubernetes.io/component"]: doc
                for (kind, _), doc in render(values).items() if kind == "NetworkPolicy"}

    def client_selectors(self, policy):
        selectors = [peer["podSelector"]["matchLabels"] for rule in policy["spec"]["ingress"]
                     for peer in rule.get("from", []) if "matchLabels" in peer.get("podSelector", {})]
        return [labels for labels in selectors if any(k.endswith("-client") or k.startswith(self.prefix)
                                                      for k in labels)]

    def test_client_label_keys_preserve_rendered_component_names(self):
        cases = (
            ("short", False, 11), ("a" * 50, False, 56), ("a" * 51, False, 57),
            ("a" * 56 + "b", False, 63), ("a" * 56 + "c", False, 63), ("a" * 56 + "b", True, 63),
        )
        for fullname, managed, query_length in cases:
            # At this length, the chart can give Query and Query Frontend the same resource name.
            frontend = query_length < 63
            policies = self.policies(fullname, managed=managed, frontend=frontend)
            self.assertEqual(set(policies), self.components if frontend else self.components - {"query-frontend"})
            query_name = policies["query"]["metadata"]["name"]
            self.assertEqual(len(query_name), query_length)
            for component, policy in policies.items():
                with self.subTest(fullname=fullname, managed=managed, component=component):
                    target = query_name if component == "query-frontend" else policy["metadata"]["name"]
                    key = f"{target}-client" if len(target) <= 56 else self.prefix + target
                    self.assertEqual(self.client_selectors(policy), [{key: "true"}])

    def test_client_labels_render_only_for_enabled_restrictive_policies(self):
        fullname = "a" * 55
        self.assertEqual(self.policies(fullname, enabled=False), {})
        policies = self.policies(fullname, allow_external=True)
        self.assertEqual(set(policies), self.components)
        for component, policy in policies.items():
            with self.subTest(component=component):
                self.assertEqual(self.client_selectors(policy), [])


class RulerIngressRenderContracts(unittest.TestCase):
    def test_generated_ingress_rules_target_the_rendered_ruler_service(self):
        main_host, extra_host = "ruler.example.test", "extra-ruler.example.test"
        manual_rule = {
            "host": "manual.example.test",
            "http": {"paths": [{"path": "/", "pathType": "Prefix", "backend": {
                "service": {"name": "manual-service", "port": {"number": 8080}},
            }}]},
        }
        ingress = {"enabled": True, "hostname": main_host, "extraHosts": [{"name": extra_host}],
                   "extraRules": [manual_rule]}
        for managed in (False, True):
            for fullname in ("short", "a" * 57, "a" * 58, "a" * 62):
                with self.subTest(managed=managed, fullname=fullname):
                    ruler = operator() if managed else {
                        "enabled": True, "config": "groups: []", "alertmanagers": ["http://alerts:9093"],
                    }
                    ruler.update(ingress=ingress, service={"ports": {"http": 18080}},
                                 queries=["http://query.example.test:9090"])
                    docs = render({"ruler": ruler, "fullnameOverride": fullname,
                                   "query": {"enabled": False}, "queryFrontend": {"enabled": False}})
                    service, = [doc for (kind, _), doc in docs.items() if kind == "Service"
                                and doc["metadata"]["labels"].get("app.kubernetes.io/component") == "ruler"]
                    route, = [doc for (kind, _), doc in docs.items() if kind == "Ingress"
                              and doc["metadata"]["labels"].get("app.kubernetes.io/component") == "ruler"]
                    self.assertEqual(route["metadata"]["namespace"], service["metadata"]["namespace"])
                    port, = [p for p in service["spec"]["ports"] if p["port"] == 18080]
                    rules = route["spec"]["rules"]
                    self.assertCountEqual([r["host"] for r in rules], [main_host, extra_host, manual_rule["host"]])
                    self.assertIn(manual_rule, rules)
                    for rule in rules:
                        if rule["host"] == manual_rule["host"]:
                            continue
                        with self.subTest(host=rule["host"]):
                            path, = rule["http"]["paths"]
                            self.assertEqual(path["backend"]["service"], {
                                "name": service["metadata"]["name"], "port": {"name": port["name"]},
                            })


class ReceiveHTTPRouteRenderContracts(unittest.TestCase):
    def assert_receive_backends(self, docs, name, *, web_match, preceding_rules=()):
        route, service = docs["HTTPRoute", name], docs["Service", name]
        self.assertEqual(route["metadata"]["namespace"], service["metadata"]["namespace"])
        ports = {p["name"]: p["port"] for p in service["spec"]["ports"]}
        rules = route["spec"]["rules"]
        self.assertEqual(len(rules), len(preceding_rules) + 2, "expected web and remote-write rules")
        web, *extra, remote = rules
        self.assertEqual(web["matches"], [web_match])
        self.assertEqual(web["backendRefs"], [{"name": name, "port": ports["http"], "weight": 1}])
        self.assertEqual(extra, list(preceding_rules))
        self.assertEqual(remote["matches"], [{"path": {"type": "PathPrefix", "value": "/api/v1/receive"}}])
        backend, = remote["backendRefs"]
        self.assertEqual((backend["name"], backend["port"]), (name, ports["remote"]))
        self.assertGreater(backend.get("weight", 1), 0, "remote-write backend must receive traffic")
        self.assertNotIn("namespace", backend)
        self.assertNotIn("filters", remote)
        self.assertNotIn("timeouts", remote)
        return route

    def test_enabled_route_publishes_both_receive_endpoints(self):
        for mode in ("standalone", "dual-mode"):
            with self.subTest(mode=mode):
                docs = render({"receive": {"enabled": True, "mode": mode, "httpRoute": {"enabled": True}}})
                self.assert_receive_backends(docs, "preview-thanos-receive",
                                             web_match={"path": {"type": "PathPrefix", "value": "/"}})

    def test_write_route_is_added_after_custom_rules_and_uses_the_service_port(self):
        fullname = "a" * 56
        name = fullname + "-receiv"
        web_match = {"path": {"type": "Exact", "value": "/metrics"}}
        custom = {"matches": [{"path": {"type": "PathPrefix", "value": "/api/v1/receive"}}],
                  "backendRefs": [{"name": "{{ .Release.Name }}-other", "port": 8080}]}
        inputs = {"enabled": True, "matches": [web_match], "extraRules": [custom],
                  "filters": [{"type": "RequestHeaderModifier", "requestHeaderModifier": {
                      "add": [{"name": "X-Route", "value": "metrics"}],
                  }}], "timeouts": {"request": "30s"}, "hostnames": ["receive.example.test"],
                  "parentRefs": [{"name": "gateway", "namespace": "gateway-system", "sectionName": "https"}]}
        docs = render({"fullnameOverride": fullname, "namespaceOverride": "observability",
                       "query": {"enabled": False}, "queryFrontend": {"enabled": False},
                       "receive": {"enabled": True, "httpRoute": inputs,
                                   "service": {"ports": {"http": 12002, "remote": 12008}}}})
        rendered_custom = {**custom, "backendRefs": [{"name": "preview-other", "port": 8080}]}
        route = self.assert_receive_backends(docs, name, web_match=web_match, preceding_rules=[rendered_custom])
        self.assertEqual(route["metadata"]["namespace"], "observability")
        for key in ("hostnames", "parentRefs"):
            self.assertEqual(route["spec"][key], inputs[key])
        for key in ("filters", "timeouts"):
            self.assertEqual(route["spec"]["rules"][0][key], inputs[key])

    def test_no_receive_route_unless_both_switches_are_enabled(self):
        for receive_enabled, route_enabled in ((True, False), (False, True)):
            with self.subTest(receive=receive_enabled, httpRoute=route_enabled):
                docs = render({"receive": {"enabled": receive_enabled, "httpRoute": {"enabled": route_enabled}}})
                self.assertNotIn(("HTTPRoute", "preview-thanos-receive"), docs)


class ReceiveDistributorRenderContracts(unittest.TestCase):
    distributor = ("Deployment", "preview-thanos-receive-distributor")
    ingestor = ("StatefulSet", "preview-thanos-receive")
    objstore_checksum = "checksum/objstore-configuration"

    @staticmethod
    def main_container(pod):
        return next(container for container in pod["spec"]["containers"] if container["name"] == "receive")

    def test_router_does_not_receive_the_shared_object_store(self):
        managed_secret = "preview-thanos-objstore-secret"
        for storage, reference in (
            ({}, None),
            ({"objstoreConfig": "type: S3\nconfig:\n  bucket: data\n"}, {"name": managed_secret, "key": "objstore.yml"}),
            ({"existingObjstoreSecret": "external", "existingObjstoreSecretItems": [{"key": "bucket", "path": "objstore.yml"}]},
             {"name": "external", "key": "bucket"}),
        ):
            with self.subTest(storage=storage):
                docs = render({
                    "existingObjstoreSecret": "", **storage,
                    "receive": {"enabled": True, "mode": "dual-mode", "existingConfigmap": "hashring"},
                })
                router = docs[self.distributor]["spec"]["template"]
                container = self.main_container(router)
                self.assertEqual([env["name"] for env in container["env"]], ["NAME", "NAMESPACE"])
                self.assertFalse(any(a.startswith("--objstore.config") for a in container["args"]))
                self.assertNotIn(self.objstore_checksum, router["metadata"].get("annotations", {}))
                self.assertFalse(any("secret" in volume for volume in router["spec"].get("volumes", [])))
                self.assertEqual(("Secret", managed_secret) in docs, "objstoreConfig" in storage)

                ingestor = self.main_container(docs[self.ingestor]["spec"]["template"])
                bindings = [env["valueFrom"]["secretKeyRef"] for env in ingestor["env"] if env["name"] == "OBJSTORE_CONFIG"]
                self.assertEqual(bindings, [reference] if reference else [])
                self.assertEqual("--objstore.config=$(OBJSTORE_CONFIG)" in ingestor["args"], reference is not None)

    def test_router_rollout_tracks_hashring_not_shared_object_storage(self):
        def rendered(bucket, replicas=1):
            return render({
                "existingObjstoreSecret": "", "objstoreConfig": f"type: S3\nconfig:\n  bucket: {bucket}\n",
                "receive": {"enabled": True, "mode": "dual-mode", "replicaCount": replicas,
                            "service": {"additionalHeadless": True}},
            })

        before, changed_bucket, changed_ring = rendered("first"), rendered("second"), rendered("first", 2)
        self.assertEqual(before[self.distributor]["spec"]["template"], changed_bucket[self.distributor]["spec"]["template"])
        before_ingestor, after_ingestor = (docs[self.ingestor]["spec"]["template"]["metadata"]["annotations"]
                                          for docs in (before, changed_bucket))
        self.assertNotEqual(before_ingestor[self.objstore_checksum], after_ingestor[self.objstore_checksum])
        ring = ("ConfigMap", self.ingestor[1])
        self.assertEqual(before[ring], changed_bucket[ring])
        self.assertNotEqual(before[ring]["data"]["hashrings.json"], changed_ring[ring]["data"]["hashrings.json"])
        annotations = [docs[self.distributor]["spec"]["template"]["metadata"]["annotations"]
                       for docs in (before, changed_ring)]
        self.assertNotEqual(annotations[0]["checksum/receive-configuration"], annotations[1]["checksum/receive-configuration"])

    def test_router_keeps_explicit_secret_bindings_with_custom_arguments(self):
        binding = {"name": "OBJSTORE_CONFIG", "valueFrom": {"secretKeyRef": {
            "name": "custom-bucket", "key": "custom.yml", "optional": False,
        }}}
        flag = "--objstore.config=$(OBJSTORE_CONFIG)"
        for settings in ({"extraFlags": [flag]}, {"args": ["receive", flag]}):
            with self.subTest(settings=settings):
                docs = render({
                    "existingObjstoreSecret": "shared-bucket", "commonAnnotations": {"team": "metrics"},
                    "receive": {"enabled": True, "mode": "dual-mode", "existingConfigmap": "hashring"},
                    "receiveDistributor": {**settings, "extraEnvVars": [binding], "extraEnvVarsSecret": "custom-env",
                                           "extraEnvVarsCM": "env-config", "podAnnotations": {"restart": "operator"}},
                })
                pod = docs[self.distributor]["spec"]["template"]
                container = self.main_container(pod)
                self.assertEqual([env for env in container["env"] if env["name"] == binding["name"]], [binding])
                self.assertEqual(container["envFrom"], [{"configMapRef": {"name": "env-config"}},
                                                        {"secretRef": {"name": "custom-env"}}])
                if "args" in settings:
                    self.assertEqual(container["args"], settings["args"])
                else:
                    self.assertEqual(container["args"].count(flag), 1)
                    self.assertIn("--receive.hashrings-file=/var/lib/thanos-receive/hashrings.json", container["args"])
                self.assertEqual(pod["metadata"]["annotations"], {"team": "metrics", "restart": "operator"})

    def test_router_keeps_each_annotation_source_with_an_external_hashring(self):
        annotation = {"team": "metrics"}
        for source in ({"commonAnnotations": annotation}, {"receiveDistributor": {"podAnnotations": annotation}}):
            with self.subTest(source=source):
                docs = render({
                    "existingObjstoreSecret": "", **source,
                    "receive": {"enabled": True, "mode": "dual-mode", "existingConfigmap": "hashring"},
                })
                self.assertEqual(docs[self.distributor]["spec"]["template"]["metadata"]["annotations"], annotation)


if __name__ == "__main__":
    unittest.main()
