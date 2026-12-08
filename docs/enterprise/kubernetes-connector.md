# Verified Kubernetes Deployment scaling

The profile allows `kubernetes.deployment.scale` against named Deployments in one configured namespace. An action supplies an exact object UID, opaque resource version, expected replica count and desired count from zero through 32. The connector uses the existing approval, permit, outbox and receipt lifecycle. The reviewed target and cluster CA fingerprint are part of the connector profile digest.

## Configure exact identities and targets

Give the writer an API credential with `patch` on the named Deployments. Give the observer a separate identity with `get` on exactly those resources. Use Kubernetes Roles with `resourceNames` and distinct RoleBindings. The connector sends a fixed JSON Patch. Kubernetes RBAC authorizes the resource and verb, so restrict the writer identity to the connector and reserve the operation annotation namespace from other writers. [Kubernetes RBAC](https://kubernetes.io/docs/reference/access-authn-authz/rbac/)

Configure a reviewed numeric HTTPS API endpoint whose certificate covers that address, an absolute CA path, and the SHA-256 digest of the CA PEM. HTTP is confined to loopback preview fixtures. Keep the original reviewed configuration available for outstanding operations.

```json
[
  {
    "kind": "kubernetes_scale",
    "tenant": "preview",
    "name": "owned-kube",
    "revision": "1",
    "origin": "https://192.0.2.12:6443",
    "ca_file": "/etc/syndra/kubernetes-ca.pem",
    "ca_sha256": "<64 hexadecimal digits>",
    "namespace": "owned-preview",
    "deployments": ["queue-workers"],
    "writer_credential_env": "SYNDRA_PREVIEW_KUBE_WRITER",
    "observer_credential_env": "SYNDRA_PREVIEW_KUBE_OBSERVER"
  }
]
```

Review the resource `deployment:owned-kube:queue-workers` and the exact argument fields `uid`, `resource_version`, `expected_replicas` and `replicas`. A controller status update can move the resource version. The approval remains bound to the older version. [Kubernetes API concurrency](https://kubernetes.io/docs/reference/using-api/api-concepts/#resource-versions)

## Mutation and proof

The durable permit precedes a read with the observer credential. A precondition mismatch at that read settles a conflict without sending a PATCH. For a matching snapshot, the writer sends at most one JSON Patch. The API server tests UID, resource version, generation and replicas before replacing replicas and adding an operation-keyed annotation in the same object update. A Deployment replaced under the same name has a different UID. [Kubernetes API updates](https://kubernetes.io/docs/reference/using-api/api-concepts/#updates-to-existing-resources) · [JSON Patch](https://www.rfc-editor.org/rfc/rfc6902.html)

A writer response supplies no affirmative evidence. The observer independently reads the exact object, validates the operation annotation and checks the controller status for the applied generation. While the controller converges, the action stays dispatched and recovery makes read-only attempts. A failed rollout, superseded generation or readiness deadline after a verified mutation produces a partial result. A missing marker after an ambiguous send leaves an uncertain outcome. Recovery never resends the write. [Deployment API](https://kubernetes.io/docs/reference/kubernetes-api/apps/deployment-v1/) · [Deployment update strategy](https://github.com/kubernetes/kubernetes/blob/master/pkg/registry/apps/deployment/strategy.go)

Preserve the `syndra.io/scale-` annotations for outstanding effects. The connector caps managed markers at 64 per Deployment and refuses further updates until an operator archives and retires old evidence. Removal of the Deployment or its marker can leave the original effect unresolved. A final bounded read can establish partial progress or readiness at the verification deadline. Cluster administration, autoscaler policy, wider workload changes and production admission policy require separate qualification. [Owned fixture tests](../../tests/enterprise/test_kubernetes_effect.py)

## Disposable Kubernetes acceptance

The dedicated `syndra-kube-effect-qual` Minikube profile exercises the actual API server and Deployment controller. Use its separate loopback kubeconfig and a cached Kubernetes pause image. The fixture provisions its own namespace and scoped credentials, checks that stale operations leave the target unchanged, and independently verifies both scale directions. [Acceptance script](../../scripts/enterprise_kube_effect_acceptance.py)
