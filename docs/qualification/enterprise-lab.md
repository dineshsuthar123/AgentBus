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
Reserve loopback port 17980, two internal Docker subnets 172.30.238.0/24 and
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


## Version 2 diagnostics and repeatable recovery checks

The local stage generates a private 172.30.238.0/24 override and matching
connector catalog so the original 172.30.236.0/24 network can remain intact.
Record their digests. The synchronous stage still uses 172.30.237.0/24.
Do not run two campaigns concurrently.

Preserve the historical counter delta for timed checkpoints. Version 2 also
requires two **timed checkpoint starts strictly inside** the measurement
window. Compare the primary's UTC Docker receipt timestamps to the host's
measurement bounds. Compare both arms with synchronized clocks. Receipt
time can lag PostgreSQL, so investigate near-boundary records separately.
A start is distinct from completion. The historical counter samples alone
cannot establish the stronger gate.

Version 2 separates occupancy percentiles in counts from duration
percentiles in milliseconds. Keep each successful, refused, failed,
unresolved and driver outcome. Each measured offer retains the scheduled
offset, tenant, operation, outcome, elapsed milliseconds, unresolved marker
and driver lag. Match open-loop slots and reconcile every tenant and
operation with its terminal totals before interpreting the trial.

Run the following with the digest from the verified parent report. Use an
output path outside the measured trial and keep it alongside the raw file.

~~~text
python -m scripts.enterprise_load_forensics .tmp/lab-1/sustained/synchronous/sustained-fixed-degraded.json --sha256 $digest --output .tmp/lab-1/forensics.json
python -m scripts.enterprise_observer_calibration --candidate $sha --output .tmp/lab-1/calibration
python -m scripts.enterprise_recovery_drills --candidate $sha --output .tmp/lab-1/recovery.json
~~~

The first command records outcomes by scheduled second and a ten-second
margin around each fault, renewal and timed checkpoint. Event windows can
overlap. Never sum them. Earlier reports lack the per-offer data. Preserve
their tenant totals and mark temporal attribution unavailable.

The calibration uses four healthy trials with worker and driver diagnostics
off, on, on, off. API timing and proxy logging stay enabled. Before warmup
each trial measures bootstrap, owner-authorized API renewal, API renewal and
bootstrap for the three tenants. This bounds a fixture cost under idle
conditions. The historical sustained gate retains bootstrap renewal.
Do not substitute diagnostic results for workload acceptance.

The recovery command requires version-compatible pg_dump and pg_restore in
PATH, a development environment with the Enterprise extras and a clean
candidate checkout. It starts its own Patroni project, then runs real HTTP
and process tests against disposable databases. Test traffic repeatedly
reads the authenticated summary and evaluates governed invoice actions.
A separate loopback billing target commits and closes its socket. The worker
stops at a pipe barrier before observation. Check the target history, then
kill one writer and isolate the other in separate trials. Replacements
receive only the observer credential. Require natural lease expiration,
fence advancement, the original operation ID, exactly one target revision,
a matching digest receipt and dependent-step completion. Release the
surviving writer only after recovery. Its actual dispatch, lease, and
settlement checks must fail. These are independent fault drills under
authenticated traffic, separate from the 15/s operating profile.

