# Enterprise operating envelope on a disposable host

This candidate campaign measures two **single-host** profiles. It cannot
establish independent failure domains, customer capacity or hosted availability.
The [historical campaign](../enterprise-readiness/ha-degradation-continuation.md)
is an engineering reference. Each new report names its candidate and images.

## Before the first trial

Use an otherwise idle local Docker engine with Compose v2.36+ or v5, Linux
containers, at least eight vCPUs, 7 GiB engine memory and 10 GiB free host
storage. The development host uses Docker Desktop on Windows with 16 vCPU,
7,956,787,200 bytes engine memory, one storage device and one failure domain.
Reserve loopback port 17980, two internal Docker subnets 172.30.236.0/24 and
172.30.237.0/24, and loopback dynamic Patroni ports. Work from a clean checkout
with the Enterprise extra, Git, and a Python interpreter supporting tar data
filters. Keep existing environments and running containers separate.

Pull the base images named in `scripts.qualification_enterprise.IMAGES` on a
fresh engine, and compare the **exact** registry digests before starting.
Never retag a different image to pass preflight. The harness builds the API
and Studio from a Git archive of the frozen commit. It pins application Python
versions with `scripts/qualification_enterprise.lock`, uses npm ci with the
Studio lockfile, validates pip dependencies and records image IDs. PostgreSQL
and etcd use verified tags. Patroni's existing fixture builds on that host
and records the resulting image ID. Its OS packages remain registry dependent.
This is local integration evidence, without a reproducible-build claim.

Run each stage once into a fresh ignored directory, serially. On PowerShell
replace `$sha` with the reviewed 40-character commit, or set it from
`git rev-parse HEAD` after checking the checkout.

```text
python -m scripts.qualification_enterprise --candidate $sha --stage preflight --output .tmp/lab-1/preflight/report.json
python -m scripts.qualification_enterprise --candidate $sha --stage short --output .tmp/lab-1/short/report.json
python -m scripts.qualification_enterprise --candidate $sha --stage sustained --output .tmp/lab-1/sustained/report.json
```

The driver uses in-memory fixture passwords, an exclusively created empty
Compose environment file and distinct random project IDs. Never use a customer
credential, target, shared engine or preexisting Compose environment. Only the
two loopback Nginx APIs, controlled MCP peers and synthetic counter mutations
are in scope. The loader issues synthetic owner and agent credentials,
requires distinct approver and actor, and reads committed controls and effect
history through a separate lab database connection on synchronous trials.

## Predeclared gates

Two replicas each of the API and worker use 1 CPU and 512 MiB each. The
local database uses one PostgreSQL 17.9 instance. The synchronous simulation
uses three 1 CPU, 512 MiB instances, Patroni 4.1.5, strict remote_apply with
one required standby, timeline checks, one etcd 3.6.6 member and no watchdog.
These limits do not establish HA. The synthetic tenants use fixed admission.
All trials cap concurrency at 100, deadline at 4,630 ms, and use existing
`enterprise_mixed_load` journey definitions and accounting.

| Trial | Warmup / measured | Offered workload | Required objective |
|---|---:|---|---|
| Local mixed, twice | 20 / 120 s | 40/s open loop, two tenants | Each run ≥99% timely, ≥37.30 timely/s, successful p99 ≤4,630 ms |
| Synchronous healthy | 8 / 35 s | 25/s, three tenants including noisy east | ≥99% timely |
| Synchronous stream | 8 / 35 s | Same, east streaming for 1,200 ms | ≥90% timely |
| Synchronous mixed | 8 / 45 s | Closed loop, 250 ms think time | ≥37.30 successes/s and successful p99 ≤4,630 ms |
| Synchronous degraded | 8 / 600 s | 15/s, 300 ms east delay | ≥99% timely and at least two timed PostgreSQL checkpoints |

At 60 s of measured sustained traffic, stop one API for 8 s. Start independent
credential revocation, lockdown and cancellation probes at 62 s. At 150 s
stop one worker for 45 s and require restart. Renew the synthetic agent
credentials every 240 s (one hour validity, at least two renewals). Checkpoint
interval is normally 300 s. A restart alone cannot prove lease recovery, and
this interval cannot demonstrate multi-day retention. Qualify retention,
quarantined restore, recovery authority and protected custody independently.

