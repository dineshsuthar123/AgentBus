"""Optional interactive client. Ordinary CLI startup never imports Textual."""

from __future__ import annotations

import argparse
import getpass
import os
import sys
import warnings
from pathlib import Path

from .display import render


def parser():
    p = argparse.ArgumentParser(
        prog="syndra shell", description="Authenticated terminal workspace"
    )
    p.add_argument("--workspace", type=Path, default=Path.cwd())
    p.add_argument(
        "--trust",
        action="store_true",
        help="Trust this repository and load its configuration",
    )
    p.add_argument("--profile", choices=("local", "enterprise"), default="local")
    for name in ("server", "tenant", "project", "environment"):
        p.add_argument("--" + name)
    p.add_argument(
        "--plain",
        action="store_true",
        help="Linear text interface; redirected I/O prints discovery only",
    )
    p.add_argument("--density", choices=("auto", "compact"), default="auto")
    p.add_argument("--theme", choices=("dark", "light", "mono"), default="dark")
    p.add_argument("--no-animation", "--reduced-motion", action="store_true")
    p.add_argument("--no-mouse", action="store_true")
    p.add_argument("--palette-key", choices=["f1", "f2", "f3", "f4"], default="f2")
    p.add_argument("--terminal-profile", choices=("install", "update", "uninstall"))
    return p


def _linear_command(session, line):
    # Keep all reviews and state-changing commands synchronous. On Windows
    # a socket read can otherwise keep the main thread inside recv until timeout.
    from .catalogue import dashboard_read

    if not dashboard_read(line):
        return session.execute(line)

    from concurrent.futures import Future
    from threading import Thread

    result = Future()

    def read():
        try:
            result.set_result(session.execute(line))
        except BaseException as exc:  # noqa: BLE001 - propagate to the main thread
            result.set_exception(exc)

    worker = Thread(target=read, daemon=True, name="syndra-plain-read")
    worker.start()
    try:
        while worker.is_alive():
            worker.join(0.05)
        return result.result()
    except KeyboardInterrupt:
        # No next command can see a partial result. main closes this session,
        # preserving the private handoff and any uncertain submission.
        print("Read interrupted. Leaving the shell. No task cancellation was sent.")
        print("Open the same workspace and use attach, then resolve uncertain requests.")
        raise


def linear(session):
    print("SYNDRA  /  help · compose · quit")
    while not session.stop.is_set():
        print(session.context)
        line = input("> ").strip()
        if not line:
            continue
        if line == "compose":
            print(
                "Enter your task. A single dot finishes editing. Submission requires review."
            )
            lines = []
            while (part := input()) != ".":
                lines.append(part)
                if sum(map(len, lines)) + len(lines) > 100000:
                    raise ValueError("Task too long.")
            line = "send " + "\n".join(lines)
        print(_linear_command(session, line))
        if session.review:
            print(f"Type {session.review.code} to confirm, or Enter to dismiss.")
            print(session.execute("", confirmation=input("review > ").strip()))


def main(argv=None) -> int:
    p = parser()
    args = p.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure") and not sys.stdout.isatty():
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    if args.terminal_profile:
        from .launcher import manage

        return manage(args.terminal_profile)
    remote = [args.server, args.tenant, args.project, args.environment]
    if args.profile == "enterprise":
        if not all(remote) or args.trust:
            p.error(
                "Enterprise requires --server --tenant --project --environment without --trust."
            )
    elif any(remote):
        p.error("Use --profile enterprise for remote connections.")
    session = None
    try:
        from .session import Session, installation

        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            print(
                render(
                    {
                        **installation(),
                        "workspace": str(args.workspace.resolve()),
                        "profile": args.profile,
                        "state": "offline · interactive terminal required; no input executed",
                    }
                )
            )
            return 0
        enterprise = None
        if args.profile == "enterprise":
            from .enterprise import EnterpriseClient, EnterpriseProfile

            profile = EnterpriseProfile(*remote)
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                enterprise = EnterpriseClient(
                    profile, getpass.getpass("Human Enterprise bearer (session only): ")
                )
        session = Session(args.workspace, enterprise)
        connect = args.trust or enterprise is not None
        if args.plain or os.environ.get("TERM") == "dumb":
            if connect:
                print(session.execute("reconnect" if enterprise else "trust"))
                if session.review:
                    print(session.execute("", confirmation=session.review.code))
            linear(session)
            return 0
        from .app import Workspace

        app = Workspace(
            session,
            connect=connect,
            theme="mono" if "NO_COLOR" in os.environ else args.theme,
            palette_key=args.palette_key,
            reduced_motion=args.no_animation,
            density=args.density,
        )
        app.run(mouse=not args.no_mouse)
        return app.return_code or 0
    except (EOFError, KeyboardInterrupt):
        return 130
    except ImportError:
        print(
            "Install the terminal extra with python -m pip install 'syndra[shell]'.",
            file=sys.stderr,
        )
    except Exception:  # noqa: BLE001 - a TUI failure must not expose credentials
        print(
            "Shell unavailable. Check profile, workspace and installation with syndra doctor.",
            file=sys.stderr,
        )
    finally:
        if session:
            session.close()
    return 1
