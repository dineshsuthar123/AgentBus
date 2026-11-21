# Enterprise implementation checkpoint

The isolated enterprise worktree uses branch `feature/syndra-enterprise-20261120`. The preview is integrated through one database and HTTP policy/identity authority. Read the [implementation and release matrix](implementation-matrix.md) for the tested set and remaining gates. Evidence files carry the source revision for their associated run.

## Resume verification

From the enterprise worktree, check `git status --short --branch`. Preserve the running disposable Compose instance and postgres volume if a repeat should verify upgrade continuity; use a separately named disposable environment for clean-install tests.

```powershell
python -m pytest tests/enterprise -q
docker compose --env-file deploy/compose/.env -f deploy/compose/compose.yaml -f deploy/compose/mcp.override.yaml config --quiet
python -m scripts.enterprise_preview_acceptance --browser --restore --benchmark --output .tmp/enterprise-performance-next.json
```

The PostgreSQL integration suite needs test admin and restricted-service DSNs for a disposable database. It creates two synthetic tenants per fixture. The exact DSN variable names are `SYNDRA_ENTERPRISE_TEST_ADMIN_DSN` and `SYNDRA_ENTERPRISE_TEST_DSN`. Tests are skipped when the test DSNs are unset. The .tmp development directory contains raw output from the current worktree.

## Next implementation dependencies

1. Use a supported IdP's actual authorization code and PKCE flow in Enterprise Studio, map provider-managed provisioning, and qualify tenant, project, and environment authorization using real role changes.
2. Implement an externally supervised isolation provider, then exercise the workload and artifact boundaries in an authorized test environment. Keep the arbitrary-code capability disabled until this gate passes.
3. Attach the native task graph to a tenant-scoped enterprise workflow contract and add a durable reconciliation/outbox process for unknown external effects.
4. Connect role approvals, reviewed policy publication, expanded quotas, audit retention and immutable evidence storage to the larger organizational workflows. Qualify Kubernetes, browser, and deployment boundaries before self-hosted release.
