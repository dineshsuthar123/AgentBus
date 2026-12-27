"""Drive the installed client on real PTYs. Do not record terminal contents."""

from __future__ import annotations

import argparse
import codecs
import json
import os
import platform
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from importlib import metadata
from pathlib import Path


def _pty_size(master, rows, cols, child=None):
    import fcntl
    import signal
    import struct
    import termios

    fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    if child is not None:
        # start_new_session gives the child no controlling terminal. The
        # kernel updates the PTY size but cannot notify a foreground group.
        child.send_signal(signal.SIGWINCH)


class Terminal:
    def __init__(self, root, plain, metrics, *, command=None, home=None):
        start = time.perf_counter()
        import pyte

        self.condition = threading.Condition()
        self.position = 0
        self.screen = pyte.Screen(132, 34)
        self.stream = pyte.Stream(self.screen)
        self.error = False
        command = command or [
            sys.executable,
            "-I",
            "-X",
            "utf8=0",
            "-m",
            "syndra.cli",
            "shell",
            "--no-animation",
        ]
        if plain:
            command.append("--plain")
        self.data = ""
        self.closed = False
        env = {
            **os.environ,
            "HOME": home or root,
            "USERPROFILE": home or root,
            "TERM": "xterm-256color",
            "NO_COLOR": "1",
        }
        if sys.platform == "win32":
            from winpty import Backend, PtyProcess

            self.launch = time.perf_counter()
            self.child = PtyProcess.spawn(
                command, cwd=root, env=env, dimensions=(34, 132), backend=Backend.ConPTY
            )
            self.read = lambda: self.child.read(8192)
            self.write = self.child.write
            self.resize = lambda: self.child.setwinsize(26, 80)
            self.kill = lambda: self.child.terminate(force=True)
        else:
            import pty

            master, slave = pty.openpty()
            self.master = master
            _pty_size(master, 34, 132)
            self.launch = time.perf_counter()
            self.child = subprocess.Popen(
                command,
                stdin=slave,
                stdout=slave,
                stderr=slave,
                cwd=root,
                env=env,
                start_new_session=True,
            )
            os.close(slave)
            decoder = codecs.getincrementaldecoder("utf-8")()

            def read():
                while True:
                    raw = os.read(master, 8192)
                    text = decoder.decode(raw, final=not raw)
                    if text or not raw:
                        return text

            self.read = read
            self.write = lambda text: os.write(master, text.encode())
            self.resize = lambda: _pty_size(master, 26, 80, self.child)
            self.kill = self.child.kill
        metrics["driver_ms"] = round((self.launch - start) * 1000, 2)
        metrics["create_ms"] = round((time.perf_counter() - self.launch) * 1000, 2)
        import psutil

        self.process = psutil.Process(self.child.pid)
        threading.Thread(target=self.reader, daemon=True).start()

    def reader(self):
        try:
            while data := self.read():
                with self.condition:
                    self.position += len(data)
                    self.data = (self.data + data)[-131072:]
                    self.stream.feed(data)
                    self.condition.notify_all()
        except (EOFError, OSError):
            pass
        except (UnicodeError, ValueError, IndexError):
            self.error = True
        finally:
            with self.condition:
                self.closed = True
                self.condition.notify_all()

    def expect(self, predicate, label, send="", timeout=10):
        with self.condition:
            after = self.position if send else -1
            if send:
                self.write(send)

            def done():
                return self.closed or (
                    self.position > after and predicate(self.screen.display)
                )

            if (
                not self.condition.wait_for(done, timeout)
                or self.error
                or (self.closed and not predicate(self.screen.display))
            ):
                raise RuntimeError("missing rendered " + label)
            return self.screen.display

    def field(self, expected, send):
        self.expect(
            lambda rows: (
                unicodedata.normalize("NFC", rows[-3].strip("\u258a\u258e "))
                == expected
            ),
            "command field",
            send,
        )

    def finish(self):
        try:
            end = time.monotonic() + 8
            while not self.closed and time.monotonic() < end:
                time.sleep(0.05)
            if not self.closed:
                self.kill()
                raise RuntimeError("terminal did not exit")
        finally:
            if hasattr(self, "master"):
                os.close(self.master)
                self.child.wait(timeout=5)


