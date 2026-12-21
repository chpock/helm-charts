# NetworkPolicy client labels

When NetworkPolicy is enabled for a component and `networkPolicy.allowExternal` is `false`, its ingress policy includes a rule for client Pods with a specific label.
This rule applies to clients in the same namespace and only to the ports listed in the rule.
It does not replace other peer rules or allow the client's egress.

## Choose the label key

Use the component's rendered NetworkPolicy name as `<fullname>`.
Query Frontend uses the **Query** fullname, so the same label matches both policies when they are present.
For Operator-managed Ruler, use the chart's Ruler NetworkPolicy name, not the `ThanosRuler` resource name.

| Length of `<fullname>` | Label key |
| --- | --- |
| Up to 56 characters | `<fullname>-client` |
| 57 to 63 characters | `thanos-client.chpock.github.io/<fullname>` |

Add the label to the client Pod or its workload's Pod template with the string value `"true"`.
For example, a Pod that uses the label-based rules for two Query releases can carry both labels:

```yaml
metadata:
  labels:
    monitoring-thanos-query-client: "true"
    thanos-client.chpock.github.io/monitoring-platform-observability-abcdefghijklmnopqrst-query: "true"
```

To check the exact key, render the destination release with its deployment values.
Read the client label under `spec.ingress[].from[].podSelector.matchLabels` in the relevant NetworkPolicy.

## Upgrade and downgrade

Clients that use an existing valid key do not need a label change.
For longer names, add the qualified label to clients that rely on this rule when you upgrade.
An older chart still renders an invalid key for those names with restricted ingress; keeping the new Pod label does not make that policy valid after a downgrade.
