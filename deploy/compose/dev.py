"""Prepare a disposable, loopback-only enterprise development environment."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import secrets
import subprocess

DIRECTORY = Path(__file__).resolve().parent
TENANTS = (
    ("preview-alpha", "Preview Alpha", "alpha-owner"),
    ("preview-beta", "Preview Beta", "beta-owner"),
)


def configure() -> None:
    env = DIRECTORY / ".env"
    try:
        fd = os.open(env, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600)
    except FileExistsError:
        print("Using existing local Compose configuration.")
        return
    with os.fdopen(fd, "w", encoding="ascii") as stream:
        stream.write("# Disposable preview credentials. Keep this file local.\n")
        for name in ("SYNDRA_DB_ADMIN_PASSWORD", "SYNDRA_DB_SERVICE_PASSWORD", "SYNDRA_IDENTITY_PASSWORD"):
            stream.write(f"{name}={secrets.token_urlsafe(36)}\n")
    print(f"Prepared generated preview credentials in {env}.")


def compose(*args: str) -> None:
    subprocess.run(
        ["docker", "compose", "--env-file", str(DIRECTORY / ".env"), "-f", str(DIRECTORY / "compose.yaml"), *args],
        check=True,
    )


def seed() -> None:
    for tenant, name, owner in TENANTS:
        compose(
            "run", "--rm", "--no-deps", "-T", "migrate", "agentbus.enterprise", "bootstrap",
            "--tenant", tenant, "--name", name, "--principal", owner,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("configure", "up", "seed"))
    args = parser.parse_args()
    configure()
    if args.command == "up":
        compose("up", "-d", "--build", "--wait", "db", "migrate", "api", "studio")
        seed()
        compose("up", "-d", "--wait", "worker")
        print("Studio is available at http://127.0.0.1:17880/enterprise/ with the default port.")
    elif args.command == "seed":
        seed()


if __name__ == "__main__":
    main()