def trial(root, plain, metrics):
    import psutil

    start = time.perf_counter()
    terminal = Terminal(str(root), plain, metrics)
    try:

        def elapsed():
            return round((time.perf_counter() - terminal.launch) * 1000, 2)

        marker = "compose" if plain else "Commands"
        terminal.expect(lambda rows: marker in terminal.data, "legacy marker")
        metrics["launch_ms"] = round((time.perf_counter() - start) * 1000, 2)
        terminal.expect(
            lambda rows: (
                any(row.strip() == ">" for row in rows)
                if plain
                else "Command   /" in rows[-3]
            ),
            "entry",
        )
        metrics["entry_ms"] = elapsed()
        terminal.expect(
            lambda rows: any("interpreter" in row for row in rows),
            "about receipt",
            "about\r",
        )
        metrics["accepted_ms"] = elapsed()
        if plain:
            terminal.expect(
                lambda rows: any("Detached" in row for row in rows),
                "plain quit",
                "quit\r",
            )
            return
        pattern = r"Type ([a-f0-9]{6}) to confirm"
        rows = terminal.expect(
            lambda rows: re.search(pattern, rows[-3]), "trust review", "trust\r"
        )
        code = re.search(pattern, rows[-3])[1]
        terminal.expect(
            lambda rows: (
                "CONNECTED" in "".join(rows[:3])
                and any("Authenticated" in row for row in rows)
            ),
            "authenticated workspace",
            code + "\r",
            timeout=25,
        )
        metrics["authenticated_ms"] = elapsed()
        procs = [terminal.process, *terminal.process.children(recursive=True)]

        def cpu():
            return sum(sum(p.cpu_times()[:2]) for p in procs)

        baseline = cpu()
        then = time.perf_counter()
        time.sleep(10)
        metrics["idle_core_percent"] = round(
            100 * (cpu() - baseline) / (time.perf_counter() - then), 2
        )
        timings = []
        token = secrets.token_hex(15)
        for i, char in enumerate(token, 1):
            start = time.perf_counter()
            terminal.field(token[:i], char)
            timings.append(round((time.perf_counter() - start) * 1000, 2))
        metrics["echo_ms"] = timings
        metrics["p95_ms"] = sorted(timings)[28]
        with terminal.condition:
            terminal.screen.resize(lines=26, columns=80)
            terminal.resize()
        time.sleep(0.25)
        terminal.field(
            token + "\u4e2d\u754c\u00e9", "\x1b[200~\u4e2d\u754ce\u0301\x1b[201~"
        )
        metrics["paste_resize"] = True
    finally:
        descendants = []
        if not plain and not terminal.closed:
            descendants = terminal.process.children(recursive=True)
            terminal.write("\x11")
        terminal.finish()
        _, alive = psutil.wait_procs(descendants, timeout=6)
        if alive:
            raise RuntimeError("unexpected surviving child")


def main():
    import psutil

    p = argparse.ArgumentParser()
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--sample", choices=("first", "warm", "plain"))
    args = p.parse_args()
    initialized = time.perf_counter()
    import pyte

    if os.name == "nt":
        import winpty

        del winpty
    pyte.Screen(132, 34)
    init_ms = (time.perf_counter() - initialized) * 1000
    report = {
        "schema": 2,
        "resize_delivery": "ConPTY" if os.name == "nt" else "TIOCSWINSZ+SIGWINCH",
        "harness_ms": round(init_ms, 2),
        "sample": args.sample,
        "cpu_count": os.cpu_count(),
        "ac": battery.power_plugged if (battery := psutil.sensors_battery()) else None,
        "load_percent": psutil.cpu_percent(interval=0.5),
        "wheel": json.loads(
            metadata.distribution("syndra").read_text("direct_url.json") or "{}"
        )
        .get("archive_info", {})
        .get("hashes"),
        "platform": platform.platform(),
        "python": platform.python_version(),
        "driver": "ConPTY" if os.name == "nt" else "PTY",
        "trials": [],
    }
    with (
        args.output.open("x", encoding="utf-8") as output,
        tempfile.TemporaryDirectory() as root,
    ):
        for index in (
            range(4) if not args.sample else [3 if args.sample == "plain" else 0]
        ):
            metrics = {"mode": "plain" if index == 3 else "screen"}
            report["trials"].append(metrics)
            try:
                trial(Path(root), index == 3, metrics)
                metrics["historical_comparator_ms"] = round(
                    metrics["launch_ms"]
                    + (init_ms if not report["trials"][:-1] else 0),
                    2,
                )
                metrics["result"] = (
                    "PASS"
                    if index == 3
                    or (
                        metrics["p95_ms"] < 100
                        and metrics["entry_ms"] < 2000
                        and metrics["idle_core_percent"] < 2
                    )
                    else "FAIL"
                )
            except (RuntimeError, OSError, psutil.Error, EOFError) as exc:
                metrics["result"] = "FAIL"
                metrics["reason"] = (
                    str(exc) if type(exc) is RuntimeError else type(exc).__name__
                )
            output.seek(0)
            json.dump(report, output, indent=2)
            output.truncate()
            output.flush()
            print(
                metrics["mode"],
                metrics["result"],
                metrics.get("reason", ""),
                flush=True,
            )
    return int(any(t["result"] != "PASS" for t in report["trials"]))


if __name__ == "__main__":
    sys.exit(main())
