# Temporal recovery comparison

Temporal reconstructs deterministic Workflow state from durable Event History. It can retry an Activity that lost its response. An external target may already have committed when Temporal schedules the next Activity attempt. Target idempotency and independent observation remain application responsibilities. [Temporal durable execution](https://docs.temporal.io/durable-execution) · [Temporal Activities](https://docs.temporal.io/activities)

## Local experiment

The fixture ran Temporal CLI 1.10.1 and its embedded Server 1.32.2 on numeric loopback with file-backed service history, using the Python SDK 1.37.0. A second SQLite database represented application-authoritative target state. Its transaction recorded each Activity attempt and inserted one effect per immutable operation ID. The runner read this database independently of the Activity result. [Fixture source](../../formal/enterprise/evaluations/temporal_counter.py) · [CLI development server](https://docs.temporal.io/cli/command-reference/server)

| Observation | Temporal fixture | Syndra native reference |
| --- | --- | --- |
| Failure boundary | A runner killed an owned Worker after observing the target commit and before the completion response. | The PostgreSQL test killed the Worker after the governed counter committed and before workflow settlement. |
| Recovery | The replacement Worker replayed Workflow state and ran Activity attempt 2. The independent target recorded attempts 1 and 2 and a single committed effect. | The replacement Worker verified the committed counter state and advanced the workflow without redispatching the governed write. |
| Evidence | The recorded Event History included Activity attempt 2, a timed-out Workflow Task, and successful Workflow completion. The target recorded the original commit before the kill. | The reference test verified the stored receipt, counter state, and completed dependent work. |
| Observed latency | The five sequential healthy controls had a 93.09 ms median. The faulted workflow completed 15.041 seconds after the kill with a four-second Activity start-to-close timeout. | The reference test covers one local durability contract. Its timing includes a different harness and database configuration. |

All four Temporal test processes exited and the fixture preserved its independent target and service history. The invocation count and the effect count establish separate observations. The second invocation was safe because the target's unique operation key bounded the resulting writes. The measured times describe this Windows developer fixture. A matched production topology or throughput comparison would require matched persistence, retry and authorization workloads. [Recorded comparison](evidence/architecture-temporal-comparison.json) · [Native reference tests](../../tests/enterprise/test_workflow_counter.py) · [Native application evidence](evidence/architecture-formal-correspondence.json)

## Decision

Keep the PostgreSQL runtime as the orchestration authority. Temporal provides mature workflow history and retries. Adopting its production topology would add independent persistence, Worker operations and service lifecycle. Syndra would still need live authority, exact dispatch permits, effect classification, target-state reconciliation and transactional audit. The experiment establishes worker recovery for the Temporal opt-in fixture. It leaves the case for migrating the deployed runtime unproven. [Temporal Server architecture](https://docs.temporal.io/temporal-service/temporal-server)

## Reproduce on Windows x64

Use an isolated CPython 3.12 virtual environment. Obtain the CLI from the official release and check the archive digest. The Python evaluation environment uses a separate hash-pinned dependency list.

```powershell
$temporalLab = New-Item -ItemType Directory -Path .tmp/temporal-evaluation -Force
$temporalZip = Join-Path $temporalLab.FullName 'temporal-cli-v1.10.1-windows-amd64.zip'
Invoke-WebRequest -Uri https://github.com/temporalio/cli/releases/download/v1.10.1/temporal_cli_1.10.1_windows_amd64.zip -OutFile $temporalZip
$temporalDigest = '5069cdb76569914305ed7c90e1c8406cd27bcb6c2a822fce201a488c34ab074f'
if ((Get-FileHash -LiteralPath $temporalZip -Algorithm SHA256).Hash -ne $temporalDigest) {
    throw 'Temporal CLI release digest mismatch'
}
Expand-Archive -LiteralPath $temporalZip -DestinationPath (Join-Path $temporalLab.FullName 'cli')
python -m venv .tmp/temporal-evaluation/venv
$temporalPython = '.tmp/temporal-evaluation/venv/Scripts/python.exe'
& $temporalPython -m pip install --require-hashes -r formal/enterprise/evaluations/requirements-windows.txt
& $temporalPython formal/enterprise/evaluations/temporal_counter.py compare --cli .tmp/temporal-evaluation/cli/temporal.exe --work-dir .tmp/temporal-evaluation/experiment --output .tmp/temporal-evaluation/result.json
```

The `--work-dir` path must be new for each run. It contains the owned application target, Workflow store and process logs. [Official CLI release](https://github.com/temporalio/cli/releases/tag/v1.10.1) · [Official Python SDK wheel](https://pypi.org/project/temporalio/1.37.0/)
