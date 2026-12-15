"""Own exactly one Windows Terminal JSON fragment; never edit settings.json."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

GUID = "{35eda23d-a6ca-4ed1-b25e-20a4d457c451}"


def fragment(executable: str) -> dict:
    return {
        "profiles": [
            {
                "guid": GUID,
                "name": "Syndra Workspace",
                "tabColor": "#009D9D",
                "commandline": subprocess.list2cmdline(
                    [executable, "-I", "-m", "syndra.cli", "shell"]
                ),
            }
        ]
    }


def change(base: Path, action: str, executable: str):
    directory = base
    for component in ("Microsoft", "Windows Terminal", "Fragments", "Syndra"):
        directory /= component
        if directory.is_symlink() or directory.resolve() != directory.absolute():
            raise ValueError("Unsafe fragment directory.")
    path = directory / "workspace.json"
    if path.is_symlink() or path.resolve() != path.absolute():
        raise ValueError("Unsafe fragment path.")
    if path.exists():
        old = json.loads(path.read_text(encoding="utf-8"))
        if (
            action == "install"
            or len(old.get("profiles", [])) != 1
            or old["profiles"][0].get("guid") != GUID
        ):
            raise ValueError("Existing fragment is not available for installation.")
        if action == "uninstall":
            path.unlink()
            return
    elif action != "install":
        raise ValueError("Fragment not installed.")
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", dir=directory, delete=False, encoding="utf-8"
    ) as f:
        json.dump(fragment(executable), f, indent=2)
    try:
        if action == "install":
            os.link(f.name, path)
        else:
            os.replace(f.name, path)
    finally:
        Path(f.name).unlink(missing_ok=True)


def manage(action: str) -> int:
    if os.name != "nt":
        print("Windows Terminal profile management requires Windows.", file=sys.stderr)
        return 2
    try:
        change(Path(os.environ["LOCALAPPDATA"]), action, sys.executable)
    except (KeyError, ValueError, OSError, TypeError, AttributeError):
        print(
            "Cannot change fragment. Check ownership and requested action.",
            file=sys.stderr,
        )
        return 1
    print("Syndra fragment updated. Restart Windows Terminal.")
    return 0
