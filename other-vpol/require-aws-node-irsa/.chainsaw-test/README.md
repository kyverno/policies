## Description

This test validates the `require-aws-node-irsa` `ValidatingPolicy` against the `aws-node` DaemonSet in `kube-system`.

Note: Stock Kyverno excludes `kube-system` in two places:
1. `data.resourceFilters` in the `kyverno` ConfigMap (e.g., `[*/*,kube-system,*]`).
2. The webhook `namespaceSelector` configured via `data.webhooks` in the `kyverno` ConfigMap (propagated to Kyverno's webhook configuration).

Both exclusions must be removed for this policy to take effect. This test temporarily removes `kube-system` from both settings before running admission checks and restores the original ConfigMap in `cleanup`.
