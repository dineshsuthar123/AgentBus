# Enterprise cells

A cell owns its API, tenant authority, PostgreSQL, worker pools, connector policies, quota accounting and audit record. The thin router keeps an operator-rendered hostname table in memory. An unknown host receives HTTP 404 and a missing cell produces an HTTP error without fallback to another cell. Each cell independently checks the credential and the tenant in its own database. The router's Host selection provides routing only. [AWS cell architecture](https://docs.aws.amazon.com/wellarchitected/latest/framework/rel10-bp03.html)

## Local deployment

Use the same Compose service definition per cell. A checked manifest gives each cell a project and transit network, assigns each tenant exactly one hostname, and sets its worker tenant list. The transit network for a cell contains its own Studio and the router. API, worker and database remain on their project-specific networks, and a cell's Studio has no direct host port. The router's preview port binds to numeric loopback.

```powershell
python -m scripts.enterprise_cells deploy/cells/preview.json --port 17985 --output .tmp/cell-layout
python -m scripts.enterprise_cell_acceptance --service-image syndra-enterprise-service:local --studio-image syndra-enterprise-studio:local --output .tmp/two-cell-acceptance.json
```

The acceptance script uses disposable credentials, projects, volumes and internal networks, and exercises both cells through the router. For a single cell, render a manifest containing one cell and retain its persistent project and ingress network. Set `SYNDRA_CELL_SERVICE_IMAGE` and `SYNDRA_CELL_STUDIO_IMAGE` to reviewed images. Use a distinct protected environment file with `SYNDRA_DB_ADMIN_PASSWORD` and `SYNDRA_DB_SERVICE_PASSWORD` per cell. Start the generated overlay on top of `deploy/compose/compose.yaml` with the corresponding project name. Use Docker Compose with custom merge tags for the Studio port reset. Hosted installs need independently provisioned TLS, storage, network policy and identity. [Manifest](../../deploy/cells/preview.json) · [Docker Compose merge](https://docs.docker.com/reference/compose-file/merge/) · [Acceptance script](../../scripts/enterprise_cell_acceptance.py)

## Offline transfer conditions

Changing a route cannot move tenant authority. Keep a single writable owner per tenant. A safe offline transfer requires these conditions in order.

1. Freeze new dispatch and queue admission in the source, then resolve any irrevocably authorized external operation and settle or preserve each accounting hold. Keep authority fenced if any effect remains unresolved. Cancel or finish remaining worker leases before the cutoff.
2. Disable every old writer, including background workers, connector bridge identities, stale deployments and other ingress. Revoke the old database write role or deny access from every workload with that role. Confirm the source can no longer commit work before taking its final authoritative snapshot. Record the audit sequence and witness boundary.
3. Import and verify tenant state and evidence at a destination that still blocks dispatch. Confirm the resource, credential, budget and idempotency records and the matching audit commitment. Advance the ownership generation in the operator's placement record and update the read-only router map to the destination.
4. Enable writes on the destination only after checking the source fence and the target's live policy. A rollback after destination writes requires the same fence and fresh transfer in reverse. Keep any detached source backup inaccessible to workers.

The current renderer supports static ownership and disconnected cells. It does not automate tenant data extraction, fencing or transfer. Active-active multi-region writes require a separate verified ownership protocol.
