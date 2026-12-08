# Supervised Enterprise evaluation

Use this walkthrough for one governed invoice update, an interrupted observation, and a signed evidence bundle. The reference run uses an owned loopback deployment with PostgreSQL 17.9, **local** database durability, recovery enrollment off, and admission explicitly **off**. It uses a persistent SQLite invoice target, one API replica, and a replacement worker with observation access only. Both reviewers are disposable identities provisioned by the harness. [Mediation profile](mediation.md) · [Compose configuration](../../deploy/compose/mediation.override.yaml)

## Install and verify the exact build

Use Windows or Linux with Git, Python 3.12, GitHub CLI with repository read access, PostgreSQL server utilities on PATH, Node.js 22 or newer, a local Docker engine with Compose, and Playwright Chromium. The commands below use PowerShell. On Linux use the virtual environment's `.venv/bin/python`, `npm` and `npx`. Keep one new checkout and an unused loopback port, 17883 in this example. [Public package installation](../getting-started/install.md)

Select the exact branch and full qualification SHA for the handoff. Use `main` for qualifications produced there or the Enterprise branch for its published qualifications. The verifier matches the two workflow inventories, artifact digests, supply-chain provenance, and fresh installed-wheel checks. It saves the GitHub artifact and a verified copy of the inner invoice ZIP under `.tmp/delivery/signed-invoice/`. The output directory must be new.

~~~powershell
$Branch = 'feature/syndra-enterprise-20261120'
git clone --branch $Branch --single-branch https://github.com/dineshsuthar123/AgentBus.git syndra-evaluation
Set-Location syndra-evaluation
$Qualification = '<full pushed qualification SHA>'
git checkout --detach $Qualification
python -m venv .venv
$Python = '.venv/Scripts/python.exe'
& $Python -m pip install '.[enterprise]' 'PyYAML==6.0.3'
& $Python -m scripts.verify_enterprise_candidate --branch $Branch --commit $Qualification --output .tmp/delivery
~~~

For an already qualified run, the delivery observation contains the exact general and Enterprise workflow URLs and the downloaded invoice artifact ID. The verifier trusts the authenticated GitHub API's artifact identity, source SHA, and **outer** archive digest. It separately matches the **inner** ZIP against its manifest, checks the signed inventory ranges and receipt linkage offline, and records the Studio job's earlier witness and archive readback. The public trust files inside the verified artifact identify its fixture witness. Customer custody requires registry, checkpoint, and inventory pins obtained independently. The local file archive demonstrates readback. [Candidate verifier](../../scripts/verify_enterprise_candidate.py) · [Audit inventory verifier](audit-inventory-verifier.md)

## Run the owned profile

The fixture host installs the same Python dependencies as above and the Studio browser dependency. Build the two images from the frozen application in the [qualification manifest](../enterprise-readiness/evidence/ha-degradation-qualification-manifest.json). The observer workflow also builds its own Studio and service images at the qualification commit for that workflow's independent journey. Keep that image source distinct from the frozen application used for the local rehearsal.

~~~powershell
npm.cmd ci --prefix studio
Push-Location studio
npx.cmd --no-install playwright install chromium
Pop-Location

$Application = 'a1fc4b13fa8657b05700774bd9e42e92b49344d3'
New-Item -ItemType Directory -Path .tmp/application | Out-Null
git archive --format=tar --output=.tmp/application.tar $Application
tar -xf .tmp/application.tar -C .tmp/application
docker pull postgres:17.9-bookworm
docker build --label "org.opencontainers.image.revision=$Application" -f .tmp/application/deploy/compose/service.Dockerfile -t syndra-evaluation-api .tmp/application
docker build --label "org.opencontainers.image.revision=$Application" -f .tmp/application/deploy/compose/studio.Dockerfile -t syndra-evaluation-studio .tmp/application
& $Python -m scripts.enterprise_mediation_acceptance --service-image syndra-evaluation-api --studio-image syndra-evaluation-studio --port 17883 --output .tmp/invoice
~~~

