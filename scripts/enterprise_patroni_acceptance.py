"""Launch the owned Patroni/PostgreSQL dispatch qualification fixture."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import warnings
from base64 import b64decode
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
DCS_PATH = "/qualification/syndra-dispatch-lab/"
PRIMARY_ROLES = ("master", "primary")
PATRONI_ROLES = (*PRIMARY_ROLES, "replica", "demoted", "uninitialized", "unreachable")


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
        self.preserve_volumes = False
        self.stage = "startup"
        self.cluster_transitions: list[dict] = []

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
        if self.preserve_volumes:
            self.command("stop", timeout=50)
        else:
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

    def election(self) -> dict:
        """Read the leader lease and synchronous membership in one linearizable range."""
        response = self.command(
            "exec", "-T", "etcd", "etcdctl", "--endpoints=http://127.0.0.1:2379",
            "get", DCS_PATH, "--prefix", "--write-out=json", timeout=5,
        )
        keys = {}
        leader_lease = None
        for row in json.loads(response).get("kvs", []):
            key = b64decode(row["key"]).decode("utf-8")
            if key in (DCS_PATH + "leader", DCS_PATH + "sync"):
                keys[key] = b64decode(row["value"]).decode("utf-8")
            if key == DCS_PATH + "leader":
                leader_lease = row.get("lease")
        leader = keys.get(DCS_PATH + "leader")
        sync = json.loads(keys.get(DCS_PATH + "sync", "{}"))
        sync_leader = sync.get("leader")
        members = set((sync.get("sync_standby") or "").replace(" ", "").split(",")) - {""}
        return {
            "leader": leader if leader in NODES else None,
            "leader_lease": leader_lease if leader in NODES else None,
            "sync_leader": sync_leader if sync_leader in NODES else None,
            "sync_standbys": [name for name in NODES if name in members],
            "sync_has_unknown_members": not members.issubset(NODES),
        }

    def replication(self, node: str) -> list[dict]:
        with self.connect(node=node) as db:
            return db.execute(
                "SELECT application_name, state = 'streaming' AS streaming, "
                "sync_state = 'sync' AS synchronous, "
                "coalesce(replay_lsn >= pg_current_wal_flush_lsn(), false) AS caught_up "
                "FROM pg_stat_replication WHERE application_name = ANY(%s) ORDER BY application_name",
                (list(NODES),),
            ).fetchall()

    def observe_election(self) -> dict | None:
        try:
            election = self.election()
        except (RuntimeError, subprocess.TimeoutExpired, OSError, ValueError):
            election = None
        observation = {"stage": self.stage, "dcs": election}
        if not self.cluster_transitions or observation != self.cluster_transitions[-1]:
            if len(self.cluster_transitions) == 24:
                self.cluster_transitions.pop(0)
            self.cluster_transitions.append(observation)
        return election

    def wait_primary(self, expected: str) -> str:
        def ready():
            election = self.observe_election()
            if not election or election["leader"] != expected:
                return None
            if self.role(expected) in PRIMARY_ROLES and not self.direct_read_only(expected):
                return expected
            return None

        return wait_for(ready, f"{expected} to become the DCS leader and SQL writer", seconds=60)

    def wait_synced(
        self, *, expected: str | None = None, all_followers: bool = False, seconds: float = 100,
    ) -> tuple[str, str]:
        def ready():
            election = self.observe_election()
            if (
                not election or not election["leader"] or election["leader"] != election["sync_leader"]
                or election["sync_has_unknown_members"]
            ):
                return None
            node = election["leader"]
            if (expected and node != expected) or self.role(node) not in PRIMARY_ROLES:
                return None
            try:
                rows = self.replication(node)
            except psycopg.OperationalError:
                return None
            streaming = {row["application_name"] for row in rows if row["streaming"] and row["caught_up"]}
            if all_followers and streaming != set(NODES) - {node}:
                return None
            eligible = [row["application_name"] for row in rows if row["synchronous"]]
            if len(eligible) == 1 and eligible == election["sync_standbys"] and eligible[0] in streaming:
                return node, eligible[0]
            return None

        return wait_for(ready, "DCS and PostgreSQL to agree on a caught-up synchronous follower", seconds=seconds)

    @contextmanager
    def capture_failure(self):
        try:
            yield
        except BaseException:
            try:
                self.record_failure()
            except Exception:
                warnings.warn("Unable to write sanitized Patroni failure diagnostics", stacklevel=2)
            raise

    def record_failure(self) -> None:
        destination = os.environ.get("SYNDRA_TEST_PATRONI_REPORT")
        if not destination:
            return
        path = Path(destination)
        report = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"observed": {}}
        self.observe_election()
        states = {}
        for node in NODES:
            role = self.role(node) if node in self.ports else "unreachable"
            state = {"patroni_role": role if role in PATRONI_ROLES else "unknown"}
            states[node] = state
            try:
                identity = self.command("ps", "--all", "-q", node, timeout=5)
                if re.fullmatch(r"[a-f0-9]{64}", identity):
                    status = self.command(
                        "inspect", identity, "--format", "{{.State.Status}} {{.State.ExitCode}} {{.State.OOMKilled}}",
                        docker=True, timeout=5,
                    )
                    match = re.fullmatch(r"(created|running|paused|restarting|removing|exited|dead) (\d+) (true|false)", status)
                    if match:
                        state["container_status"], code, oom = match.groups()
                        state["container_exit_code"] = int(code)
                        state["container_oom_killed"] = oom == "true"
            except (RuntimeError, subprocess.TimeoutExpired, OSError):
                pass
            if node not in self.ports:
                continue
            try:
                with self.connect(node=node) as db:
                    state.update(db.execute(
                        "SELECT pg_is_in_recovery() AS recovery, "
                        "current_setting('transaction_read_only') = 'on' AS read_only, "
                        "(pg_control_checkpoint()).timeline_id AS timeline"
                    ).fetchone())
                if not state["recovery"]:
                    state["replication"] = self.replication(node)
            except psycopg.OperationalError:
                state["postgres_reachable"] = False
        report["failure_diagnostics"] = {
            "stage": self.stage, "election_transitions": self.cluster_transitions, "nodes": states,
        }
        path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")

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
        with cluster.capture_failure():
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
         "tests/enterprise/test_patroni_recovery_binding.py", f"--junitxml={args.junit.resolve()}"), cwd=ROOT, env=env,
    ).returncode


if __name__ == "__main__":
    raise SystemExit(main())
