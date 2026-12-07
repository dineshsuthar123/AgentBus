"""Compare synchronous v1 recording with and without the v2 checkpoint worker."""

from __future__ import annotations

import argparse
import base64
import ipaddress
import json
import math
import os
import platform
import socket
import ssl
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from secrets import token_urlsafe
from tempfile import TemporaryDirectory

import httpx
import psycopg
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

from agentbus.enterprise.__main__ import bootstrap
from agentbus.enterprise.audit import append_event, verify_events
from agentbus.enterprise.audit_archive import LocalAuditArchive, verify_archive
from agentbus.enterprise.audit_merkle import AuditTreeReceipt, verify_tree_receipt
from agentbus.enterprise.audit_merkle_store import enroll, status
from agentbus.enterprise.audit_witness import load_witness_registry
from agentbus.enterprise.audit_witness_remote import APPEND_TOKEN_ENV, MERKLE_ROUTE, READ_TOKEN_ENV
from agentbus.enterprise.db import SERVICE_ROLE, migrate, scoped_transaction
from agentbus.repair.integration.testing import disposable_postgres

ROOT = Path(__file__).resolve().parents[1]
TENANT = "checkpoint-benchmark"
WITNESS = "benchmark-witness"
OWNER = "benchmark-owner"
BATCH = 32
POLL_SECONDS = 1
FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def git(*arguments: str) -> str:
    return subprocess.check_output(("git", *arguments), cwd=ROOT, text=True).strip()


def summary(values: list[float]) -> dict:
    if not values:
        return {"count": 0}
    ordered = sorted(values)
    labels = {"p50": 0.50, "p95": 0.95, "p99": 0.99, "max": 1}
    return {
        "count": len(values),
        **{label: round(ordered[math.ceil(len(values) * q) - 1], 3) for label, q in labels.items()},
    }


def _utc() -> datetime:
    return datetime.now(timezone.utc)


def _pem(key) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


def _witness_material(root: Path, tenant: str, witness_id: str) -> None:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Disposable audit witness")])
    now = _utc()
    certificate = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
        .sign(key, hashes.SHA256())
    )
    (root / "tls.pem").write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    (root / "tls.key").write_bytes(_pem(key))
    signing = Ed25519PrivateKey.generate()
    (root / "signing.key").write_bytes(_pem(signing))
    public = signing.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    (root / "registry.json").write_text(json.dumps([{
        "tenant_id": tenant, "witness_id": witness_id, "public_key": base64.b64encode(public).decode("ascii"),
    }]), encoding="ascii")


def _stop(process: subprocess.Popen) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


class Witness:
    def __init__(self, root: Path, service_dsn: str, *, tenant: str = TENANT, witness_id: str = WITNESS,
                 environment: dict[str, str] | None = None):
        self.root = root
        self.tenant = tenant
        self.witness_id = witness_id
        _witness_material(root, tenant, witness_id)
        self.registry = load_witness_registry(root / "registry.json")
        self.archive = root / "archive"
        self.archive.mkdir()
        self.ledger = root / "witness.sqlite"
        self.process: subprocess.Popen | None = None
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            self.port = listener.getsockname()[1]
        self.origin = f"https://127.0.0.1:{self.port}"
        self.witness_env = {
            **(os.environ if environment is None else environment),
            APPEND_TOKEN_ENV: token_urlsafe(32),
            READ_TOKEN_ENV: token_urlsafe(32),
        }
        self.env = {**self.witness_env, "SYNDRA_ENTERPRISE_DSN": service_dsn}
        self.common = ["--tenant", tenant, "--witness-id", witness_id, "--registry", str(root / "registry.json")]
        self.client = httpx.Client(
            verify=ssl.create_default_context(cafile=str(root / "tls.pem")), trust_env=False,
            timeout=1.5, headers={"Authorization": "Bearer " + self.env[READ_TOKEN_ENV]},
        )

    def start(self) -> datetime:
        with (self.root / "witness.log").open("ab") as log:
            self.process = subprocess.Popen(
                [sys.executable, "-m", "agentbus.enterprise.audit_witness_remote", "serve", *self.common,
                 "--port", str(self.port), "--ledger", str(self.ledger), "--private-key", str(self.root / "signing.key"),
                 "--certificate", str(self.root / "tls.pem"), "--tls-key", str(self.root / "tls.key")],
                cwd=ROOT, env=self.witness_env, stdout=log, stderr=log, creationflags=FLAGS,
            )
        deadline = time.monotonic() + 10
        while self.process.poll() is None and time.monotonic() < deadline:
            try:
                response = self.client.get(self.origin + MERKLE_ROUTE + "/head")
                if response.status_code in {200, 404}:
                    return _utc()
            except httpx.TransportError:
                pass
            time.sleep(0.05)
        raise RuntimeError("The disposable HTTPS witness did not become ready")

    def stop(self) -> None:
        if self.process is not None:
            _stop(self.process)
            self.process = None

    def close(self) -> None:
        try:
            self.stop()
        finally:
            self.client.close()

    @contextmanager
    def worker(self):
        with (self.root / "worker.log").open("wb") as out, (self.root / "worker-errors.log").open("wb") as err:
            process = subprocess.Popen(
                [sys.executable, "-m", "agentbus.enterprise.audit_merkle_worker", "run", *self.common,
                 "--origin", self.origin, "--ca-file", str(self.root / "tls.pem"), "--archive", str(self.archive),
                 "--batch-size", str(BATCH), "--interval", str(POLL_SECONDS)],
                cwd=ROOT, env=self.env, stdout=out, stderr=err, creationflags=FLAGS,
            )
            try:
                yield process
            finally:
                _stop(process)

    def head(self) -> AuditTreeReceipt:
        response = self.client.get(self.origin + MERKLE_ROUTE + "/head")
        response.raise_for_status()
        receipt = AuditTreeReceipt.model_validate_json(response.content)
        if receipt.tenant_id != self.tenant or not verify_tree_receipt(receipt, self.registry, stream=self.witness_id):
            raise RuntimeError("Witness head failed independent verification")
        return receipt


