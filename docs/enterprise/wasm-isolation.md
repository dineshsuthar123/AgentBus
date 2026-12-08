# Core WebAssembly compute isolation

The `IsolationProvider` interface returns a structured result from a bounded execution request. `WasmtimeComputeProvider` implements a local reference backend for binary core WebAssembly `(i64) -> i64` computation. Hosted execution is disabled. The backend exposes no tenant endpoint or workflow job type and reports `hosted_qualified = False` on every host.

## Contract

A request supplies a core Wasm version 1 binary of up to 64 KiB and one signed 64-bit integer. The module must export exactly one function named `run`, with one signed 64-bit integer argument and result. It must declare zero imports. A start function, when present, consumes the same fuel budget as the exported function. Each job gets a fresh Wasmtime instance and engine.

| Control | Enforcement |
| --- | --- |
| Filesystem, credentials, network, metadata, processes | The guest receives an integer and zero host capabilities. The helper receives only its private temporary-directory environment and Windows `SystemRoot` where applicable. It uses an empty working directory and no inherited handles apart from its standard streams. |
| Guest resources | 4 MiB of linear memory, one memory, one table of up to 1,024 entries, a 256 KiB Wasm stack and 500,000 fuel units. The engine disables threads and parallel compilation. |
| Wall time and lifecycle | A deadline of at most three seconds covers the protocol exchange, compilation, execution and process exit. Time spent starting the helper counts against the budget. On Windows it attaches a Job Object before sending the request. The job limits committed memory to 256 MiB and active processes to one, and kills remaining job members on close. On Linux the helper starts in a new process group and the parent terminates it on timeout. A native process memory cap requires an outer Linux sandbox. |
| Output | Guest output is a single signed 64-bit result. The parent accepts a fixed nine-byte reply containing a status byte and result word. Oversized, partial or malformed replies fail the job. Stderr is discarded. |
| Cleanup | The parent waits for the helper and removes its temporary working directory. |

Wasmtime is a native runtime and compiler. Its software sandbox is the boundary that enforces the guest's zero-import ABI. Windows Job Objects enforce the process quotas above. The helper still runs under the same host account, and the host has yet to demonstrate containment if that native runtime were compromised. Enterprise qualification requires an independently managed OS or VM boundary with a per-job identity, filesystem and network policy, metadata isolation, host CPU and RAM quotas, and verified process-tree cleanup. Docker Compose with its default runtime leaves that qualification open. [Wasmtime security model](https://docs.wasmtime.dev/security.html) · [Windows Job Object limits](https://learn.microsoft.com/en-us/windows/win32/api/winnt/ns-winnt-jobobject_extended_limit_information)

## Run local verification

Install the reviewed Wasmtime wheel into an isolated environment, then run the provider tests from the repository root.

```sh
python -m pip install "wasmtime==51.0.0" pytest
python -m pytest -q tests/enterprise/test_isolation.py
```

The suite executes benign modules through real helper processes. It checks independent state, absence of guest host capabilities, memory growth and out-of-bounds handling, fuel exhaustion in both lifecycle phases, timeout termination, temporary directory cleanup and the parent-side output bound. The API returns `PROVIDER_UNAVAILABLE` when the reviewed dependency or a supported local platform is unavailable. Treat an engine upgrade as a new qualification run and check the upstream advisory list. [Wasmtime 51.0.0](https://pypi.org/project/wasmtime/51.0.0/) · [Wasmtime advisories](https://github.com/bytecodealliance/wasmtime/security/advisories)
