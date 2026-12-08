"""An isolated-process core WebAssembly reference backend for local qualification."""
from __future__ import annotations

import math
import os
import signal
import struct
import subprocess
import sys
import threading
import time
from contextlib import nullcontext, suppress
from dataclasses import dataclass
from enum import IntEnum
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal, Protocol

WASMTIME_VERSION = "51.0.0"
MAX_MODULE_BYTES = 64 * 1024
LINEAR_MEMORY_BYTES = 4 * 1024 * 1024
WINDOWS_JOB_MEMORY_BYTES = 256 * 1024 * 1024
MAX_WALL_SECONDS = 3.0
GUEST_FUEL = 500_000
_CORE_WASM_HEADER = b"\x00asm\x01\x00\x00\x00"
_ARGUMENT = struct.Struct(">q")
_REPLY = struct.Struct(">Bq")


class IsolationStatus(IntEnum):
    SUCCEEDED = 0
    INVALID_REQUEST = 1
    INVALID_MODULE = 2
    IMPORT_DENIED = 3
    INVALID_ABI = 4
    INSTANTIATION_FAILED = 5
    FUEL_EXHAUSTED = 6
    GUEST_TRAP = 7
    PROVIDER_UNAVAILABLE = 8
    DEADLINE_EXCEEDED = 9
    WORKER_FAILED = 10


@dataclass(frozen=True)
class IsolationRequest:
    module: bytes
    argument: int


@dataclass(frozen=True)
class IsolationResult:
    status: IsolationStatus
    output: int | None = None


class IsolationProvider(Protocol):
    @property
    def hosted_qualified(self) -> bool: ...

    def execute(self, request: IsolationRequest) -> IsolationResult: ...


def _wasmtime_root() -> Path | None:
    try:
        package = distribution("wasmtime")
    except PackageNotFoundError:
        return None
    if package.version != WASMTIME_VERSION:
        return None
    entry = Path(package.locate_file("wasmtime/__init__.py")).resolve()
    return entry.parent.parent if entry.is_file() else None


def _valid_module_frame(module: bytes) -> bool:
    return type(module) is bytes and len(module) <= MAX_MODULE_BYTES and module.startswith(_CORE_WASM_HEADER)


def _worker_command(wasmtime_root: Path) -> list[str]:
    # Invoke the base interpreter directly. Windows virtual environment launchers start a second process.
    interpreter = Path(getattr(sys, "_base_executable", sys.executable)).resolve()
    return [str(interpreter), "-I", "-S", "-B", str(Path(__file__).resolve()), str(wasmtime_root)]


def _exchange(process: subprocess.Popen, frame: bytes, deadline: float) -> IsolationResult:
    reply = []

    def transfer() -> None:
        try:
            with process.stdin:
                process.stdin.write(frame)
            with process.stdout:
                reply.append(process.stdout.read(_REPLY.size + 1))
        except (OSError, ValueError):
            return

    transfer_thread = threading.Thread(target=transfer, daemon=True)
    transfer_thread.start()
    transfer_thread.join(max(0, deadline - time.monotonic()))
    if transfer_thread.is_alive() or time.monotonic() >= deadline:
        return IsolationResult(IsolationStatus.DEADLINE_EXCEEDED)
    process.wait(timeout=max(0, deadline - time.monotonic()))
    if process.returncode != 0 or not reply or len(reply[0]) != _REPLY.size:
        return IsolationResult(IsolationStatus.WORKER_FAILED)
    code, output = _REPLY.unpack(reply[0])
    try:
        status = IsolationStatus(code)
    except ValueError:
        return IsolationResult(IsolationStatus.WORKER_FAILED)
    return IsolationResult(status, output if status is IsolationStatus.SUCCEEDED else None)