def _create_fixture(dsn: str) -> tuple[str, int]:
    password = token_urlsafe(32)
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as admin:
        admin.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(sql.Identifier(SERVICE_ROLE), sql.Literal(password)))
    migrate(dsn)
    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as admin:
        bootstrap(admin, TENANT, TENANT, OWNER, None)
        with scoped_transaction(admin, TENANT) as conn:
            conn.execute(
                """
                CREATE TABLE audit_benchmark_operations (
                    tenant_id text NOT NULL, operation integer NOT NULL, content_hash text NOT NULL,
                    PRIMARY KEY (tenant_id,operation)
                )
                """
            )
            conn.execute("SELECT apply_tenant_rls('audit_benchmark_operations'::regclass)")
            conn.execute("GRANT SELECT,INSERT ON audit_benchmark_operations TO syndra_enterprise_service")
            seed_size = conn.execute("SELECT audit_sequence FROM organizations WHERE id = %s", (TENANT,)).fetchone()["audit_sequence"]
    return make_conninfo(dsn, user=SERVICE_ROLE, password=password, passfile=""), seed_size


def _fixture_size(admin) -> dict:
    values = admin.execute(
        """
        SELECT pg_database_size(current_database()) AS database_bytes,pg_current_wal_insert_lsn()::text AS wal
        """
    ).fetchone()
    values["relation_bytes"] = {
        row["name"]: row["bytes"] for row in admin.execute(
            """
            SELECT c.relname AS name,pg_total_relation_size(c.oid) AS bytes
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'syndra_enterprise' AND c.relkind = 'r'
              AND (c.relname IN ('audit_events','organizations','audit_benchmark_operations')
                   OR c.relname LIKE 'audit_merkle_%')
            ORDER BY c.relname
            """
        )
    }
    return values


def _size_growth(admin, before: dict, after: dict) -> dict:
    bytes_written = admin.execute(
        "SELECT pg_wal_lsn_diff(%s::pg_lsn,%s::pg_lsn)::bigint AS bytes", (after["wal"], before["wal"]),
    ).fetchone()["bytes"]
    return {
        "wal_insert_bytes": bytes_written,
        "database_bytes": after["database_bytes"] - before["database_bytes"],
        "relation_bytes": {name: size - before["relation_bytes"][name] for name, size in after["relation_bytes"].items()},
    }


def _sleep_until(instant: float) -> None:
    time.sleep(max(0, instant - time.perf_counter()))


def _fault(witness: Witness, start: float, duration: float) -> dict:
    _sleep_until(start + duration * 0.25)
    witness.stop()
    down = _utc()
    _sleep_until(start + duration * 0.75)
    launch = _utc()
    available = witness.start()
    return {"down": down, "launch": launch, "ready": available}


