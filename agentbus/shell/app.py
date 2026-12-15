"""Textual presentation for the same serialized client as --plain."""

from __future__ import annotations

import asyncio
from copy import copy
from typing import ClassVar

from textual import events
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.theme import Theme
from textual.widgets import Button, Input, Static, TextArea

from .catalogue import BY_NAME
from .display import visible
from .session import Session

LOCAL = (
    ("Compose", "compose"),
    ("Runs", "runs"),
    ("Plan", "tasks"),
    ("Timeline", "timeline"),
    ("Approvals", "approvals"),
    ("Changes", "changes"),
    ("Repository", "help index"),
    ("Providers", "providers"),
    ("Tools", "tools"),
    ("Evidence", "report"),
    ("Enterprise", "about"),
    ("Diagnostics", "doctor"),
)
REMOTE = (
    ("Agents", "org-agents"),
    ("Policies", "org-policies"),
    ("Actions", "org-actions"),
    ("Workflows", "org-workflows"),
    ("Connectors", "org-connectors"),
    ("Budgets", "org-budgets"),
    ("Audit", "org-audit"),
    ("Incidents", "org-incidents"),
    ("Billing", "org-billing"),
    ("Lockdown", "org-lockdown"),
    ("Diagnostics", "about"),
)


class SafeInput(Input):
    def _on_paste(self, event: events.Paste) -> None:
        event.prevent_default()
        event.stop()
        if self.id != "confirm":
            self.insert_text_at_cursor(visible(event.text, multiline=False))


class Composer(TextArea):
    async def _on_paste(self, event: events.Paste) -> None:
        event.prevent_default()
        event.stop()
        self.insert(visible(event.text))