On a Linux workstation without Chromium system libraries, add `--with-deps` to the Playwright install command where the operator can install OS packages. The fixture generates short-lived Studio and workload credentials, separate target writer and observer credentials, and separate witness append and read credentials. The browser automation uses the preview token form. For a supervised customer deployment, provision the corresponding people, service identities, TLS and secrets before sign-in. [Identity profiles](integration-profiles.md) · [Verified invoice contract](verified-connectors.md)

| Step | What to inspect |
| --- | --- |
| First sign-in | At `http://127.0.0.1:17883/enterprise/`, enter the fixture's token in **Access token**, select **Connect**, and confirm the tenant and reviewer in the session. The reference command automates both browser sessions. Independently provisioned deployments use the configured HTTPS Studio and IdP. |
| Exact review | In **Approvals**, open `http.business.invoice.set_status` for the reviewed invoice. Check its action ID and fingerprint against `expected-review.json`, and confirm `{"expected_revision":0,"status":"approved"}`. The invoice operator and security administrator each enter a reason, attest to the exact fingerprint, and approve in order. The harness also approves a second owned action for the lockdown check. |
| Pending or uncertain result | When the target commits and its response is lost, the original action stays `DISPATCHED` and the receipt endpoint returns 409. Inspect its action and operation IDs and the signed dispatch checkpoint. Keep that operation identity for observation. If the observer cannot prove the historical revision, leave the outcome uncertain and follow the existing reconciliation procedure. |
| Verified result | Open the reviewed action in **Verification** after the observer-only worker confirms its retained operation and revision. Match the receipt and target history to the original operation. The workflow advances from the same attempt. |
| Download evidence | In **Audit ledger**, select **Export audit evidence**. The fixture packages this export with the reviewed request, target history, checkpoints and archive ranges in `signed-invoice-evidence.zip`. Read `bundle.json` for the ZIP digest and pins. |

The command triggers lockdown from **Organization**, verifies the new dispatch refusal, revokes the preview workload credential, and tears down its project and generated credentials after exporting the evidence. Keep the verified ZIP and its digest alongside any independently retained pins. On a deployment you operate, revoke or rotate the evaluation identities at their issuers, retire the test connector credentials, and preserve the signed archive. If a restore or cutover is needed, quarantine before exposure, fence old writers, reconcile independent inventory and receipts, bind the reviewed database, and activate only after acknowledgement. [Operator recovery procedure](recovery-incarnation.md)

