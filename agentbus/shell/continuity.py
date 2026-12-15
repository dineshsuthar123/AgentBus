"""Per-user shell handoff, separate from public discovery and workspace state."""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import stat
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

from agentbus.control.models import DaemonRegistryEntry, RunCreateRequest
from agentbus.control.version import CONTROL_PROTOCOL_VERSION

from .transport import ShellConnectionError

_LIMIT = 4 * 1024 * 1024
_ERROR = "Private handoff unavailable. Inspect permissions and reconcile runs before retrying."


def _dpapi(raw: bytes, protect: bool) -> bytes:
    """Current user's DPAPI key. No UI and no machine-scope fallback."""
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("length", wintypes.DWORD), ("data", ctypes.c_void_p)]

    buffer = ctypes.create_string_buffer(raw)
    source = Blob(len(raw), ctypes.cast(buffer, ctypes.c_void_p))
    destination = Blob()
    api = ctypes.windll.crypt32
    call = api.CryptProtectData if protect else api.CryptUnprotectData
    if not call(
        ctypes.byref(source), None, None, None, None, 1, ctypes.byref(destination)
    ):
        raise ShellConnectionError(_ERROR)
    try:
        return ctypes.string_at(destination.data, destination.length)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(destination.data))


def _private(path: Path, *, directory: bool = False) -> None:
    st = path.lstat()
    if (
        not (stat.S_ISDIR if directory else stat.S_ISREG)(st.st_mode)
        or getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or (not directory and st.st_nlink != 1)
        or (sys.platform != "win32" and (st.st_uid != os.geteuid() or st.st_mode & 0o077))
    ):
        raise ShellConnectionError(_ERROR)


def identity(entry: DaemonRegistryEntry) -> dict:
    return entry.model_dump(mode="json", exclude={"heartbeat_at", "log_path"})


class Handoff:
    def __init__(self, workspace: Path, database: Path):
        self.scope = {
            "schema": 1,
            "protocol": CONTROL_PROTOCOL_VERSION,
            "workspace": str(workspace.resolve()),
            "database": str(database.resolve()),
        }
        # One durable outstanding intent per workspace/database, including after restart.
        key = hashlib.sha256(
            json.dumps([self.scope["workspace"], self.scope["database"]]).encode()
        ).hexdigest()
        self.directory = Path.home() / ".syndra-handoff" / key

    def _prepare(self):
        for folder in (self.directory.parent, self.directory):
            folder.mkdir(mode=0o700, exist_ok=True)
            _private(folder, directory=True)

    @contextmanager
    def _locked(self):
        self._prepare()
        with (self.directory / "lock").open("a+b") as file:
            if os.name == "nt":
                import msvcrt

                file.seek(0)
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield

    def _put(self, name, value):
        self._prepare()
        raw = json.dumps(
            {"scope": self.scope, "kind": name, "value": value}, allow_nan=False
        ).encode()
        if os.name == "nt":
            raw = _dpapi(raw, True)
        if len(raw) > _LIMIT:
            raise ShellConnectionError(_ERROR)
        with tempfile.NamedTemporaryFile(dir=self.directory, delete=False) as file:
            path = Path(file.name)
            file.write(raw)
            file.flush()
            os.fsync(file.fileno())
        try:
            os.replace(path, self.directory / name)
            self._sync()
        finally:
            path.unlink(missing_ok=True)

    def _sync(self):
        if os.name != "nt":
            fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    def _get(self, name):
        self._prepare()
        path = self.directory / name
        _private(path)
        with path.open("rb") as file:
            raw = file.read(_LIMIT + 1)
        if len(raw) > _LIMIT:
            raise ShellConnectionError(_ERROR)
        try:
            data = json.loads(_dpapi(raw, False) if os.name == "nt" else raw)
            if data["scope"] == self.scope and data["kind"] == name:
                return data["value"]
        except (ValueError, KeyError, TypeError):
            pass
        raise ShellConnectionError(_ERROR)

    def grant(self, entry, token):
        self._put(self._name(entry), {"identity": identity(entry), "token": token})

    @staticmethod
    def _name(entry):
        return hashlib.sha256(entry.daemon_id.encode()).hexdigest() + ".lease"

    def credential(self, entry):
        try:
            value = self._get(self._name(entry))
            if (
                value["identity"] == identity(entry)
                and isinstance(value["token"], str)
                and value["token"]
            ):
                return value["token"]
        except (OSError, KeyError, TypeError):
            pass
        raise ShellConnectionError(
            "No matching private credential. Return to the owner or wait for daemon shutdown."
        )

    def revoke(self, entry):
        self.retire(entry.daemon_id)

    def retire(self, daemon_id):
        if not self.directory.exists():
            return
        self._prepare()
        (
            self.directory / (hashlib.sha256(daemon_id.encode()).hexdigest() + ".lease")
        ).unlink(missing_ok=True)
        self._sync()

    def pending(self):
        try:
            request = RunCreateRequest.model_validate(self._get("pending"))
        except FileNotFoundError:
            return None
        except ValueError:
            raise ShellConnectionError(_ERROR) from None
        if not request.submission_key or request.workspace != self.scope["workspace"]:
            raise ShellConnectionError(_ERROR)
        return request

    def reserve(self, request):
        with self._locked():
            if self.pending() is not None:
                raise ShellConnectionError(
                    "Outstanding request. Reconnect and use resolve first."
                )
            self._put("pending", request.model_dump(mode="json"))

    def finish(self, request):
        with self._locked():
            if self.pending() == request:
                (self.directory / "pending").unlink()
                self._sync()