Inspect the sampled blocking graphs, restricted query IDs and [claim
decision](claim-availability.md). Phase timers overlap. A lock acquisition
includes a database round trip, and interval to transaction exit includes
validation and commit confirmation. Only the sampled server wait event
identifies a SyncRep wait. Query IDs can change across databases and
PostgreSQL versions. Compare normalized operations. Keep pool wait,
thread dispatch, upstream service, event-loop and CPU throttling distinct.
Use [Psycopg pool behavior](https://www.psycopg.org/psycopg3/docs/advanced/pool.html),
[open and closed workloads](https://grafana.com/docs/k6/latest/using-k6/scenarios/concepts/open-vs-closed/)
and [overload handling](https://sre.google/sre-book/handling-overload/)
when interpreting saturation. Do not increase every queue to conceal a
deadline miss.


### Container samples during credential renewal

The driver pins Compose service identities from the first observation.
Dedicated projects require both API and worker replicas, both peers, Studio,
telemetry and either local PostgreSQL or the three Patroni members and etcd.
Only the planned outage can remove a service from that observation. A missing,
duplicate, replaced or incomplete service sample fails the trial.

The [Compose run](https://docs.docker.com/reference/cli/docker/compose/run/)
bootstrap jobs are short lived and removed on exit. Each has a unique name,
tenant, invocation and completion times and exit status in
`diagnostics.bootstrap_lifetimes`. These timestamps cover the Compose command.
The driver issues separate concurrent [stats requests](https://docs.docker.com/reference/cli/docker/container/stats/)
for any such jobs seen during sampling. Inspect `samples[].bootstraps` for
observed values or an explicit removal record. The latter requires an
independent inventory check showing that the named job disappeared and
a successful bootstrap exit by drain. Never fill a missing transient metric
with zero. Missing service statistics, an unconfirmed exit or a failed
stats request for a surviving container still invalidate the trial.

### Workflow observations and fixture teardown

Use a fresh output path for each trial. Retain the harness commit separately
from the application commit and inspected service image. A new harness or a
new experiment cannot retrospectively correct an older observation.

The driver evaluates the single launch response and every status response,
including GET 20. It sleeps 500 ms before each GET, retaining the 25 s
journey timeout. Success requires the same requester, definition, revision,
run and digest job, successful run and step, boolean true match and both
digests equal to the expected fixture digest. Never resubmit for observation.

* Each measured offer counts once. Correct outcomes through the deadline
  are timely. Later correct outcomes are late. Successful rate divides OK
  journeys by elapsed seconds including drain. Timely goodput uses planned
  seconds. Successful p99 includes late successes.
* Admission and backpressure refusals and driver misses retain their separate
  categories. A refused poll may leave admitted work pending.
* A running final reply yields `workflow_not_observed`. This, failed, cancelled
  or uncertain workflows, identity or digest mismatches, malformed evidence,
  transport errors and timeouts are distinct outcomes within other failures.
  Only outstanding business writes count as unresolved effects.

Keep `~/.syndra/benchmark-evidence/` outside shared reports. The private
directory key is SHA-256 of the filesystem-encoded resolved trial JSON path.
Use `scripts.enterprise_workflow_evidence.private_directory(report_path)`
locally. The driver flushes one private `workflow-observations.jsonl` entry
per launched workflow, including warmup, even on exception unwinding.
Limits are 60,000 launches and 2,048 bytes per entry. Poll zero is
the launch response. The attempted poll count can exceed the last validated status
poll. With diagnostics enabled, the measured offer index joins the timeline
from zero. A hard kill may leave an incomplete journal.

After drain the local qualification and synchronous wrappers stop writers.
A separate read-only repeatable snapshot in `workflow-state.json` retains
run, job, attempt and runtime audit facts. Count running, queued due and
queued future jobs independently. Bind project, database, tenant, requester,
definition, revision, offer ID (idempotency key), run ID and job ID. If a
response was lost, use the exact remaining keys to recover missing IDs.
Later observations never replace the measured outcome or latency.

Inspect `cleanup.jsonl` privately for project, capture duration, readback
digests and decision. Only a completed driver and verified reconciliation
authorize removal of owned volumes. On interruption or capture failure
preserve the stopped fixture. Keep credentials and payloads out of reports.
Recover under owner control from a read-only copy without restarting
dispatch, retrying jobs or pruning volumes.

### Correlating healthy and mixed pressure

On synchronous diagnostic trials, `diagnostics.request_steps[i][n]` is the
synthetic HTTP ID of step n in measured offer i. Both indices start at zero.
An offer can have zero sends or up to 21, including the initial workflow POST
and 20 status polls. Look up that ID in `timing.ingress_steps` and the sampled
API records. Missing ingress or API observations remain unknown. Preserve
the original outcome for every offer. The proxy also sees warmup requests.
Use the verified digest with `scripts.enterprise_load_forensics` to obtain
the observed joins, worker claim breakdowns and CPU counter deltas. Old
reports without this mapping retain their original aggregate scope.

Each API and worker process has its own random diagnostic label. The three
synthetic worker tenants alpha, beta and gamma map to t1, t2 and t3. Never
subtract cumulative CPU counters across process restarts. Worker claim counts
include empty polls and exceptions separately. API timers can span multiple
transactions within a request. A shared or exclusive organization lock
interval through transaction exit includes commit confirmation.

The primary samples standby write, flush and replay acknowledgement lag.
These are cumulative observations with nulls during idle periods. A write
acknowledgement includes receipt and local writing. It does not isolate
network transit. LSN gaps have units of bytes. Keep WAL and SyncRep wait
samples separate from cumulative SQL execution and lock durations.

The mixed profile previously spent substantial time waiting for organization
locks. During action intake and dispatch the service now fetches agent state,
the current policy and the latest revision together. Each operation uses
a fresh read after its existing authority barrier, with the same restricted
role, row isolation, live checks and atomic audit writes. Historical policy
simulation keeps its explicit version lookup. The one-statement read
shortens the protected path. Measure the full workload independently
before drawing conclusions about throughput.