class Workspace(App):
    TITLE = "Syndra"
    ENABLE_COMMAND_PALETTE = False
    BINDINGS: ClassVar = [
        ("ctrl+q", "leave", "Detach"),
        ("f6", "compose_task", "Compose"),
        ("f8", "inspect", "Inspector"),
        ("escape", "dismiss", "Back"),
    ]
    CSS = """
    Screen {background: $background; color: $text;}
    #top {height: 3; background: $surface; padding: 0 1; align-vertical: middle;}
    #brand {width: 15; color: $accent; text-style: bold; content-align: center middle;}
    #context {width: 1fr; height: 3; content-align: left middle;}
    #body {height: 1fr;}
    #rail {width: 19; padding: 1 1; background: $surface;}
    #rail Button {width: 100%; height: 2; min-width: 0; border: none; background: $surface;
       content-align: left middle; padding-left: 1;}
    #rail Button:focus, #rail Button:hover, #rail Button.selected {color: $accent; background: $boost;}
    #center {width: 1fr; padding: 0 2;}
    .label {color: $accent; text-style: bold; height: 2; content-align: left bottom; margin-bottom: 1;}
    #scroll {height: 1fr; scrollbar-size: 1 1;}
    #inspector {width: 31; background: $surface; padding: 0 1; scrollbar-size: 1 1;}
    #task {height: 5; border: round $primary; margin-top: 1;}
    #task:focus {border: round $accent;}
    #review {height: 3; width: 100%; border: none; background: $primary; color: $text;}
    #review:focus {text-style: bold reverse;}
    #suggest {height: auto; max-height: 5; color: $accent; padding: 0 2;}
    Input {border: tall $surface; background: $surface;}
    Input:focus {border: tall $accent;}
    #footer {height: 1; background: $surface; color: $accent; padding: 0 1;}
    Screen.compact #rail, Screen.compact #inspector {display: none;}
    Screen.compact #center {padding: 0 1;}
    Screen.short #task {height: 3; margin: 0;}
    Screen.short .label {height: 1; margin: 0;}
    Screen.short #review {height: 1;}
    Screen.mono * {color: $text; background: $background;}
    """

    def __init__(
        self,
        session: Session,
        *,
        connect=False,
        theme="dark",
        palette_key="f2",
        reduced_motion=False,
        density="auto",
    ):
        super().__init__()
        self.session = session
        self.start_connected = connect
        self.register_theme(
            Theme(
                name="syndra",
                primary="#116976",
                secondary="#488DA5",
                accent="#56E0D1",
                background="#09111B",
                surface="#102132",
                panel="#162E42",
                foreground="#E5F0F7",
                boost="#204054",
            )
        )
        self.theme = "textual-light" if theme == "light" else "syndra"
        self.mono = theme == "mono"
        self.palette_key = palette_key
        self.bind(palette_key, "palette", description="Commands")
        if reduced_motion or self.mono:
            self.animation_level = "none"
        self.rail = REMOTE if session.remote else LOCAL
        self.density = density
        self.busy = False
        self.reading = False
        self.generation = 0
        self.previous = None
        self.operation = ""
        self.pending_line = None

    def _handle_exception(self, error):
        # Textual's default traceback includes locals. Never print application state.
        self._return_code = 1
        self._exception = error
        self._exception_event.set()
        self.panic("Terminal error. Reconnect and inspect the run before retrying.")

    def compose(self) -> ComposeResult:
        with Horizontal(id="top"):
            yield Static("S Y N D R A", id="brand")
            yield Static(self.session.context, id="context", markup=False)
        with Horizontal(id="body"):
            with VerticalScroll(id="rail"):
                for i, (label, _) in enumerate(self.rail):
                    yield Button(label, id=f"nav{i}")
            with Vertical(id="center"):
                yield Static(
                    "WORKSPACE   /   START", classes="label", id="heading", markup=False
                )
                with VerticalScroll(id="scroll"):
                    yield Static("", id="result", markup=False)
                yield Composer(
                    placeholder="Describe one task. Enter adds a line.", id="task"
                )
                yield Button("Review task   →", id="review")
            with VerticalScroll(id="inspector"):
                yield Static("INSPECTOR", classes="label")
                yield Static("", id="facts", markup=False)
        yield Static("", id="suggest", markup=False)
        yield SafeInput(
            placeholder="Command   /   help to search   /   F5 complete", id="palette"
        )
        yield SafeInput(id="confirm")
        yield Static("", id="footer", markup=False)

    def on_mount(self):
        self.screen.set_class(self.mono, "mono")
        if self.animation_level == "none":
            for field in self.query("Input, TextArea"):
                if isinstance(field, (Input, TextArea)):
                    field.cursor_blink = False
        self.query_one("#confirm").display = False
        self.composer(False)
        self.refresh_context()
        self.show(
            "Start",
            "A private workspace for supervised execution\n\nRun  trust  to start a local daemon or  attach  to recover one.\nCheck  about  to inspect your environment first.\n\nAfter connection use  cli quickstart  for a disposable offline task,\nor  runs  to inspect existing work.\n\nLive provider calls require explicit consent. MCP Tasks and hosted hostile-code execution are disabled.",
        )
        self.query_one("#palette").focus()
        self.set_interval(0.35, self.poll)
        if self.start_connected:
            self.request(
                "reconnect" if self.session.remote else "trust", trusted_start=True
            )

    def on_resize(self, event: events.Resize):
        self.screen.set_class(
            event.size.width < 97 or self.density == "compact", "compact"
        )
        self.screen.set_class(
            event.size.height < 27 or self.density == "compact", "short"
        )

    def refresh_context(self):
        self.query_one("#context", Static).update(self.session.context)
        self.query_one("#facts", Static).update(
            self.session.facts
            + "\n\nACTIONS\nhelp  ·  history\nruns  ·  open ID\nusage  ·  report\n\nDetach keeps work running."
            if not self.session.remote
            else "Enterprise human session\n\nUse help org to see operations. Server authorization applies."
        )
        self.status(
            "Connected"
            if self.session.attached and not self.session.client.stale
            else "Command entry"
        )

    def status(self, text):
        self.query_one("#footer", Static).update(
            f"{text}   {self.palette_key.upper()} Commands   F6 Compose   F8 Details   Esc Back   Ctrl+Q Detach"
        )

    def show(self, title, message):
        self.query_one("#heading", Static).update(
            "WORKSPACE   /   " + visible(title.upper(), multiline=False)
        )
        self.query_one("#result", Static).update(message)
        self.query_one("#scroll", VerticalScroll).scroll_home(animate=False)

    def composer(self, show):
        self.query_one("#task").display = show
        self.query_one("#review").display = show

    def action_compose_task(self):
        if self.busy or self.session.review or self.session.remote:
            return
        self.generation += 1
        self.session.follow = False
        self.show(
            "Compose",
            "Enter adds a line. Tab to Review task. Use options for routing and budget.\nDeterministic mode only runs fixed fixtures.",
        )
        self.composer(True)
        self.query_one("#task").focus()

    def action_palette(self):
        if not self.session.review:
            self.previous = self.focused
            self.query_one("#palette").focus()

    def action_inspect(self):
        panel = self.query_one("#inspector")
        if self.size.width < 97 or self.density == "compact":
            if not self.busy and not self.session.review:
                self.generation += 1
                self.session.follow = False
                self.show("Inspector", self.session.facts)
        else:
            panel.display = not panel.display

    def action_leave(self):
        self.session.stop.set()
        self.exit()

    def action_dismiss(self):
        if self.busy:
            return
        if self.session.review:
            self.session.review = None
            self.show("Dismissed", "No action taken.")
            self.finish_review()
            if self.operation == "send":
                self.action_compose_task()
        else:
            self.query_one("#palette", Input).value = ""
            if self.previous is not None and self.previous.display:
                self.previous.focus()

    def finish_review(self):
        self.query_one("#confirm").display = False
        self.query_one("#palette").display = True
        self.query_one("#palette").focus()
        self.status(
            "Connected"
            if self.session.attached and not self.session.client.stale
            else "Command entry"
        )

    def on_button_pressed(self, event: Button.Pressed):
        if self.busy or self.session.review:
            return
        key = event.button.id or ""
        if key == "review":
            self.request("send " + self.query_one("#task", TextArea).text)
        else:
            for button in self.query("#rail Button"):
                button.set_class(button is event.button, "selected")
            label, command = self.rail[int(key[3:])]
            if label == "Enterprise":
                self.generation += 1
                self.session.follow = False
                self.show(
                    "Enterprise",
                    "Open a separate human session using syndra shell --profile enterprise --server HTTPS_URL --tenant ID --project ID --environment NAME. Credentials are requested privately.",
                )
            elif command == "compose":
                self.action_compose_task()
            else:
                self.request(command)

    def on_input_changed(self, event: Input.Changed):
        if event.input.id == "palette":
            val = event.value.lower()
            hints = [
                it.usage + "   " + it.description
                for it in self.session.available()
                if val and it.name.startswith(val)
            ]
            self.query_one("#suggest", Static).update("\n".join(hints[:4]))

    def on_key(self, event: events.Key):
        if event.key == "f5" and self.focused is self.query_one("#palette"):
            field = self.query_one("#palette", Input)
            matches = [
                it for it in self.session.available() if it.name.startswith(field.value)
            ]
            if matches:
                field.value = matches[0].name + (" " if matches[0].arguments else "")
                field.cursor_position = len(field.value)

    def on_input_submitted(self, event: Input.Submitted):
        if self.busy:
            return
        if (
            self.reading
            and event.input.id == "palette"
            and self._background(event.value)
        ):
            self.status("Read in progress. Cancel remains available")
            return
        event.input.value = ""
        if event.input.id == "confirm":
            if self.session.review:
                self.request("", confirmation=event.value)
        elif event.value.strip() and not self.session.review:
            self.request(event.value)

    def poll(self):
        if (
            self.session.follow
            and not self.busy
            and not self.reading
            and not self.session.review
        ):
            self.request("timeline", poll=True)

    def _background(self, line):
        # Only pure dashboard queries. Resolution, connection changes, history
        # paging and preparation of consequential actions stay serialized.
        name = line.strip().partition(" ")[0]
        item = BY_NAME.get(name)
        return bool(
            item
            and item.risk == "read"
            and (
                item.capability in {"run", "index"}
                or name
                in {
                    "timeline",
                    "runs",
                    "more",
                    "verification",
                    "invocation",
                    "generated",
                    "doctor",
                    "tools",
                    "policy",
                    "providers",
                    "mcp-servers",
                    "open",
                }
                or name.startswith("org-")
            )
        )

    async def read_view(self, line, poll, generation):
        s = self.session
        view = copy(s)
        view.history = s.history.copy()
        view.events = s.events.copy()
        try:
            message = await asyncio.to_thread(view.execute, line, poll=poll)
            if s.stop.is_set():
                return
            # A control request invalidates this display, never its audit trail.
            if generation != self.generation:
                if s.run_id == view.run_id and line.strip() == "timeline":
                    s.events = view.events
                    if view.gap:
                        s.gap = True
                return
            s.pages, s.facts, s.follow = view.pages, view.facts, view.follow
            s.run_id, s.events, s.gap = view.run_id, view.events, view.gap
            s.cursor, s.search, s.index_id = view.cursor, view.search, view.index_id
            self.refresh_context()
            if not poll:
                self.composer(False)
            self.show(line.strip().partition(" ")[0], message)
        finally:
            self.reading = False

    def request(self, line, *, confirmation=None, poll=False, trusted_start=False):
        if self.busy:
            return
        if confirmation is None and self._background(line):
            if self.reading:
                self.status("Read in progress. Cancel remains available")
                return
            self.reading = True
            self.generation += 1
            if not poll:
                self.session.follow = False
                self.session.history.append(line.strip().partition(" ")[0])
                self.status("Reading. Cancel remains available")
            self.run_worker(self.read_view(line, poll, self.generation))
            return
        self.generation += 1
        self.busy = True
        if confirmation is None:
            self.operation = line.split(" ", 1)[0]
        self.status("Refreshing" if poll else "Working")
        self.run_worker(self.perform(line, confirmation, poll, trusted_start))

    async def perform(self, line, confirmation, poll, trusted_start):
        s = self.session
        try:
            if (
                self.operation == "os"
                and confirmation is not None
                and s.review
                and s.review.code == confirmation
            ):
                with self.suspend():
                    message = s.execute("", confirmation=confirmation)
            else:
                message = await asyncio.to_thread(
                    s.execute, line, confirmation=confirmation, poll=poll
                )
                if trusted_start and s.review:
                    message = await asyncio.to_thread(
                        s.execute, "", confirmation=s.review.code
                    )
            if s.stop.is_set():
                self.exit()
                return
            self.refresh_context()
            if not poll:
                self.composer(False)
            if s.review:
                self.query_one("#palette").display = False
                field = self.query_one("#confirm", Input)
                field.display = True
                field.placeholder = (
                    f"Type {s.review.code} to confirm   /   Esc dismisses"
                )
                field.focus()
                self.status("Review exact action")
            elif confirmation is not None:
                self.finish_review()
                if self.operation == "send" and s.accepted_submission:
                    self.query_one("#task", TextArea).clear()
            self.show("Review" if s.review else self.operation, message)
        finally:
            self.busy = False
