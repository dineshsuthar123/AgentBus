"""Offline upgrade, rollback and removal drill on synthetic data in a fresh home."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from importlib import metadata
from pathlib import Path


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def require(condition, reason: str) -> None:
    if not condition:
        raise RuntimeError(reason)


def inspect_origin(expected: str) -> dict:
    import agentbus
    import syndra

    for package in (agentbus, syndra):
        location = package.__file__
        require(
            location is not None
            and Path(location).resolve().is_relative_to(Path(sys.prefix).resolve()),
            "Imported from outside the isolated installation",
        )
    dist = metadata.distribution("syndra")
    origin = json.loads(dist.read_text("direct_url.json") or "{}")
    archive = origin.get("archive_info", {}).get("hashes", {}).get("sha256")
    require(
        archive == expected, "Installed distribution differs from the intended wheel"
    )
    return {
        "version": dist.version,
        "wheel_sha256": archive,
        "dependencies": sorted(
            f"{d.name}=={d.version}" for d in metadata.distributions()
        ),
    }


def coordinator(root):
    from agentbus.config import AgentBusConfig
    from agentbus.product.migrations import MigrationCoordinator

    return MigrationCoordinator(
        AgentBusConfig(state_dir=str(root), workspace_dir=str(root.parent))
    )


def invalid_schemas(parent: Path) -> list[str]:
    from agentbus.execution.schema import SCHEMA_VERSION
    from agentbus.execution.state_store import StateStore
    from agentbus.intelligence.schema import LATEST_SCHEMA_VERSION

    rejected = []
    for i, name in enumerate(("state", "index")):
        for mode in ("newer", "invalid"):
            folder = parent / f"{name}-{mode}"
            folder.mkdir()
            manager = coordinator(folder)
            path = manager.status().targets[i].path
            if mode == "invalid":
                path.write_bytes(b"corrupt synthetic database")
            elif i:
                with closing(sqlite3.connect(path)) as db:
                    db.execute(f"PRAGMA user_version={LATEST_SCHEMA_VERSION + 1}")
            else:
                StateStore(path)
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute(
                        "UPDATE schema_metadata SET value=? WHERE key='schema_version'",
                        (str(SCHEMA_VERSION + 1),),
                    )
            before = digest(path)
            require(
                manager.status().targets[i].state.value == mode,
                "Wrong unsafe schema classification",
            )
            try:
                manager.apply()
            except ValueError as exc:
                require(
                    "Unsafe Syndra migration" in str(exc),
                    "Unexpected migration failure",
                )
            else:
                raise RuntimeError("Unsafe migration was accepted")
            require(
                before == digest(path) and not manager.journal_path.exists(),
                "Unsafe migration changed storage",
            )
            rejected.append(folder.name)
    return rejected


def probe(phase: str, expected: str) -> dict:
    from agentbus.execution.models import RunRecord, RunStatus
    from agentbus.execution.state_store import StateStore
    from agentbus.intelligence.migrations import apply_migrations
    from agentbus.intelligence.schema import LATEST_SCHEMA_VERSION

    root = Path.cwd()
    require(
        sys.prefix != sys.base_prefix
        and Path.home().samefile(root)
        and Path(sys.prefix).samefile(root / "venv")
        and root.name.startswith("Syndra "),
        "Expected a disposable home",
    )
    result = inspect_origin(expected)
    from importlib.util import find_spec

    require(
        (find_spec("agentbus.shell") is not None) == (phase == "upgrade"),
        "Terminal package installation is inconsistent with the installed wheel",
    )
    result["interpreter_sha256"] = digest(Path(sys.executable))
    manager = coordinator(root / ("recovery" if phase == "rollback" else "data"))
    if phase == "seed":
        store = StateStore(manager.state_path)
        store.create_run(
            RunRecord(
                run_id="snapshot",
                original_task="Review 日本語",
                model="deterministic",
                workspace=str(root),
                status=RunStatus.SUCCEEDED,
                reviewer_status="approved",
            )
        )
        with closing(sqlite3.connect(manager.index_path)) as db, db:
            apply_migrations(db, target_version=1)
            db.execute(
                "INSERT INTO repositories(repository_id,key_hash,display_name,schema_version,created_at) "
                "VALUES (?,?,?,1,?)",
                ("historical", "a" * 64, "日本語", "2026-01-01T00:00:00Z"),
            )
    elif phase == "upgrade":
        require(
            [t.state.value for t in manager.plan().targets] == ["required", "required"],
            "Missing schema migration",
        )
        report = manager.apply()
        require(
            len(report.backups) == 2 and manager.verify().ok,
            "Incomplete migration or backup",
        )
        require(not manager.apply().backups, "Repeated migration created new backups")
        # Separate pre-upgrade files only. Never point the old package at the migrated pair.
        rollback = coordinator(root / "recovery")
        rollback.state_path.parent.mkdir()
        for backup, target in zip(
            report.backups, (rollback.state_path, rollback.index_path), strict=True
        ):
            with (
                closing(sqlite3.connect(backup)) as source,
                closing(sqlite3.connect(target)) as dest,
            ):
                source.backup(dest)
        result["rejected"] = invalid_schemas(root)
    elif phase != "rollback":
        raise ValueError("unknown phase")
    store = StateStore(manager.state_path)
    run = store.get_run("snapshot")
    require(
        (run.status.value, run.reviewer_status, run.original_task)
        == ("succeeded", "approved", "Review 日本語"),
        "Run history changed",
    )
    with closing(sqlite3.connect(manager.index_path)) as db:
        require(
            db.execute(
                "SELECT display_name FROM repositories WHERE repository_id='historical'"
            ).fetchone()
            == ("日本語",),
            "Index history changed",
        )
        index = db.execute("PRAGMA user_version").fetchone()[0]
    versions = [store.schema_version, index]
    require(
        versions == ([8, LATEST_SCHEMA_VERSION] if phase == "upgrade" else [7, 1]),
        "Wrong database version",
    )
    return {**result, "schema": versions}


def run(args, home: Path, report: dict) -> None:
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper()
        in {
            "PATH",
            "SYSTEMROOT",
            "WINDIR",
            "SYSTEMDRIVE",
            "COMSPEC",
            "PATHEXT",
            "LANG",
            "LC_ALL",
        }
    }
    env.update(
        {
            key: str(home)
            for key in (
                "TMP",
                "TEMP",
                "TMPDIR",
                "HOME",
                "USERPROFILE",
                "LOCALAPPDATA",
                "APPDATA",
            )
        }
    )
    env.update(
        PIP_CONFIG_FILE=os.devnull, PIP_NO_INDEX="1", PIP_DISABLE_PIP_VERSION_CHECK="1"
    )

    def invoke(executable, *parts):
        result = subprocess.run(
            [str(executable), "-I", *parts],
            cwd=home,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=180,
            check=False,
        )
        if result.returncode:
            # Only show the last error locally. No raw diagnostics or private paths in evidence.
            print(
                result.stderr.decode("utf-8", "backslashreplace")[-1200:],
                file=sys.stderr,
            )
            raise RuntimeError(f"Upgrade probe failed with exit {result.returncode}")
        return result.stdout

    prefix = home / "venv"
    invoke(sys.executable, "-m", "venv", str(prefix))
    py = prefix / ("Scripts/python.exe" if os.name == "nt" else "bin/python")

    def pip(*arguments):
        invoke(py, "-m", "pip", "--isolated", "--disable-pip-version-check", *arguments)

    for phase, wheel in (
        ("seed", args.previous),
        ("upgrade", args.candidate),
        ("rollback", args.previous),
    ):
        report["phase"] = phase
        package = str(wheel) + ("[shell]" if phase == "upgrade" else "")
        pip(
            "install",
            *(["--no-deps"] if phase == "rollback" else []),
            "--no-index",
            "--no-cache-dir",
            "--only-binary=:all:",
            "--no-compile",
            "--find-links",
            str(args.wheelhouse),
            "--force-reinstall",
            package,
        )
        pip("check")
        payload = invoke(
            py,
            str(Path(__file__).resolve()),
            "_probe",
            phase,
            report[phase + "_sha256"],
        )
        report[phase] = json.loads(payload)
        if phase == "upgrade":
            modes = []
            for mode in ("0", "1"):
                data = json.loads(
                    invoke(
                        py, "-X", "utf8=" + mode, "-m", "syndra.cli", "shell", "--plain"
                    )
                )
                require(
                    Path(data["workspace"]).samefile(home)
                    and data["state"].startswith("offline"),
                    "Non-interactive shell escaped isolated home",
                )
                modes.append(mode)
            report["utf8_modes"] = modes
    report["phase"] = "uninstall"
    pip("uninstall", "-y", "syndra")
    invoke(
        py,
        "-c",
        "import importlib.util as i;raise SystemExit(int(any(i.find_spec(n) is not None "
        "for n in ('agentbus','syndra'))))",
    )
    require(
        not any(
            (py.parent / name).exists()
            for name in ("syndra", "syndra.exe", "agentbus", "agentbus.exe")
        ),
        "Console entry point survived uninstall",
    )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for key in ("previous", "candidate", "wheelhouse", "output"):
        p.add_argument(
            "--" + key, type=lambda name: Path(name).resolve(), required=True
        )
    args = p.parse_args()
    before, after = digest(args.previous), digest(args.candidate)
    require(before != after, "Use two different releases")
    require(args.wheelhouse.is_dir(), "Missing offline wheelhouse")
    report = {
        "result": "FAIL",
        "python": platform.python_version(),
        "driver_sha256": digest(Path(__file__)),
        "base_interpreter_sha256": digest(Path(sys.executable)),
        "platform": platform.platform(),
        "seed_sha256": before,
        "upgrade_sha256": after,
        "rollback_sha256": before,
        "phase": "venv",
        "wheelhouse": {
            f.name: digest(f) for f in sorted(args.wheelhouse.glob("*.whl"))
        },
    }
    start = time.monotonic()
    with args.output.open("x", encoding="utf-8") as out:
        try:
            with tempfile.TemporaryDirectory(prefix="Syndra 日本語 ") as home:
                run(args, Path(home).resolve(), report)
            report.update(result="PASS", phase="complete")
        finally:
            report["elapsed_seconds"] = round(time.monotonic() - start, 2)
            json.dump(report, out, indent=2)
    print(report["python"], report["result"], report["elapsed_seconds"])


if __name__ == "__main__":
    if sys.argv[1:2] == ["_probe"]:
        print(json.dumps(probe(*sys.argv[2:])))
    else:
        main()
