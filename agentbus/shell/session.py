"""Serialized presentation state. Only the daemon owns executions and approvals."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import platform
import secrets
import subprocess
import sys
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from importlib import metadata
from itertools import groupby
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from agentbus.control.models import RunCreateRequest
from uuid import uuid4

from agentbus import __version__
from agentbus.configuration import resolve_configuration

from .catalogue import COMMANDS, INDEX, RUN_READS, parse
from .display import render, visible
from .errors import ShellConnectionError

PAGE_SIZE = 6000


@dataclass
class Review:
    details: str
    apply: Callable = field(repr=False)
    code: str = field(default_factory=lambda: secrets.token_hex(3))


def installation() -> dict:
    try:
        dist = metadata.distribution("syndra")
        origin = json.loads(dist.read_text("direct_url.json") or "{}")
    except (metadata.PackageNotFoundError, ValueError):
        origin = {}
    return {
        "version": __version__,
        "python": platform.python_version(),
        "os": platform.system(),
        "interpreter": sys.executable,
        "module": __file__,
        "revision": origin.get("vcs_info", {}).get("commit_id", "not recorded"),
        "archive": origin.get("archive_info", {}).get("hashes", {}),
        "editable": origin.get("dir_info", {}).get("editable", False),
        "terminal": os.getenv("TERM", "native"),
        "unsupported": ["MCP Tasks", "hosted hostile-code execution"],
    }


class Session:
    def __init__(self, root: Path, enterprise=None):
        self.root = root.resolve(strict=True)
        if not self.root.is_dir():
            raise ValueError("Select a workspace directory.")
        self.remote = enterprise is not None
        self.client = enterprise
        self.branch = "untrusted"
        self.server = "local"
        self.actor = "local operator"
        self.run_id = ""
        self.index_id = ""
        self.cursor = None
        self.search = ""
        self.events: deque[Any] = deque(maxlen=80)
        self.history: deque[str] = deque(maxlen=80)
        self.review: Review | None = None
        self.handoff = None
        self.uncertain: RunCreateRequest | None = None
        self.options: dict[str, Any] = {"provider": "deterministic", "durable": True}
        self.deployments: dict[str, str] = {}
        self.facts = "No run selected"
        self.pages = ""
        self.stop = threading.Event()
        self.gap = False
        self.follow = False
        self.accepted_submission = False
        self.attached = False

    @property
    def scope(self):
        return "enterprise" if self.remote else "local"

    @property
    def context(self) -> str:
        state = (
            "offline"
            if not self.attached
            else "stale"
            if self.client.stale
            else "connected"
        )
        if self.remote:
            p = self.client.profile
            info = f"{p.server}  /  {p.tenant}  /  {p.project}  /  {p.environment}  ·  {self.actor}"
        else:
            route = self.options.get("provider", "ollama")
            model = (self.options.get("role_models") or {}).get(
                "coder"
            ) or self.deployments.get(str(route), "")
            info = f"{self.root}  /  {self.branch}  ·  {self.server}  ·  {route} {model}  ·  {self.run_id or 'no run'}"
        return visible(f"{state.upper()}  ·  {info}", multiline=False)

    def available(self):
        return [
            item
            for item in COMMANDS
            if item.scope in {"session", self.scope}
            and not (item.name == "os" and self.remote)
        ]

    def close(self):
        self.stop.set()
        self.review = None
        if self.client:
            self.client.close()

    def connect(self, *, attach=False):
        self.attached = False
        if self.client is None:
            from .clients import LocalClient

            cfg = resolve_configuration(
                workspace=self.root, cli_overrides={"workspace_dir": str(self.root)}
            ).config
            if cfg.workspace_path != self.root:
                raise ValueError("Resolved workspace differs. Check configuration.")
            try:
                result = subprocess.run(
                    ["git", "-C", str(self.root), "symbolic-ref", "--short", "HEAD"],
                    capture_output=True,
                    check=False,
                    timeout=3,
                    stdin=subprocess.DEVNULL,
                )
                self.branch = (
                    result.stdout.decode("utf-8").strip()
                    if not result.returncode
                    else "detached / no branch"
                )
            except (OSError, UnicodeError, subprocess.TimeoutExpired):
                self.branch = "branch unavailable"
            self.deployments = {
                "ollama": cfg.coder_model or cfg.model_name,
                "azure": cfg.azure_openai_coder_deployment
                or cfg.azure_openai_default_deployment
                or "unconfigured",
            }
            self.client = (
                LocalClient.attach(cfg)
                if attach
                else LocalClient.start(cfg, share=True)
            )
            self.handoff = self.client.handoff
        identity = self.client.reconnect()
        if self.handoff:
            self.uncertain = self.handoff.pending()
        self.attached = True
        if self.remote:
            self.actor = f"{identity.id} ({identity.role})"
            return {
                "identity": identity,
                "server capabilities": self.client.capabilities(),
            }
        self.server = f"{identity.host}:{identity.port}"
        if self.uncertain:
            return "Authenticated. Uncertain prior request. Use resolve to look up its original identity. Do not resubmit."
        if self.run_id:
            return self.timeline()
        return f"Authenticated · {self.server}\n\nUse doctor, providers or runs. Try cli quickstart for a disposable offline task.\nChoose options before submitting. Deterministic profiles run fixed fixtures only."

    def execute(self, line: str, *, confirmation: str | None = None, poll=False) -> str:
        from pydantic import ValidationError

        self.accepted_submission = False
        try:
            if confirmation is not None:
                pending, self.review = self.review, None
                if pending is None or pending.code != confirmation:
                    return "Dismissed · no action taken."
                result = pending.apply()
            else:
                self.review = None
                item, arg = parse(line)
                if item not in self.available():
                    raise ValueError("Unavailable in this connection profile.")
                if not item.arguments and arg:
                    raise ValueError(f"Usage: {item.usage}")
                if item.arguments and not item.arguments.startswith("[") and not arg:
                    raise ValueError(f"Usage: {item.usage}")
                if not poll:
                    self.follow = False
                    if item.name != "history":
                        self.history.append(item.name)
                if item.name == "page":
                    return self.page(int(arg))
                result = self.dispatch(item, arg)
            if isinstance(result, Review):
                self.review = result
                return result.details
            self.pages = render(result)
            return self.page(1)
        except ShellConnectionError as exc:
            self.follow = False
            note = (
                " Reconnect and use resolve; do not resubmit." if self.uncertain else ""
            )
            return f"Unavailable · {visible(str(exc))}{note}"
        except (ValidationError, json.JSONDecodeError):
            return "Invalid fields · check the command contract and options JSON."
        except ValueError as exc:
            return "Check input · " + visible(str(exc))[:500]
        except Exception:  # noqa: BLE001 - hide unexpected backend diagnostics at the UI boundary
            self.follow = False
            return "Operation incomplete · check connection, installed extras and doctor. Reconcile any effects before retrying."

    def page(self, number):
        count = max(1, (len(self.pages) + PAGE_SIZE - 1) // PAGE_SIZE)
        if not 1 <= number <= count:
            raise ValueError(f"Choose page 1 to {count}.")
        text = self.pages[(number - 1) * PAGE_SIZE : number * PAGE_SIZE]
        return (f"Page {number}/{count} · page NUMBER\n" if count > 1 else "") + (
            text or "Empty result · use help."
        )

    def confirm(self, item, details, action):
        message = f"REVIEW  /  {item.name}  ·  {item.risk}\n{self.context}\n\n{render(details)}"
        if len(message) > 32000:
            raise ValueError(
                "Review exceeds display limit. Reduce the request or use the native client."
            )
        return Review(message, action)

    def dispatch(self, item, arg):
        name = item.name
        c = self.client
        if name == "help":
            return "\n".join(
                f"{it.usage:<27} {it.description}  [{it.risk}]"
                for it in self.available()
                if arg.lower() in (it.name + " " + it.description).lower()
            )
        if name == "history":
            return "\n".join(n for n in self.history if arg.lower() in n)
        if name == "about":
            return installation()
        if name == "quit":
            self.stop.set()
            return "Detached. Filesystem effects remain."
        if name in {"trust", "attach"}:
            if c is not None:
                raise ValueError("Already trusted. Use reconnect.")
            return self.confirm(
                item,
                "Load trusted configuration and authenticate to the existing private daemon."
                if name == "attach"
                else "Load repository configuration and start a private daemon for this trusted directory.",
                lambda: self.connect(attach=name == "attach"),
            )
        if name == "reconnect" and c:
            return self.connect()
        if name == "detach" and c:
            self.attached = False
            if not self.remote:
                c.detach()
            return "Detached · no cancellation requested. Use reconnect."
        if not self.attached or not c:
            raise ValueError("Offline. Use reconnect or trust a local workspace first.")
        if c.stale:
            raise ValueError("Stale connection. Use reconnect before continuing.")
        if name == "revoke-attach":

            def revoke():
                c.revoke_handoff()
                return "Retired terminal access. In-flight effects may finish. Shutdown rotates the daemon credential."

            return self.confirm(item, self.server, revoke)
        if name == "os":
            from . import handoff

            return self.confirm(
                item,
                "Unrestricted human shell. No policy, verification or capture.",
                lambda: handoff.human(self.root),
            )
        if self.remote:
            if name == "org-evidence":
                return self.confirm(
                    item,
                    "Generate an organization evidence export",
                    lambda: c.read("evidence"),
                )
            if item.risk == "read":
                if item.arguments == "[OFFSET]":
                    return c.read(item.operation, offset=int(arg or 0))
                return c.read(item.operation, arg or None)
            if name in {"org-approve", "org-reject"}:
                key, reason = _reason(arg)
                action = c.read("action", key)
                return self.confirm(
                    item,
                    {"exact action": action, "reason": reason},
                    lambda: c.decide(
                        action, approve=name == "org-approve", reason=reason
                    ),
                )
            current = c.read("lockdown")
            return self.confirm(
                item,
                {"organization-wide lockdown": current, "reason": arg},
                lambda: c.lockdown(current, enabled=name == "org-freeze", reason=arg),
            )
        if item.risk == "handoff":
            from . import handoff

            argv = handoff.arguments(item, arg)
            return self.confirm(
                item,
                {
                    "operator CLI": argv,
                    "authority": "independent local process environment",
                },
                lambda: handoff.execute(argv, self.root, self.stop),
            )
        if name == "options":
            if arg:
                data = json.loads(arg)
                if not isinstance(data, dict) or set(data) - {
                    "provider",
                    "workflow",
                    "parallel",
                    "durable",
                    "max_workers",
                    "role_models",
                    "tool_budget",
                    "retry_limit",
                    "live_provider_consent",
                    "commit_changes",
                    "create_pr",
                    "deterministic",
                }:
                    raise ValueError(
                        "Expected a task options object. See help options."
                    )
                valid = self.request("Validate options", data)
                self.options = valid.model_dump(
                    mode="json", include=set(data) | {"provider", "durable"}
                )
            return self.request("Preview only").model_dump(
                mode="json", exclude={"task", "submission_key"}
            )
        if name == "send":
            if self.uncertain:
                raise ValueError("Resolve the previous submission first.")
            req = self.request(arg)
            return self.confirm(item, req, lambda: self.submit(req))
        if name == "resolve":
            if not self.uncertain:
                raise ValueError("No uncertain submission in this session.")
            return self.select(c.resolve(self.uncertain))
        if name in {"runs", "more"}:
            if name == "more" and not self.cursor:
                raise ValueError("No further runs. Use runs to refresh.")
            if name == "runs":
                self.search, self.cursor = arg, None
            records = c.runs(str(self.root), cursor=self.cursor, search=self.search)
            self.cursor = records.next_cursor
            return (
                "\n".join(
                    f"{r.status:16} {r.run_id}  {visible(r.original_task, multiline=False)[:100]}"
                    for r in records.runs
                )
                + ("\nmore · next page" if self.cursor else "")
                or "No runs here. Use the composer or cli quickstart."
            )
        if name == "open":
            selected = c.run(arg)
            self.gap = False
            self.run_id = selected.run_id
            self.events.clear()
            return self.timeline()
        if name == "studio":
            return self.confirm(
                item,
                "Request a 30-second local browser exchange",
                lambda: (
                    "Open in a browser within 30 seconds: "
                    + c.studio(self.run_id or None)
                ),
            )
        if name == "doctor":
            return c.doctor(str(self.root))
        if name in {"providers", "tools", "policy", "mcp-servers"}:
            return getattr(c, item.operation)()
        if name == "check":
            from agentbus.control.models import ProviderCheckRequest

            request = ProviderCheckRequest(provider=arg, live_consent=True)
            return self.confirm(item, request, lambda: c.check_provider(request))
        if name == "shutdown":

            def shutdown():
                c.shutdown()
                self.attached = False
                self.stop.set()
                return "Shutdown requested. Active work must finish."

            return self.confirm(item, self.server, shutdown)
        if item.operation in INDEX:
            method = getattr(c, item.operation)
            if item.operation == "index_attach":
                res = method(str(self.root))
                self.index_id = res.workspace_id
                return res
            if item.operation == "index_build":

                def build():
                    res = method(str(self.root), trusted=True)
                    self.index_id = res.workspace_id
                    return res

                return self.confirm(item, str(self.root), build)
            if not self.index_id:
                raise ValueError(
                    "First use index-attach for an existing index or index-build."
                )
            if item.risk == "write":
                return self.confirm(
                    item,
                    self.index_id,
                    lambda: method(
                        self.index_id,
                        **({} if name == "index-cancel" else {"trusted": True}),
                    ),
                )
            return method(self.index_id, arg) if arg else method(self.index_id)
        if name == "import-trace":
            from agentbus.control.models import TraceArchiveImportRequest

            path = _archive_path(self.root, arg)
            if not path.is_file() or path.stat().st_size > 675000:
                raise ValueError("Select a regular trace archive up to 675000 bytes.")
            with path.open("rb") as source:
                data = source.read(675001)
            import_request = TraceArchiveImportRequest(
                archive_base64=base64.b64encode(data).decode("ascii")
            )
            return self.confirm(
                item,
                {
                    "file": str(path),
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "allow_source_content": False,
                },
                lambda: c.import_trace(import_request),
            )
        rid = self.run_id
        if not rid:
            raise ValueError("Select a run with runs then open RUN.")
        if name == "verification":
            return (
                c.report(rid).report.get("final_verification")
                or "No persisted final verification facts. Inspect report and invocations."
            )
        if name == "invocation":
            return c.invocation(rid, arg)
        if name == "timeline":
            return self.timeline()
        if name in {"approve", "reject"}:
            key, reason = _reason(arg)
            a = next(
                (a for a in c.approvals(rid).approvals if a.approval_id == key), None
            )
            if not a:
                raise ValueError("No matching approval. Refresh approvals.")
            return self.confirm(
                item,
                {"request": a, "reason": reason, "reviewer": self.actor},
                lambda: c.decide(a, approve=name == "approve", reason=reason),
            )
        if name == "export-trace":
            destination = _archive_path(self.root, arg)

            def export():
                archive = c.export_trace(rid)
                raw = base64.b64decode(archive.archive_base64, validate=True)
                if (
                    archive.run_id != rid
                    or archive.source_content_included
                    or hashlib.sha256(raw).hexdigest() != archive.archive_sha256
                ):
                    raise ValueError("Unexpected archive contents or digest.")
                if destination != _archive_path(self.root, arg):
                    raise ValueError("Destination changed.")
                with destination.open("xb") as out:
                    out.write(raw)
                return {"file": str(destination), "sha256": archive.archive_sha256}

            return self.confirm(
                item, {"new file": str(destination), "include source": False}, export
            )
        if name in {"cancel", "resume", "replay"}:
            run = c.run(rid)

            def apply():
                if c.run(rid).version != run.version:
                    raise ValueError("Run changed. Review the current state again.")
                if name == "cancel":
                    return c.cancel(rid, arg)
                if name == "replay":
                    from agentbus.control.models import ReplayCreateRequest

                    return c.replay(rid, ReplayCreateRequest(mode="offline"))
                return getattr(c, item.operation)(rid)

            return self.confirm(item, {"run": run, "reason": arg}, apply)
        if name == "compare":
            from agentbus.control.models import ComparisonCreateRequest

            return c.comparison(ComparisonCreateRequest(left=rid, right=arg))
        if name in {"changes", "generated"}:
            result = c.changes(rid)
            generated = [f for f in result.changes if f.generated]
            return {
                "truncated": result.truncated,
                "generated count": len(generated),
                "tracked generated require review": [
                    f.path for f in generated if f.tracked
                ],
                "files": generated
                if name == "generated"
                else [f for f in result.changes if f.tracked or not f.generated],
            }
        if item.operation in RUN_READS:
            method = getattr(c, item.operation)
            if name == "diff":
                result = method(rid, arg or None)
            elif arg:
                result = method(rid, after=int(arg))
            else:
                result = method(rid)
            if name == "diff":
                return (
                    "Partial diff · consult source\n" if result.truncated else ""
                ) + result.diff
            if name in {"usage", "tasks", "approvals", "report", "invocations"}:
                self.facts = render(result)[:2500]
            return result
        raise ValueError("Unsupported command.")

    def request(self, task, data=None):
        from agentbus.control.models import RunCreateRequest

        values = {
            "provider": "deterministic",
            "durable": True,
            **(self.options if data is None else data),
        }
        return RunCreateRequest(
            task=task, workspace=str(self.root), submission_key=uuid4().hex, **values
        )

    def submit(self, request):
        if self.handoff:
            self.handoff.reserve(request)
        self.uncertain = request
        try:
            return self.select(self.client.submit(request))
        except ShellConnectionError as exc:
            if exc.status in {400, 401, 403, 422}:
                if self.handoff:
                    self.handoff.finish(request)
                self.uncertain = None
            raise

    def select(self, accepted):
        if self.handoff and self.uncertain:
            self.handoff.finish(self.uncertain)
        self.uncertain = None
        self.accepted_submission = True
        self.gap = False
        self.run_id = accepted.run_id
        self.events.clear()
        self.follow = True
        self.facts = render(accepted)
        return f"Accepted · {self.run_id}\nUse timeline for progress. Detach leaves work running."

    def timeline(self):
        snapshot = self.client.snapshot(self.run_id)
        run = snapshot.run
        self.gap = snapshot.gap or self.gap
        if snapshot.gap:
            self.events.clear()
        for event in snapshot.events:
            if not self.events or self.events[-1].sequence < event.sequence:
                self.events.append(event)
        self.follow = len(snapshot.events) >= 100 or run.status.lower() in {
            "running",
            "pending",
            "queued",
            "cancelling",
            "created",
            "in_progress",
            "waiting_for_review",
            "waiting_for_approval",
        }
        pending = [a for a in snapshot.approvals if a.state == "pending"]
        self.facts = visible(
            f"Run        {run.status}\n"
            f"Verifier   {run.verifier_status or 'unreported'}\n"
            f"Reviewer   {run.reviewer_status or 'unreported'}\n"
            f"Revision   {run.version}\n"
            f"Pending    {len(pending)}\n"
            f"Cursor     {snapshot.cursor}\n"
            + (f"\n{run.failure_reason}" if run.failure_reason else "")
            + ("\nUse approvals for exact requests." if pending else "")
        )[:2500]
        header = f"{run.status.upper()}   /   {run.run_id}\n{run.original_task}\n"
        if self.gap:
            header += (
                "\nHistory gap · snapshot refreshed; inspect audit before deciding."
            )
        rows = []
        for (event_type, task), group in groupby(
            reversed(self.events), key=lambda e: (e.event_type, e.task_id)
        ):
            repeated = list(group)
            newest, count = repeated[0], len(repeated)
            repeats = f"  x{count}" if count > 1 else ""
            rows.append(
                f"{newest.timestamp:%H:%M:%S}   {event_type.replace('_', ' ')}{repeats}   {task or ''}"
            )
        if snapshot.events:
            from datetime import UTC, datetime

            newest_time = snapshot.events[-1].timestamp
            if newest_time.tzinfo:
                age = max(0, (datetime.now(UTC) - newest_time).total_seconds())
                self.facts += f"\nNewest event age {age:.2f}s"
        if len(snapshot.events) >= 100:
            header += "\nMore events available. Catching up on timeline. Audit remains available."
        return (
            header
            + "\n\n"
            + ("\n".join(rows) or f"No new events after cursor {snapshot.cursor}.")
            + "\n\nInspect tasks, approvals, changes, report or replayability. Edits remain after cancellation or failure."
        )


def _reason(text):
    key, _, reason = text.partition(" ")
    if not reason.strip():
        raise ValueError("Supply an exact ID and a reason.")
    return key, reason.strip()


def _archive_path(root: Path, arg: str) -> Path:
    path = root / arg
    if (
        path.is_symlink()
        or path.resolve() != path.absolute()
        or not path.is_relative_to(root)
        or any(
            part.lower() in {".git", ".syndra", ".agentbus", ".."}
            for part in path.relative_to(root).parts
        )
    ):
        raise ValueError(
            "Choose a direct workspace path outside Git and runtime state."
        )
    return path