All trials require complete resource samples, zero final ready backlog, zero
driver misses, unexpected failures and unresolved writes. Open synchronous
trials additionally require committed audit observations and independent exact
denials for both revocations, cancellation and lockdown. Capacity rejection
alone is inconclusive. Reconcile independently before any manual retry. An
unexpected dispatch or duplicate write is a stop condition. Preserve all
attempts including transport failures. Use new directories for any reruns.

## Operator dashboard and incident procedure

Read `report.json` and each trial JSON beside it. Keep each tenant and operation
separate. Plot offers, confirmed admissions, timely/late completions, explicit
refusals, driver misses, other failures and unresolved effects. Plot successful
and refusal p50/p95/p99 alongside deadline attainment across **all** offers.
The underlying 20-second samples include container CPU, memory and I/O, active
sessions, queue age, database size and audit rows. Synchronous samples include
WAL bytes, lock waits, checkpoints and instrumented ingress/API timings.

Page the security owner immediately on a forbidden effect, missing mandatory
audit records or authority drift. Freeze affected dispatch and independently
read the target's operation history using the original ID. Escalate queue age
above two seconds for two samples, sustained >80% memory or disk, missing
renewals, replication lag or a remaining backlog to the platform owner.
Reduce incoming work and retain control capacity. Compare pressure with
driver misses before attributing a failure to the service. Measure headroom
against the lowest repeated passing goodput with the same workload and
durability. Do not publish a capacity or cost per journey from failing trials.
This local plan uses owned hardware, no cloud provisioning and no paid provider.

After interruption verify the generated project labels and owned volume names
before any scoped Compose teardown. Never prune unrelated resources. Retain
sanitized JSON, commit and image IDs and support-bundle diagnostics. Never
archive container environments, raw logs, DSNs, credential material or database
volumes. Recheck host free space and idle state before repeating.

## Independent browser and Kubernetes fixtures

Use a separate clean checkout and the candidate-tagged images produced by
the build step. The following functional tests do not measure throughput.
Keep all output under a private ignored directory. Never share the resulting
Minikube home, kubeconfig or cluster material. Use only synthetic credentials.
With an audited Node environment in Studio, run npm ci and install the
Playwright Chromium build selected by its lockfile. Supply the same
PLAYWRIGHT_BROWSERS_PATH to the installer and the identity command if using
a private cache. Pull the KEYCLOAK digest from
scripts/qualification_enterprise_fixtures.py before running the fixture.
Reserve loopback ports 17880, 17890 and 17981.

On Windows, obtain the [Helm 3.19.4 archive](https://get.helm.sh/helm-v3.19.4-windows-amd64.zip)
and independently verify its [checksum](https://get.helm.sh/helm-v3.19.4-windows-amd64.zip.sha256sum).
The script checks that digest before extraction. Use Minikube with the Docker
driver, Calico, kubectl and four available CPUs and 4 GiB of container memory.
Use the default local Docker context with no environment overrides. Example
PowerShell commands follow.

~~~powershell
$sha = git rev-parse HEAD
python -m scripts.qualification_enterprise_fixtures images --candidate $sha --output .tmp/images-1
python -m scripts.qualification_enterprise_fixtures identity --candidate $sha --output .tmp/oidc-1
python -m scripts.qualification_enterprise_fixtures kubernetes --candidate $sha --output .tmp/kube-1 --helm-archive .tmp/helm.zip
~~~

The images step uses the same idle-engine preflight as the load campaign.
Skip that build only if the exact images were already built and retained.
Identity creates a random Compose project and ephemeral database, then
exercises OIDC and brokered SAML through real local browser sign-in, PKCE,
request protection and logout. Kubernetes generates a unique profile with
separate MINIKUBE_HOME and KUBECONFIG paths and checks the numeric loopback
API before invoking the existing fresh-cluster acceptance. This covers one
disposable node. Neither result establishes customer IdP or independent
failure-domain operation. Inspect summary.json in each directory. If a trial
is interrupted, locate the exact generated project or cluster by its recorded
identity and verify ownership before cleanup. Preserve the original failure
record before creating another output directory.