def _append_stream(service, start: float, count: int, rate: int) -> dict:
    append_ms, transaction_ms, arrival_ms, commits = [], [], [], []
    for index in range(1, count + 1):
        slot = start + (index - 1) / rate
        _sleep_until(slot)
        began = time.perf_counter()
        arrival_ms.append((began - slot) * 1000)
        digest = sha256(f"deterministic-audit-operation-{index}".encode("ascii")).hexdigest()
        with scoped_transaction(service, TENANT) as conn:
            conn.execute("INSERT INTO audit_benchmark_operations VALUES (%s,%s,%s)", (TENANT, index, digest))
            append_started = time.perf_counter()
            append_event(conn, TENANT, OWNER, "benchmark.operation_committed", f"op-{index}", {"content_hash": digest})
            append_ms.append((time.perf_counter() - append_started) * 1000)
        commits.append(_utc())
        transaction_ms.append((time.perf_counter() - began) * 1000)
    return {
        "offered": count, "committed": len(commits), "phase_elapsed_s": round(time.perf_counter() - start, 4),
        "v1_append_call_ms": summary(append_ms), "operation_commit_ms": summary(transaction_ms),
        "arrival_late_ms": summary(arrival_ms), "commit_clock": commits,
    }


def _wait_for_size(service, worker: subprocess.Popen, target: int) -> None:
    deadline = time.monotonic() + 12
    while worker.poll() is None and time.monotonic() < deadline:
        with scoped_transaction(service, TENANT) as conn:
            if status(conn, TENANT)["published_size"] == target:
                return
        time.sleep(0.05)
    raise RuntimeError("Checkpoint worker did not publish the complete workload")


def _archive_bytes(witness: Witness) -> int:
    return sum(path.stat().st_size for path in witness.archive.glob("*.json"))


def _validate_source(service, seed: int, count: int) -> None:
    with scoped_transaction(service, TENANT) as conn:
        rows = conn.execute("SELECT * FROM audit_events ORDER BY sequence").fetchall()
        operations = conn.execute("SELECT operation,content_hash FROM audit_benchmark_operations ORDER BY operation").fetchall()
    if len(rows) != seed + count or not verify_events(rows, after=0, previous_digest="") or len(operations) != count:
        raise RuntimeError("Committed work or its required audit chain is incomplete")
    for operation, event in zip(operations, rows[seed:], strict=True):
        if (event["target_id"], event["details"]["content_hash"]) != (
            f"op-{operation['operation']}", operation["content_hash"],
        ):
            raise RuntimeError("A committed operation did not match its mandatory audit event")


def _publication_results(
    service, witness: Witness, seed: int, commits: list[datetime], fault: dict, archive_before: int, witness_before: int,
) -> dict:
    with scoped_transaction(service, TENANT) as conn:
        batches = conn.execute(
            """
            SELECT tree_size,previous_size,archive_digest,published_at FROM audit_merkle_publications
            WHERE tenant_id = %s AND tree_size > %s ORDER BY tree_size
            """,
            (TENANT, seed),
        ).fetchall()
    archive = LocalAuditArchive(witness.archive)
    all_lags, healthy_lags, disrupted_lags = [], [], []
    previous = seed
    first_recovered = None
    recovered_target = seed + sum(committed < fault["ready"] for committed in commits)
    cleared = None
    last_receipt = None
    for batch in batches:
        through, floor = batch["tree_size"], batch["previous_size"]
        digest, published = batch["archive_digest"], batch["published_at"]
        if floor != previous:
            raise RuntimeError("Published prefixes contain a gap")
        manifest = verify_archive(archive.read(digest), digest, witness.registry, tenant=TENANT, stream=WITNESS)
        last_receipt = AuditTreeReceipt.model_validate(manifest["receipt"])
        if (last_receipt.tree_size, manifest["proposal"]["previous_size"], len(manifest["events"])) != (
            through, floor, through - floor,
        ) or not 1 <= through - floor <= BATCH:
            raise RuntimeError("Archived checkpoint window size is invalid")
        for committed in commits[floor - seed:through - seed]:
            elapsed = (published - committed).total_seconds() * 1000
            all_lags.append(elapsed)
            bucket = disrupted_lags if committed < fault["ready"] and published >= fault["down"] else healthy_lags
            bucket.append(elapsed)
        previous = through
        if published >= fault["launch"] and first_recovered is None:
            first_recovered = published
        if through >= recovered_target and cleared is None:
            cleared = published
    if (previous != seed + len(commits) or witness.head() != last_receipt or first_recovered is None
            or cleared is None or not disrupted_lags):
        raise RuntimeError("Witness interruption and exact archive recovery were not established")
    outages = sum("checkpoint_unavailable" in line for line in (witness.root / "worker-errors.log").read_text().splitlines())
    if not outages:
        raise RuntimeError("The checkpoint worker did not observe the planned witness outage")
    archive_growth = _archive_bytes(witness) - archive_before
    return {
        "publications": len(batches),
        "independently_verified_archive_events": len(all_lags),
        "checkpoint_size_events": summary([batch["tree_size"] - batch["previous_size"] for batch in batches]),
        "publication_lag_all_ms": summary(all_lags), "publication_lag_healthy_ms": summary(healthy_lags),
        "publication_lag_interruption_ms": summary(disrupted_lags),
        "archive_growth_bytes": archive_growth, "archive_bytes_per_event": round(archive_growth / len(commits), 2),
        "witness_local_database_bytes": witness.ledger.stat().st_size,
        "witness_local_database_growth_bytes": witness.ledger.stat().st_size - witness_before,
        "outage": {
            "seconds_until_https_ready": round((fault["ready"] - fault["down"]).total_seconds(), 3),
            "restart_launch_to_first_publication_ms": round((first_recovered - fault["launch"]).total_seconds() * 1000, 3),
            "restart_launch_to_clear_ready_backlog_ms": round((cleared - fault["launch"]).total_seconds() * 1000, 3),
            "events_committed_while_https_unavailable": sum(fault["down"] <= value < fault["ready"] for value in commits),
            "observed_checkpoint_unavailable_retries": outages,
        },
    }


