"""Bounded SSE replay. Persist only a verified event anchor, never its payload."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from agentbus.control.models import ApprovalSummary, EventEnvelope, RunSummary

from .transport import ShellConnectionError, Transport

_MAX_LINE = 128 * 1024
_PAGE_SIZE = 100


@dataclass(frozen=True)
class RunSnapshot:
    run: RunSummary
    events: tuple[EventEnvelope, ...]
    cursor: int
    gap: bool
    approvals: tuple[ApprovalSummary, ...]


def _digest(event: EventEnvelope) -> str:
    raw = json.dumps(event.model_dump(mode="json"), sort_keys=True).encode()
    return hashlib.sha256(raw).hexdigest()


def _read(
    transport: Transport,
    path: str,
    run_id: str,
    after: int,
) -> list[EventEnvelope]:
    batch: dict[int, EventEnvelope] = {}
    with transport.response(
        "GET", path, query={"after": after, "page": 1}, stream=True
    ) as stream:
        finite = getattr(stream, "headers", {}).get("X-Syndra-Page") == "1"
        complete = False
        deadline = time.monotonic() + 0.6
        fields: dict[str, bytes] = {}
        while len(batch) < _PAGE_SIZE + 1 and time.monotonic() < deadline:
            try:
                line = stream.readline(_MAX_LINE + 1)
            except TimeoutError:
                break  # An open SSE stream need not emit an event within a refresh.
            if not line or len(line) > _MAX_LINE:
                raise ShellConnectionError(
                    "Event stream interrupted. Reconnect to replay."
                )
            line = line.rstrip(b"\r\n")
            if line == b": page-end" and not fields:
                complete = True
                break
            if line.startswith(b":"):
                continue
            if line:
                key, _, value = line.partition(b": ")
                if key not in (b"id", b"data", b"event") or key.decode() in fields:
                    raise ShellConnectionError(
                        "Unexpected event fields. Reconnect to replay."
                    )
                fields[key.decode()] = value
                continue
            event = EventEnvelope.model_validate_json(fields.get("data", b""))
            if (
                fields.get("id") != str(event.sequence).encode()
                or fields.get("event") != event.event_type.encode()
                or event.run_id != run_id
                or event.sequence <= after
            ):
                raise ShellConnectionError(
                    "Unexpected event identity. Reconnect to replay."
                )
            previous = batch.get(event.sequence)
            if previous is not None and previous != event:
                raise ShellConnectionError(
                    "Conflicting event identity. Reconcile this run."
                )
            if previous is None and batch and event.sequence < next(reversed(batch)):
                raise ShellConnectionError("Out-of-order event. Reconnect to replay.")
            batch[event.sequence] = event
            fields.clear()
        if finite and not complete and len(batch) < _PAGE_SIZE + 1:
            raise ShellConnectionError(
                "Incomplete page. Reconnect to replay from the previous cursor."
            )
    return list(batch.values())


class Cursor:
    def __init__(self, directory: Path, database: str, run_id: str):
        key = hashlib.sha256(f"{database}\0{run_id}".encode()).hexdigest()
        self.path = directory / (key + ".json")

    def _load(self) -> tuple[int, str, bool]:
        try:
            with self.path.open("rb") as file:
                data = json.loads(file.read(256))
            anchor, digest = data["sequence"], data["digest"]
            if type(anchor) is int and 0 < anchor < 2**63 and isinstance(digest, str):
                return anchor, digest, False
        except FileNotFoundError:
            return 0, "", False
        except (ValueError, TypeError, KeyError, OSError):
            pass
        return 0, "", True

    def page(
        self,
        transport: Transport,
        path: str,
        run_id: str,
    ) -> tuple[tuple[EventEnvelope, ...], int, bool]:
        anchor, digest, gap = self._load()
        # Replay the anchor inclusively. Other runs consume sequence IDs.
        # Only a missing or changed anchor invalidates the saved position.
        batch = _read(transport, path, run_id, max(0, anchor - 1))
        if anchor:
            if batch and batch[0].sequence == anchor and _digest(batch[0]) == digest:
                batch.pop(0)
            else:
                gap = True
                anchor = 0
                batch = _read(transport, path, run_id, 0)
        events = tuple(batch[:_PAGE_SIZE])
        return events, events[-1].sequence if events else anchor, gap

    def save(self, event: EventEnvelope) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as file:
            temporary = Path(file.name)
            file.write(
                json.dumps(
                    {"sequence": event.sequence, "digest": _digest(event)}
                ).encode()
            )
        try:
            os.replace(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)
