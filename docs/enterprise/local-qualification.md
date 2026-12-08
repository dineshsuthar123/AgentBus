# Local enterprise qualification

Use disposable organizations, credentials and PostgreSQL for this campaign. The Compose load fixture binds Studio to 127.0.0.1 on port 17980. It uses two tenants, two independent MCP peers and a local OTLP collector.

Build the exact committed source and label the service and Studio images. The workload report records the running service image ID and revision label. Use the named Compose project to keep its database and networks separate from the preview.

```powershell
$revision = git rev-parse HEAD
$env:SYNDRA_STUDIO_PORT = '17980'
python deploy/compose/dev.py configure
docker build --label "org.opencontainers.image.revision=$revision" -f deploy/compose/service.Dockerfile -t syndra-enterprise-service:local .
docker build --label "org.opencontainers.image.revision=$revision" -f deploy/compose/studio.Dockerfile -t syndra-enterprise-studio:local .
docker compose -p syndra-enterprise-load --env-file deploy/compose/.env -f deploy/compose/compose.yaml -f deploy/compose/mixed-load.override.yaml --profile telemetry up -d --no-build --wait db migrate api studio worker telemetry
python -m scripts.enterprise_mixed_load --clients 1000 --seconds 60 --think-ms 500 --interrupt-at 20 --output load-1000.json
python -m scripts.enterprise_mixed_load --clients 100 --seconds 1800 --think-ms 250 --interrupt-at 900 --output load-100.json
python -m scripts.enterprise_mixed_load --clients 10 --seconds 3600 --think-ms 250 --interrupt-at 1800 --output load-10.json
```

For the separate preview browser and backup check, start the preview with the MCP overlay and the override selecting the labelled API, worker, migration and Studio images. Pass that same override to the acceptance runner. Studio listens on port 17880 for this check.

```powershell
python -m scripts.enterprise_preview_acceptance --browser --restore --compose-override preview-images.yaml --output preview-acceptance.json
```

A journey performs a gateway read, security summary, policy evaluation, approved and independently verified counter write, or an observed worker result. The load driver uses closed-loop clients. It measures complete journeys, which can comprise several HTTP requests. Intentional ingress, gateway, workflow queue and policy limits are recorded separately from transport failures and HTTP errors. Latency percentiles apply to successful journeys. Container samples include CPU, memory, block I/O and process counts. PostgreSQL samples include sessions, lock waits, database size and audit sequence growth.

An interruption stops the approved west MCP peer and starts the same peer again. The report records the first successful call after restart. A progress file records elapsed time and outcomes during a run. Only the final report has `complete: true`. Run this workload on a dedicated host if resource attribution and representative capacity are required.

For the local Kubernetes fixture, use the named `syndra-enterprise-qual` context and `syndra-qualification` namespace. With the disposable database pod and role secrets in place, run `python -m scripts.enterprise_kubernetes_acceptance` with the verified Helm executable, source revision and report path. It checks migration completion, ingress and egress policy, workload admission during a worker outage, subsequent recovery, restricted database role, database secret rotation and audit-head restoration. The chart requires separate reviewed network destinations for PostgreSQL, the optional IdP, SIEM push and OTLP.

Enable `worker.spreadAcrossNodes` for the main worker Deployment or `worker.additionalPools.<name>.spreadAcrossNodes` for a named pool. Each enabled Deployment uses its own labels to prefer spreading replicas across `kubernetes.io/hostname` domains with `maxSkew: 1` and `ScheduleAnyway`. Scheduling can place multiple replicas on the same eligible node when needed. Each setting is off by default. [Kubernetes topology spread constraints](https://kubernetes.io/docs/concepts/scheduling-eviction/topology-spread-constraints/)

After acceptance with `--fresh-local` in the disposable `syndra-architecture-qual` profile, run `python -m scripts.enterprise_kubernetes_worker_recovery --spread --helm <path> --revision <40-character application commit> --output <report path>`. The fixture requires one healthy worker per node before stopping its secondary node. It records whether a newly queued digest completes on the original worker on the surviving node, when Kubernetes first observes the node unavailable, when the replacement schedules and becomes ready, and when the pool returns to two ready workers. The fixture keeps its database on the surviving node and uses five-second test eviction tolerations. The report covers new work without external effects and records timings for that local run.

[Compose fixture](../../deploy/compose/mixed-load.override.yaml) · [Load driver](../../scripts/enterprise_mixed_load.py) · [Kubernetes acceptance](../../scripts/enterprise_kubernetes_acceptance.py)
