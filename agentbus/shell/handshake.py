"""Session-owned daemon bootstrap. Only anonymous pipes carry private material."""

from __future__ import annotations

import hashlib
import os
import queue
import subprocess
import sys
import threading
import uuid
from pathlib import Path

from pydantic import TypeAdapter

from agentbus import __version__
from agentbus.config import AgentBusConfig
from agentbus.control.models import DaemonRegistryEntry, ReadyHandshake
from agentbus.control.registry import DaemonRegistry, process_matches
from agentbus.control.version import CONTROL_PROTOCOL_VERSION
from agentbus.mcp.models import McpServerConfig
from agentbus.security.redaction import safe_child_environment
from agentbus.tools.protocol import ToolResourceBudget

from .transport import ShellConnectionError, Transport

# These two types are forward references in AgentBusConfig.
_CONFIG = TypeAdapter(AgentBusConfig)
_CONFIG.rebuild(
    _types_namespace={
        "McpServerConfig": McpServerConfig,
        "ToolResourceBudget": ToolResourceBudget,
    }
)
_MAX_CONFIGURATION = 4 * 1024 * 1024
_MAX_READY = 32_768


def _child() -> int:
    """Child entry point, isolated from cwd, user site and PYTHONPATH."""
    from agentbus.control.server import serve

    raw = sys.stdin.buffer.readline(_MAX_CONFIGURATION + 1)
    if len(raw) > _MAX_CONFIGURATION or not raw.endswith(b"\n"):
        return 2
    config = _CONFIG.validate_json(raw)
    del raw
    config.validate_static()
    detached = threading.Event()
    # Keep the parent's liveness handle private. In particular, Git for
    # Windows can wait on an inherited stdin pipe until the UI disconnects.
    watch_fd = os.dup(sys.stdin.fileno())
    with open(os.devnull, "rb") as devnull:
        os.dup2(devnull.fileno(), sys.stdin.fileno())

    def watch_parent() -> None:
        try:
            os.read(watch_fd, 1)
        finally:
            os.close(watch_fd)
            detached.set()

    threading.Thread(target=watch_parent, daemon=True).start()
    # Serialize shell owners across concurrent launches. The registry is
    # discovery metadata and cannot act as a mutex before reconciliation.
    directory = Path(sys.argv[1]).parent / "shell" / "owners"
    directory.mkdir(parents=True, exist_ok=True)
    database = os.path.normcase(str(config.state_database_path))
    filename = hashlib.sha256(database.encode()).hexdigest() + ".lock"
    with (directory / filename).open("a+b") as lock:
        if sys.platform == "win32":
            import msvcrt

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        from .continuity import Handoff

        try:
            return serve(
                config=config,
                registry_path=sys.argv[1],
                daemon_id=sys.argv[2],
                json_ready=True,
                idle_timeout=0,
                parent_detached=detached,
            )
        finally:
            Handoff(config.workspace_path, config.state_database_path).retire(
                sys.argv[2]
            )


def check_owner(entry: DaemonRegistryEntry, process: subprocess.Popen[bytes]) -> None:
    # A Windows venv launcher can retain a wrapper PID different from the
    # interpreter PID on its private pipe. Pin both process identities.
    if (
        process.poll() is not None
        or not process_matches(entry)
        or (os.name != "nt" and entry.pid != process.pid)
    ):
        raise ShellConnectionError(
            "Daemon process identity changed. Start a new session."
        )


def _bind(
    ready: ReadyHandshake,
    registry: DaemonRegistry,
    daemon_id: str,
    database: Path,
    process: subprocess.Popen[bytes],
) -> tuple[DaemonRegistryEntry, Transport]:
    entry = registry.get(daemon_id)
    if not (
        ready.daemon_id == entry.daemon_id == daemon_id
        and ready.host == entry.host == "127.0.0.1"
        and ready.port == entry.port
        and ready.port > 0
        and ready.pid == entry.pid
        and ready.agentbus_version == entry.agentbus_version == __version__
        and ready.protocol_version == entry.protocol_version == CONTROL_PROTOCOL_VERSION
        and ready.registry_path == entry.registry_path == str(registry.path)
        and entry.state_database == str(database)
    ):
        raise ShellConnectionError(
            "Daemon handshake does not match the requested identity."
        )
    check_owner(entry, process)
    return entry, Transport(ready.host, ready.port, ready.bearer_token)


def launch(
    config: AgentBusConfig,
    registry_path: str | Path | None,
    timeout: float,
) -> tuple[DaemonRegistryEntry, Transport, subprocess.Popen[bytes]]:
    registry = DaemonRegistry(registry_path)
    database = config.state_database_path
    for entry in registry.list():
        if Path(entry.state_database).resolve() == database and process_matches(entry):
            raise ShellConnectionError(
                "This state already has an active daemon. Use attach, return to its original session "
                "or stop it explicitly after checking for active work."
            )
    daemon_id = uuid.uuid4().hex
    payload = _CONFIG.dump_json(config) + b"\n"
    if len(payload) > _MAX_CONFIGURATION:
        raise ShellConnectionError("Resolved configuration is too large.")
    # Import the exact installed package (or this checkout), never modules
    # supplied by the chosen workspace. Do not serialize secrets in argv.
    flags = 0
    if sys.platform == "win32":
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    process = subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-c",
            (
                "import sys; sys.path.insert(0,sys.argv.pop(1)); "
                "from agentbus.shell.handshake import _child; raise SystemExit(_child())"
            ),
            str(Path(__file__).resolve().parents[2]),
            str(registry.path),
            daemon_id,
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=safe_child_environment(),
        shell=False,
        close_fds=True,
        start_new_session=os.name != "nt",
        creationflags=flags,
    )
    sender, receiver = process.stdin, process.stdout
    assert sender is not None and receiver is not None
    result: queue.Queue[bytes] = queue.Queue(maxsize=1)

    def exchange() -> None:
        try:
            sender.write(payload)
            sender.flush()
            line = receiver.readline(_MAX_READY + 1)
        except (ValueError, OSError):
            line = b""
        finally:
            receiver.close()
        result.put(line)

    threading.Thread(target=exchange, daemon=True).start()
    try:
        line = result.get(timeout=timeout)
        if not line.endswith(b"\n") or len(line) > _MAX_READY:
            raise ValueError
        ready = ReadyHandshake.model_validate_json(line)
        entry, transport = _bind(ready, registry, daemon_id, database, process)
        return entry, transport, process
    except (ValueError, OSError, RuntimeError, queue.Empty):
        # No requests have been accepted by this client. Signal EOF, then
        # terminate only the exact Popen handle if startup itself hung.
        if process.poll() is None:
            process.terminate()
        sender.close()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
        raise ShellConnectionError(
            "Daemon startup failed. Check the shell dependencies, configuration and registry."
        ) from None
