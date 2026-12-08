"""Verify the reference compute backend with bounded modules in separate processes."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from agentbus.enterprise import isolation
from agentbus.enterprise.isolation import (
    LINEAR_MEMORY_BYTES, MAX_MODULE_BYTES, IsolationRequest, IsolationStatus, WasmtimeComputeProvider,
)

HEADER = b"\x00asm\x01\x00\x00\x00"


@pytest.fixture
def compile_wasm():
    wasmtime = pytest.importorskip("wasmtime")
    if os.name != "nt" and sys.platform != "linux":
        pytest.skip("The reviewed Wasmtime backend runs on Windows and Linux")
    assert isolation._wasmtime_root() is not None, f"Install Wasmtime {isolation.WASMTIME_VERSION}"
    return lambda wat: bytes(wasmtime.wat2wasm(wat))


def test_hosted_lifecycle_stays_disabled_without_reviewed_dependency(monkeypatch):
    def missing(_):
        raise isolation.PackageNotFoundError()

    monkeypatch.setattr(isolation, "distribution", missing)
    provider = WasmtimeComputeProvider()
    assert provider.hosted_qualified is False
    assert provider.execute(IsolationRequest(HEADER, 1)).status is IsolationStatus.PROVIDER_UNAVAILABLE
    assert provider.execute(IsolationRequest(HEADER, True)).status is IsolationStatus.INVALID_REQUEST
    assert provider.execute(IsolationRequest(HEADER, 2**63)).status is IsolationStatus.INVALID_REQUEST
    assert provider.execute(IsolationRequest(b"(module)", 1)).status is IsolationStatus.INVALID_MODULE
    assert provider.execute(IsolationRequest(HEADER + bytes(MAX_MODULE_BYTES), 1)).status is IsolationStatus.INVALID_MODULE


def test_real_compute_uses_fresh_sandbox_state(compile_wasm):
    module = compile_wasm("""
        (module
          (global $state (mut i64) (i64.const 0))
          (func (export "run") (param i64) (result i64)
            global.get $state
            local.get 0
            i64.add
            global.set $state
            global.get $state))
    """)
    provider = WasmtimeComputeProvider()
    assert provider.hosted_qualified is False
    for argument in (23, -4, -(2**63)):
        answer = provider.execute(IsolationRequest(module, argument))
        assert answer.status is IsolationStatus.SUCCEEDED
        assert answer.output == argument


@pytest.mark.parametrize("capability", ["path_open", "environ_get", "sock_open", "proc_exit"])
def test_unavailable_ambient_capabilities(compile_wasm, capability):
    module = compile_wasm(f"""
        (module
          (import "wasi_snapshot_preview1" "{capability}" (func $capability))
          (func (export "run") (param i64) (result i64)
            call $capability
            local.get 0))
    """)
    result = WasmtimeComputeProvider().execute(IsolationRequest(module, 1))
    assert result.status is IsolationStatus.IMPORT_DENIED
    assert result.output is None


def test_invalid_module_and_wrong_abi_fail_closed(compile_wasm):
    provider = WasmtimeComputeProvider()
    broken = provider.execute(IsolationRequest(HEADER + b"\xff", 0))
    assert broken.status is IsolationStatus.INVALID_MODULE
    guest = compile_wasm('(module (func (export "run") (param i32) (result i64) i64.const 1))')
    assert provider.execute(IsolationRequest(guest, 0)).status is IsolationStatus.INVALID_ABI


@pytest.mark.parametrize("module_text", [
    """
        (module
          (func (export "run") (param i64) (result i64)
            (loop $repeat br $repeat)
            local.get 0))
    """,
    """
        (module
          (func $start
            (loop $repeat br $repeat))
          (start $start)
          (func (export "run") (param i64) (result i64) local.get 0))
    """,
])
def test_fuel_applies_to_execution_and_instance_start(compile_wasm, module_text):
    response = WasmtimeComputeProvider().execute(IsolationRequest(compile_wasm(module_text), 0))
    assert response.status is IsolationStatus.FUEL_EXHAUSTED
    assert response.output is None


def test_memory_cap_and_bounds(compile_wasm):
    memory_pages = LINEAR_MEMORY_BYTES // 65_536
    oversized = compile_wasm(f"""
        (module (memory {memory_pages + 1})
          (func (export "run") (param i64) (result i64) local.get 0))
    """)
    growth = compile_wasm(f"""
        (module (memory 1)
          (func (export "run") (param i64) (result i64)
            i32.const {memory_pages}
            memory.grow
            i64.extend_i32_s))
    """)
    out_of_bounds = compile_wasm("""
        (module (memory 1)
          (func (export "run") (param i64) (result i64)
            i32.const 65536
            i64.load))
    """)
    provider = WasmtimeComputeProvider()
    assert provider.execute(IsolationRequest(oversized, 0)).status is IsolationStatus.INSTANTIATION_FAILED
    grown = provider.execute(IsolationRequest(growth, 0))
    assert grown.status is IsolationStatus.SUCCEEDED and grown.output == -1
    assert provider.execute(IsolationRequest(out_of_bounds, 0)).status is IsolationStatus.GUEST_TRAP


def test_parent_kills_timed_out_process_and_cleans_directory(compile_wasm, monkeypatch):
    started = []
    original = subprocess.Popen

    def track(*args, cwd, **kwargs):
        process = original(*args, cwd=cwd, **kwargs)
        started.append((process, Path(cwd)))
        return process

    monkeypatch.setattr(isolation.subprocess, "Popen", track)
    module = compile_wasm('(module (func (export "run") (param i64) (result i64) local.get 0))')
    result = WasmtimeComputeProvider(timeout_seconds=0.00001).execute(IsolationRequest(module, 0))
    assert result.status is IsolationStatus.DEADLINE_EXCEEDED
    [(process, directory)] = started
    assert process.poll() is not None
    assert not directory.exists()


def test_parent_bounds_reply_even_if_local_helper_misbehaves(compile_wasm, monkeypatch):
    monkeypatch.setattr(isolation, "_worker_command", lambda _: [
        sys._base_executable, "-I", "-S", "-B", "-c",
        "import sys; sys.stdin.buffer.read(); sys.stdout.buffer.write(b'x' * 10)",
    ])
    module = compile_wasm('(module (func (export "run") (param i64) (result i64) local.get 0))')
    result = WasmtimeComputeProvider().execute(IsolationRequest(module, 0))
    assert result.status is IsolationStatus.WORKER_FAILED
    assert result.output is None

def test_helper_does_not_inherit_credentials_or_working_directory(compile_wasm, monkeypatch):
    monkeypatch.setenv("SYNDRA_TEST_FAKE_SECRET", "disposable-test-value")
    monkeypatch.setattr(isolation, "_worker_command", lambda _: [
        sys._base_executable, "-I", "-S", "-B", "-c",
        "import os, struct, sys; sys.stdin.buffer.read(); "
        "ambient = bool(os.listdir()) or 'SYNDRA_TEST_FAKE_SECRET' in os.environ; "
        "sys.stdout.buffer.write(struct.pack('>Bq', 0, ambient))",
    ])
    module = compile_wasm('(module (func (export "run") (param i64) (result i64) local.get 0))')
    result = WasmtimeComputeProvider().execute(IsolationRequest(module, 1))
    assert result.status is IsolationStatus.SUCCEEDED
    assert result.output == 0


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object integration")
def test_windows_attachment_failure_prevents_guest_start(compile_wasm, monkeypatch):
    from agentbus.enterprise import _windows_isolation

    def denied(*_):
        raise OSError("Simulated OS policy preventing job attachment")

    monkeypatch.setattr(_windows_isolation, "bound_job", denied)
    module = compile_wasm('(module (func (export "run") (param i64) (result i64) local.get 0))')
    result = WasmtimeComputeProvider().execute(IsolationRequest(module, 1))
    assert result.status is IsolationStatus.PROVIDER_UNAVAILABLE
