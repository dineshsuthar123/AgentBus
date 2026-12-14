"""Drive the installed client on real PTYs. Do not record terminal contents."""

from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import psutil


class Terminal:
    def __init__(self, root, plain):
        command = [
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
        env = {**os.environ, "TERM": "xterm-256color", "NO_COLOR": "1"}
        if sys.platform == "win32":
            from winpty import Backend, PtyProcess

            self.child = PtyProcess.spawn(
                command, cwd=root, env=env, dimensions=(34, 132), backend=Backend.ConPTY
            )
            self.read = lambda: self.child.read(8192)
            self.write = self.child.write
            self.resize = lambda: self.child.setwinsize(26, 80)
            self.kill = lambda: self.child.terminate(force=True)
        else:
            import fcntl
            import pty
            import struct
            import termios

            master, slave = pty.openpty()
            self.master = master

            def size(rows, cols):
                fcntl.ioctl(
                    master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0)
                )

            size(34, 132)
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
            self.read = lambda: os.read(master, 8192).decode("utf-8", "replace")
            self.write = lambda text: os.write(master, text.encode())
            self.resize = lambda: size(26, 80)
            self.kill = self.child.kill
        self.process = psutil.Process(self.child.pid)
        threading.Thread(target=self.reader, daemon=True).start()

    def reader(self):
        try:
            while data := self.read():
                self.data = (self.data + data)[-131072:]
        except (EOFError, OSError):
            pass
        finally:
            self.closed = True

    def see(self, marker):
        end = time.monotonic() + 10
        while marker not in self.data:
            if self.closed or time.monotonic() > end:
                raise RuntimeError(f"missing terminal signal {marker!r}")
            time.sleep(0.001)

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
    start = time.perf_counter()
    terminal = Terminal(str(root), plain)
    try:
        terminal.see("compose" if plain else "Commands")
        metrics["launch_ms"] = round((time.perf_counter() - start) * 1000, 1)
        if plain:
            terminal.write("about\r")
            terminal.see("interpreter")
            terminal.write("quit\r")
            terminal.see("Detached")
            return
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
        for char in "ZYXWVUTSRQPONMLKJIHGFEDCBA9876":
            terminal.data = ""
            start = time.perf_counter()
            terminal.write(char)
            terminal.see(char)
            timings.append(round((time.perf_counter() - start) * 1000, 2))
        metrics["echo_ms"] = timings
        metrics["p95_ms"] = sorted(timings)[28]
        terminal.resize()
        time.sleep(0.25)
        terminal.write("\x1b[200~中界\x1b[201~")
        terminal.see("中")
        terminal.write("\x11")
    finally:
        terminal.finish()


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    report = {
        "platform": platform.platform(),
        "python": platform.python_version(),
        "driver": "ConPTY" if os.name == "nt" else "PTY",
        "trials": [],
    }
    with (
        args.output.open("x", encoding="utf-8") as output,
        tempfile.TemporaryDirectory() as root,
    ):
        for index in range(4):
            metrics = {"mode": "plain" if index == 3 else "screen"}
            report["trials"].append(metrics)
            try:
                trial(Path(root), index == 3, metrics)
                metrics["result"] = (
                    "PASS"
                    if index == 3
                    or (
                        metrics["p95_ms"] < 100
                        and metrics["launch_ms"] < 2000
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
