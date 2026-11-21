# Enterprise preview verification

This file records the original preview. See the [subsequent implementation verification](completion.md) for later source changes and test evidence.

The host used Windows, Python 3.12, Node.js 22, Docker Desktop Linux engine 29.9.3, and PostgreSQL 16 for isolated integration cases. Compose used PostgreSQL 17.9. Test inputs and connector targets were disposable local resources.

## Executed checks

| Check | Result |
| --- | --- |
| Enterprise Python integration and protocol suite | 21 passed, including the rerun with official MCP SDK 2.3.0. Twelve focused package tests passed in the same run. The tests used live TCP, independent official MCP client/server in JSON and SSE modes, PostgreSQL row security, and a separate runtime worker process |
| Integrated Compose | Passed at `634c525`. The browser, API, worker, database, MCP peer and OTel collector ran as separate local services |
| Backup restore | Created a custom-format dump and restored it into a separate database. Both organizations retained the same audit sequence and digest. The final browser and restore run took 1.968 seconds |
| Enterprise browser | Eight Chromium states passed the axe checks, including the real gateway, approval and investigations views. An exact approval was exercised in the browser before the API verified the resulting change. Zero page errors or external requests were reported |
| Public showcase | 18 Chromium accessibility states passed, with zero API or external requests |
| Studio unit tests | 205 tests across 49 files passed after lint and TypeScript checks, with enterprise output excluded from local Studio packaging |
| Framework examples | Generic Python, TypeScript, LangChain, LangGraph, OpenAI Agents SDK and CrewAI invoked the live MCP gateway. Spring Boot 4.1.2 retrieved a verified counter receipt from Compose |
| OpenTelemetry | The real Compose collector received trace batches and HTTP metric data points. Full queue-to-worker and external connector trace correlation remains open |
| Helm | Helm 3.19.4 strict lint and rendering passed using a restricted network and external identity/database values. A live Kubernetes context was unavailable |
| Local packaging metadata | Focused packaging and audit tests passed after the enterprise extra was registered |
| Source security scan | Local scanner completed with zero findings in 1,159 scanned files in the qualified source tree. This is source scanning evidence |
| Connected customer repair | 94 tests passed, including the disposable application and real PostgreSQL effect checks. This is the existing connected repair integration |
| VS Code | 104 tests passed. Extension lint and compilation passed |
| Installed wheel and native CLI | Verified the local wheel and sdist manifests, installed the enterprise extra into a fresh environment and exported OpenAPI using the installed package. Native deterministic quickstart reached verification and final review |
| Full local Python sweep | 2,150 passed and 54 skipped. The sweep recorded 10 failures while running tactical builds in parallel. The branding check and package metadata fixture were corrected, and a dedicated rerun passed all 15 legacy MCP tests plus five branding checks. The full suite has not been rerun as one job on the final source |
| Dependency audits | npm and the updated Python environment reported zero known vulnerabilities. The earlier audit identified pins that were updated. The generated CycloneDX Python SBOM includes 64 components and is reproducible through the CI definition |
| Release promotion CI | The workflow definition is included. Remote results are pending a reviewed branch push |

## Measured gateway bursts

The runs sent one simultaneous request per client to one tenant and connector using loopback nginx, the real gateway, persisted authorization, and the owned MCP peer. The default connector admitted at most 12 simultaneous operations. The elapsed time includes Windows-to-WSL networking and host contention. Successful requests per second is completion count divided by burst duration.

| Clients | HTTP 200 | HTTP 429 | HTTP 500 | Transport errors | All-response p50 / p95 / p99 (ms) | Successful requests per second |
| ---: | ---: | ---: | ---: | ---: | --- | ---: |
| 10 | 10 | 0 | 0 | 0 | 864.38 / 887.69 / 887.69 | 10.28 |
| 100 | 12 | 88 | 0 | 0 | 987–1118 / 2097.78 / 2116.39 | 5.60 |
| 1,000 | 12 | 988 | 0 | 0 | 8608.37 / 10592.26 / 10770.04 | 1.11 |

At 1,000 clients the preliminary nginx config yielded 202 HTTP 500 responses and 544 transport errors. The hardened config increased connection capacity and rejects excess proxy connections with HTTP 429. It kept the connector's execution limit in force. The 1,000-client latency and admitted fraction block a production throughput claim.

After the hardened bursts, Docker's point samples reported 75.37 MiB for the API, 74.94 MiB for PostgreSQL and 44.27 MiB for the worker. The database measured 9,459,379 bytes. These are post-burst resource samples. Peak resource, sustained-load, and multi-connector measurements remain open.

Machine-readable evidence is under [evidence](evidence). Reproduce the local acceptance workload with the MCP override active and Studio's browser dependencies installed.

```powershell
python -m scripts.enterprise_preview_acceptance --browser --restore --benchmark --output .tmp/enterprise-performance.json
```

The restore option creates a new disposable database in the preview cluster. The benchmark uses the preview organizations and creates registered agents, policies, actions and audit events.