def run_arm(root: Path, *, enabled: bool, count: int, rate: int) -> dict:
    root.mkdir()
    with ExitStack() as scope:
        admin_dsn, _ = scope.enter_context(disposable_postgres(root))
        service_dsn, seed = _create_fixture(admin_dsn)
        admin = scope.enter_context(psycopg.connect(admin_dsn, autocommit=True, row_factory=dict_row))
        service = scope.enter_context(psycopg.connect(service_dsn, autocommit=True, row_factory=dict_row))
        snapshot = admin.execute(
            """
            SELECT current_setting('server_version') AS postgres,
                   current_setting('synchronous_commit') AS synchronous_commit,
                   current_setting('fsync') AS fsync
            """
        ).fetchone()
        witness = None
        if enabled:
            witness = Witness(root, service_dsn)
            scope.callback(witness.close)
            with scoped_transaction(service, TENANT) as conn:
                enroll(conn, TENANT, WITNESS, witness.registry)
            witness.start()
            worker = scope.enter_context(witness.worker())
            _wait_for_size(service, worker, seed)
            archive_before = _archive_bytes(witness)
            witness_before = witness.ledger.stat().st_size

        admin.execute("CHECKPOINT")
        before = _fixture_size(admin)
        started_at = time.perf_counter() + 0.15
        if enabled:
            with ThreadPoolExecutor(max_workers=1) as faults:
                interruption = faults.submit(_fault, witness, started_at, count / rate)
                result = _append_stream(service, started_at, count, rate)
                fault = interruption.result(timeout=12)
            _wait_for_size(service, worker, seed + count)
        else:
            result = _append_stream(service, started_at, count, rate)
        growth = _size_growth(admin, before, _fixture_size(admin))
        _validate_source(service, seed, count)
        commits = result.pop("commit_clock")
        checkpoint = None
        if enabled:
            checkpoint = _publication_results(service, witness, seed, commits, fault, archive_before, witness_before)
        return {"worker_enabled": enabled, **snapshot, **result, **growth, "checkpoint": checkpoint}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--application", required=True, help="Commit whose agentbus source is under test")
    parser.add_argument("--events", type=int, default=192)
    parser.add_argument("--rate", type=int, default=24)
    parser.add_argument("--order", choices=("off-first", "on-first"), default="off-first")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not 48 <= args.events <= 4096 or not 4 <= args.rate <= 50 or args.events / args.rate < 6:
        parser.error("Use 48 to 4096 events, 4 to 50 events per second and at least six seconds per arm")
    application = git("rev-parse", "--verify", args.application + "^{commit}")
    if subprocess.run(("git", "diff", "--quiet", application, "--", "agentbus"), cwd=ROOT).returncode:
        parser.error("The provided application revision differs from this checkout's application source")
    modes = (False, True) if args.order == "off-first" else (True, False)
    with TemporaryDirectory(prefix="syndra-audit-variant-") as path:
        arms = [
            run_arm(Path(path) / ("checkpoint-on" if enabled else "checkpoint-off"),
                    enabled=enabled, count=args.events, rate=args.rate)
            for enabled in modes
        ]
    result = {
        "format": 1, "application_commit": application, "harness_commit": git("rev-parse", "HEAD"),
        "profile": {
            "requested_events_per_arm": args.events, "arrival_events_per_second": args.rate,
            "checkpoint_batch_limit": BATCH, "worker_poll_seconds": POLL_SECONDS, "writers_per_arm": 1,
            "worker_enabled_plan": "Stop witness at 25%; restart same TLS process and ledger at 75%",
            "scope": "Native fixture with one synthetic mutation and its mandatory v1 event in each transaction",
        },
        "host": {"os": platform.platform(), "python": platform.python_version(), "logical_cpus": os.cpu_count()},
        "arms": arms,
    }
    args.output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