class WasmtimeComputeProvider:
    """Run only the signed integer compute ABI in a fresh process for each validation job."""

    @property
    def hosted_qualified(self) -> Literal[False]:
        return False

    def __init__(self, *, timeout_seconds: float = MAX_WALL_SECONDS):
        if not math.isfinite(timeout_seconds) or not 0 < timeout_seconds <= MAX_WALL_SECONDS:
            raise ValueError("The deadline must be positive and at most three seconds")
        self._timeout_seconds = timeout_seconds

    def execute(self, request: IsolationRequest) -> IsolationResult:
        if type(request.argument) is not int or not -(2**63) <= request.argument < 2**63:
            return IsolationResult(IsolationStatus.INVALID_REQUEST)
        if not _valid_module_frame(request.module):
            return IsolationResult(IsolationStatus.INVALID_MODULE)
        wasmtime_root = _wasmtime_root()
        if wasmtime_root is None or (os.name != "nt" and sys.platform != "linux"):
            return IsolationResult(IsolationStatus.PROVIDER_UNAVAILABLE)

        deadline = time.monotonic() + self._timeout_seconds
        frame = _ARGUMENT.pack(request.argument) + request.module
        try:
            with TemporaryDirectory(prefix="syndra-wasm-") as workdir:
                return self._run_worker(wasmtime_root, workdir, frame, deadline)
        except subprocess.TimeoutExpired:
            return IsolationResult(IsolationStatus.DEADLINE_EXCEEDED)
        except OSError:
            return IsolationResult(IsolationStatus.PROVIDER_UNAVAILABLE)

    @staticmethod
    def _run_worker(wasmtime_root: Path, workdir: str, frame: bytes, deadline: float) -> IsolationResult:
        windows = os.name == "nt"
        environment = {"TMP": workdir, "TEMP": workdir, "TMPDIR": workdir}
        if windows:
            environment["SystemRoot"] = os.environ.get("SystemRoot", r"C:\Windows")
        # No guest bytes reach stdin before the OS resource controls are attached.
        with subprocess.Popen(
            _worker_command(wasmtime_root), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, cwd=workdir, env=environment, close_fds=True,
            start_new_session=not windows,
            creationflags=subprocess.CREATE_NO_WINDOW if windows else 0,
        ) as process:
            try:
                if time.monotonic() >= deadline:
                    return IsolationResult(IsolationStatus.DEADLINE_EXCEEDED)
                job = nullcontext()
                if windows:
                    from ._windows_isolation import bound_job

                    job = bound_job(process.pid, WINDOWS_JOB_MEMORY_BYTES)
                with job:
                    return _exchange(process, frame, deadline)
            finally:
                if process.poll() is None:
                    with suppress(ProcessLookupError):
                        if windows:
                            process.kill()
                        else:
                            os.killpg(process.pid, signal.SIGKILL)
                process.wait()


def _compute(wasmtime, module_bytes: bytes, argument: int) -> IsolationResult:
    config = wasmtime.Config()
    config.consume_fuel = True
    config.parallel_compilation = False
    config.cranelift_opt_level = "none"
    config.max_wasm_stack = 256 * 1024
    config.wasm_threads = False
    config.wasm_relaxed_simd = False
    config.wasm_simd = False
    config.wasm_component_model = False
    config.wasm_stack_switching = False
    config.wasm_gc = False
    config.wasm_function_references = False
    config.wasm_tail_call = False
    config.wasm_exceptions = False
    config.wasm_memory64 = False
    config.wasm_multi_memory = False
    config.wasm_custom_page_sizes = False
    config.wasm_wide_arithmetic = False
    engine = wasmtime.Engine(config)
    try:
        module = wasmtime.Module(engine, module_bytes)
    except wasmtime.WasmtimeError:
        return IsolationResult(IsolationStatus.INVALID_MODULE)
    if module.imports:
        return IsolationResult(IsolationStatus.IMPORT_DENIED)
    exports = module.exports
    if len(exports) != 1 or exports[0].name != "run" or not isinstance(exports[0].type, wasmtime.FuncType):
        return IsolationResult(IsolationStatus.INVALID_ABI)
    signature = exports[0].type
    i64 = wasmtime.ValType.i64()
    if signature.params != [i64] or signature.results != [i64]:
        return IsolationResult(IsolationStatus.INVALID_ABI)
    store = wasmtime.Store(engine)
    store.set_limits(memory_size=LINEAR_MEMORY_BYTES, table_elements=1024, instances=1, tables=1, memories=1)
    store.set_fuel(GUEST_FUEL)
    try:
        instance = wasmtime.Instance(store, module, [])
        output = instance.exports(store)["run"](store, argument)
    except wasmtime.Trap as exc:
        status = (
            IsolationStatus.FUEL_EXHAUSTED
            if exc.trap_code is wasmtime.TrapCode.OUT_OF_FUEL else IsolationStatus.GUEST_TRAP
        )
        return IsolationResult(status)
    except wasmtime.WasmtimeError:
        return IsolationResult(IsolationStatus.INSTANTIATION_FAILED)
    return IsolationResult(IsolationStatus.SUCCEEDED, output)


def _worker_main(wasmtime_root: str) -> None:
    frame = sys.stdin.buffer.read(_ARGUMENT.size + MAX_MODULE_BYTES + 1)
    module = frame[_ARGUMENT.size:]
    if not _valid_module_frame(module):
        result = IsolationResult(IsolationStatus.INVALID_MODULE)
    else:
        sys.path.append(wasmtime_root)
        import wasmtime

        (argument,) = _ARGUMENT.unpack_from(frame)
        result = _compute(wasmtime, module, argument)
    sys.stdout.buffer.write(_REPLY.pack(result.status, result.output or 0))


if __name__ == "__main__":
    _worker_main(sys.argv[1])
