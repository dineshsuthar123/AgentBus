"""Launch the owned Patroni/PostgreSQL dispatch qualification fixture."""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from secrets import token_urlsafe

import httpx
import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parents[1]
PROFILE = ROOT / "deploy" / "patroni" / "compose.yaml"
NODES = ("pg1", "pg2", "pg3")
SERVICE_ROLE = "syndra_enterprise_service"


def wait_for(check, description: str, seconds: float = 60):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        value = check()
        if value:
            return value
        time.sleep(0.25)
    raise RuntimeError(f"Timed out waiting for {description}")


class Laboratory:
    def __init__(self) -> None:
        context = subprocess.check_output(("docker", "context", "show"), text=True).strip()
        endpoint = subprocess.check_output(
            ("docker", "context", "inspect", context, "--format", '{{ (index .Endpoints "docker").Host }}'),
            text=True,
        ).strip()
        if not endpoint.startswith(("npipe:////./pipe/", "unix:///")):
            raise RuntimeError("The Patroni acceptance fixture requires a local Docker engine")
        self.docker = ("docker", "--context", context)
        self.project = "syndra-patroni-qualification-" + os.urandom(6).hex()
        self.compose = (*self.docker, "compose", "-p", self.project, "-f", str(PROFILE))
        self.admin_password = token_urlsafe(24)
        self.service_password = token_urlsafe(24)
        self.environment = {
            **os.environ, "SYNDRA_HA_ADMIN_PASSWORD": self.admin_password,
            "SYNDRA_HA_REPLICATION_PASSWORD": token_urlsafe(24),
        }
        self.ports: dict[str, dict[int, int]] = {}

    def command(self, *args: str, docker: bool = False, timeout: int = 30) -> str:
        completed = subprocess.run(
            (*(self.docker if docker else self.compose), *args), cwd=ROOT, env=self.environment,
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
        if completed.returncode:
            # Compose can include interpolated credentials in an error message.
            raise RuntimeError(f"Owned Patroni fixture command {args[0]} failed with status {completed.returncode}")
        return completed.stdout.strip()

    def start(self) -> None:
        self.command("up", "-d", "--build", timeout=240)
        for node in NODES:
            self.refresh_ports(node)
        primary, _ = self.wait_synced()
        with self.connect(node=primary) as db:
            db.execute(sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD {}").format(
                sql.Identifier(SERVICE_ROLE), sql.Literal(self.service_password),
            ))
            db.execute("CREATE DATABASE syndra")

    def shutdown(self) -> None:
        self.command("down", "--volumes", "--remove-orphans", timeout=50)

    def refresh_ports(self, node: str) -> None:
        self.ports[node] = {port: self.loopback_port(node, port) for port in (5432, 8008)}

    def loopback_port(self, node: str, port: int) -> int:
        mapping = self.command("port", node, str(port))
        match = re.fullmatch(r"127\.0\.0\.1:([0-9]+)", mapping)
        if match is None:
            raise RuntimeError("Fixture database and management ports must bind only to numeric loopback")
        return int(match[1])

    def names(self, node: str, port: int) -> tuple[str, int]:
        if node not in NODES:
            raise ValueError("Unknown disposable PostgreSQL node")
        return "127.0.0.1", self.ports[node][port]

    def dsn(self, *, service: bool = False, node: str | None = None, database: str = "syndra") -> str:
        nodes = (node,) if node is not None else NODES
        addresses = [self.names(item, 5432) for item in nodes]
        return make_conninfo(
            host=",".join(host for host, _ in addresses), port=",".join(str(port) for _, port in addresses),
            user=SERVICE_ROLE if service else "postgres",
            password=self.service_password if service else self.admin_password,
            dbname=database, connect_timeout=2, sslmode="disable",
            target_session_attrs="read-write" if node is None else "any",
            application_name="syndra-ha-service" if service else "syndra-ha-admin",
        )

    def connect(self, *, node: str | None = None, database: str = "postgres"):
        return psycopg.connect(self.dsn(node=node, database=database), autocommit=True, row_factory=dict_row)

    def role(self, node: str) -> str:
        host, port = self.names(node, 8008)
        try:
            with httpx.Client(trust_env=False, timeout=1) as http:
                result = http.get(f"http://{host}:{port}/patroni")
            return result.json().get("role", "unknown") if result.is_success else "unknown"
        except (httpx.RequestError, ValueError):
            return "unreachable"

    def wait_synced(self, *, exclude: str | None = None) -> tuple[str, str]:
        def ready():
            for node in NODES:
                if node == exclude or self.role(node) not in ("master", "primary"):
                    continue
                try:
                    with self.connect(node=node) as db:
                        rows = db.execute(
                            "SELECT application_name FROM pg_stat_replication "
                            "WHERE state='streaming' AND sync_state='sync'"
                        ).fetchall()
                        if len(rows) == 1 and rows[0]["application_name"] in NODES:
                            return node, rows[0]["application_name"]
                except psycopg.OperationalError:
                    continue
            return None

        return wait_for(ready, "an eligible leader with a streaming synchronous follower", seconds=100)

    def direct_read_only(self, node: str) -> bool:
        try:
            with self.connect(node=node) as db:
                return db.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] == "on"
        except psycopg.OperationalError:
            return True

    def fault(self, action: str, node: str) -> None:
        if node not in NODES:
            raise ValueError("Unknown disposable PostgreSQL node")
        identity = self.command("ps", "--all", "-q", node)
        if not re.fullmatch(r"[a-f0-9]{64}", identity):
            raise RuntimeError("Could not resolve the owned PostgreSQL container")
        label = self.command(
            "inspect", identity, "--format", '{{ index .Config.Labels "com.docker.compose.project" }}', docker=True,
        )
        if label != self.project:
            raise RuntimeError("Refusing to fault a container outside the generated fixture")
        if action == "isolate-dcs":
            self.command("network", "disconnect", f"{self.project}_dcs", identity, docker=True)
        elif action in {"kill", "pause", "unpause"}:
            self.command(action, identity, docker=True)
        else:
            raise ValueError("Unknown owned fixture fault")


@contextmanager
def laboratory():
    cluster = Laboratory()
    try:
        cluster.start()
        yield cluster
    finally:
        cluster.shutdown()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--junit", type=Path, required=True)
    args = parser.parse_args()
    for path in (args.output, args.junit):
        path.resolve().parent.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ, "SYNDRA_TEST_PATRONI": "1",
        "SYNDRA_TEST_PATRONI_REPORT": str(args.output.resolve()),
    }
    return subprocess.run(
        (sys.executable, "-m", "pytest", "-q", "tests/enterprise/test_patroni_dispatch.py",
         f"--junitxml={args.junit.resolve()}"), cwd=ROOT, env=env,
    ).returncode


if __name__ == "__main__":
    raise SystemExit(main())