For offline receipt and signature checks, first validate the ZIP hash from the producing run or a separately authenticated handoff. Extract it to a fresh directory and use the pinned verifier. For a customer-administered run, supply the registry, final checkpoint, and inventory digest through independent channels. For live witness readback, add `--witness-origin` and `--witness-ca` and provision the scoped read credential separately. [Custody inputs and verification](mediation.md#evaluate-with-independent-custody)

~~~powershell
$Manifest = Get-Content -Raw .tmp/invoice/bundle.json | ConvertFrom-Json
$Zip = Join-Path .tmp/invoice $Manifest.filename
if ((Get-FileHash -Algorithm SHA256 -LiteralPath $Zip).Hash -ne $Manifest.sha256) { throw 'Invoice bundle digest mismatch' }
Expand-Archive -LiteralPath $Zip -DestinationPath .tmp/invoice-unpacked
& $Python -m scripts.enterprise_mediation_evidence .tmp/invoice-unpacked --inventory-sha256 $Manifest.inventory_sha256 --registry .tmp/invoice/trust/registry.json --checkpoint .tmp/invoice/final-checkpoint.json
~~~

These commands use the owned rehearsal's original files as its trust source. For an independently administered evaluation, substitute the separately obtained digest, registry, and checkpoint before verifying.

## Apply the measured capacity scope

For a separate stream-heavy evaluation, select fixed admission explicitly through the [optional Compose override](../../deploy/compose/admission.override.yaml) or `SYNDRA_ENTERPRISE_ADMISSION=fixed`. The application defaults to off. Adaptive is opt-in. In the matched slow-stream runs fixed delivered 828 of 875 offers on time. Adaptive delivered 533, with 327 of its 342 refusals attributed to tenant admission. Adaptive's shared execution estimate also decreases the per-tenant bound.

The six-minute synchronous fixed trial delivered 5,361 of 5,400 offers on time at 15 offered journeys/s, with 39 refusals, zero unresolved effects, and one timed checkpoint. That measured reference applies to the recorded workload, hardware, unenrolled database, and two-API/two-worker topology. The signed invoice run uses local durability, and the protected recovery procedure has its own qualification. Capacity for a customer, each tenant's deadline attainment, independent-host fencing, a DCS quorum, and immutable retention require their own evidence. [Synchronous load and recovery results](../enterprise-readiness/ha-degradation-continuation.md)

Before a customer-run evaluation, supply the chosen tenant, a reviewed numeric HTTPS target and connector revision, persistent target history, writer and observer identities, both human reviewers, an approved IdP and Studio origin, a pinned TLS witness and its separate read identity, and the operator's external authority and custody storage. A customer-managed retention claim also needs the expected owner, retention configuration, and an independent readback of that configuration. [External identity and retention inputs](mediation.md#evaluate-with-independent-custody)

## Read post-control evidence

Use the acknowledgement and the subsequent authorization observation as separate facts. The control response records the client boundary, and the audit event is independently observed after commit. The probe keeps its first response, request ID, ordered follow-ups, and stable credential or action identity. It allows up to six attempts within six seconds. A 429 alone establishes capacity rejection. Transport uncertainty leaves a dispatch probe inconclusive, with only read-only observation allowed after an ambiguous send. The controlled counter cases also read retained dispatch, reconciliation and target records directly.

Three published first-use responses remain inconclusive for authorization. They were the preissued revoke in combined adaptive, and cancellation and lockdown in combined fixed. All three were 429. The two successor runs used the frozen application, the same trial definitions, and the new harness. In the fixed successor, revoke progressed from 429 to 401, the preissued revoke from 429, 429 to 401, and cancellation from 429, 429 to 409. Lockdown returned 423 on its first attempt. The adaptive successor returned 401, 401, 409 and 423 on first use. The direct database checks found no dispatch or effect for any cancelled or locked counter.

Reproduce this bounded check with the [synchronous runner](../../scripts/enterprise_ha_load.py) and a copy of the [published plan](../../deploy/compose/ha-degradation-plan.json) whose trial list retains only `combined-adaptive` and `combined-fixed` in that order. Use the image IDs and configuration recorded in the evidence. This is a control verification run, and the thirteen-trial capacity record remains the operating reference. [Historical and successor control records](../enterprise-readiness/evidence/evaluator-handoff-qualification.json)

## Clean rehearsal

The first clean Windows rehearsal completed in **248.422 seconds** through fixture cleanup. It used Python 3.12.10, Node v24.23.0, Docker 29.9.3, and Compose 5.7.0. The application images were rebuilt from the recorded frozen Git archive with Docker layer caching available. The detached harness was 41587e3312455363598cba1b4c95d6729c326bb4. The Python environment, Node dependencies, and browser location were fresh.

From fixture start, setup through submitted actions took **23.781 seconds**, and the first independently verified operation took **49.375 seconds**. Signed export and live custody checks completed at 87.250 seconds. The invocation, including teardown, took 98.625 seconds. A separate extraction, hash check, and offline signature and receipt verification took 2.273 seconds.

The operator selected the source and port, installed dependencies, built images, and checked the exported evidence. Playwright performed the real Studio sign-ins and review actions. The main setup waits were installing Python dependencies (71.610 seconds) and downloading Chromium (35.656 seconds). Both completed on the first attempt. [Machine-readable rehearsal](../enterprise-readiness/evidence/evaluator-handoff-qualification.json)
