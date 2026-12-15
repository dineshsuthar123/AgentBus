"""Disposable three-voter lab. Never targets an existing deployment."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import time
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

import psycopg

from scripts.enterprise_patroni_acceptance import NODES, Laboratory, wait_for

from .evidence import require
from .external import append, canonical, digest

VOTERS = ("etcd", "etcd2", "etcd3")
FAULTS = ("quorum", "partition", "pause")


def overlay():
    peers = ",".join(f"{name}=http://{name}:2380" for name in VOTERS)
    services = {}
    for name in VOTERS:
        entry = {
            "command": [
                f"--name={name}",
                "--data-dir=/etcd-data",
                "--listen-client-urls=http://0.0.0.0:2379",
                f"--advertise-client-urls=http://{name}:2379",
                "--listen-peer-urls=http://0.0.0.0:2380",
                f"--initial-advertise-peer-urls=http://{name}:2380",
                f"--initial-cluster={peers}",
            ]
        }
        if name != "etcd":
            entry.update(
                image="quay.io/coreos/etcd:v3.6.6",
                entrypoint=["/usr/local/bin/etcd"],
                networks={"dcs": {}},
                mem_limit="256m",
                cpus=0.5,
                volumes=[f"{name}:/etcd-data"],
            )
        services[name] = entry
    return {"services": services, "volumes": {k: {} for k in VOTERS[1:]}}


def owned(lab, member):
    require(
        member in (*VOTERS, *NODES)
        and re.fullmatch(r"syndra-patroni-qualification-[0-9a-f]{12}", lab.project),
        "Unknown lab member",
    )
    cid = lab.command("ps", "-q", member)
    require(re.fullmatch(r"[a-f0-9]{64}", cid), "Missing member")
    label = lab.command(
        "inspect",
        cid,
        "--format",
        '{{ index .Config.Labels "com.docker.compose.project" }} {{ index .Config.Labels "com.docker.compose.service" }}',
        docker=True,
    )
    require(label == f"{lab.project} {member}", "Wrong project or member")
    return cid


def inject(lab, fault, primary, cleanup):
    require(fault in FAULTS and primary in NODES, "Unsupported failure")
    members = VOTERS[1:] if fault == "quorum" else (primary,)
    for member in members:
        cid = owned(lab, member)
        if fault == "partition":
            net = lab.project + "_dcs"
            lab.command("network", "disconnect", net, cid, docker=True)
            cleanup.callback(lab.command, "network", "connect", net, cid, docker=True)
        else:
            lab.command("pause", cid, docker=True)
            cleanup.callback(lab.command, "unpause", cid, docker=True)


def voter_status(lab):
    data = lab.command(
        "exec",
        "-T",
        "etcd",
        "etcdctl",
        "--endpoints=http://127.0.0.1:2379",
        "endpoint",
        "status",
        "--write-out=json",
        timeout=8,
    )
    status = json.loads(data)[0]["Status"]
    require(status.get("header", {}).get("member_id"), "Missing DCS member")
    return status.get("leader", 0)


REPLICA = {"replica": True, "ro": "on"}
PRIMARY = {"replica": False, "ro": "off"}


def sql_state(lab, node):
    try:
        with lab.connect(node=node) as db:
            row = db.execute(
                "SELECT pg_is_in_recovery() AS replica, "
                "current_setting('transaction_read_only') AS ro"
            ).fetchone()
            require(
                row["ro"] in {"on", "off"} and type(row["replica"]) is bool,
                "Invalid SQL state",
            )
            return row
    except psycopg.OperationalError:
        return None


def exercise(lab, fault, log):
    primary, standby = lab.wait_synced(all_followers=True, seconds=50)
    election = lab.election()
    require(voter_status(lab), "DCS has no leader")
    voters = json.loads(
        lab.command(
            "exec",
            "-T",
            "etcd",
            "etcdctl",
            "--endpoints=http://127.0.0.1:2379",
            "member",
            "list",
            "--write-out=json",
            timeout=8,
        )
    )["members"]
    require(
        sorted(v["name"] for v in voters) == sorted(VOTERS)
        and not any(v.get("isLearner") for v in voters),
        "Wrong DCS voting membership",
    )
    with lab.connect(node=primary) as db:
        db.execute("SET statement_timeout = '6s'")
        db.execute("CREATE TABLE IF NOT EXISTS drill_marker (id text PRIMARY KEY)")
        db.execute("INSERT INTO drill_marker VALUES (%s)", (fault,))
    log("acknowledged", fault=fault, election=election)
    with ExitStack() as cleanup:
        inject(lab, fault, primary, cleanup)
        log("injected", fault=fault)
        if fault == "quorum":
            # The disposable profile sets TTL 20s, retry_timeout 5s. Check
            # leader state explicitly. Connection refusal alone is ambiguous.
            time.sleep(27)
            leader = voter_status(lab)
            states = {node: sql_state(lab, node) for node in NODES}
            log("isolated", voter_leader=leader, sql=states)
            require(
                not leader and all(state == REPLICA for state in states.values()),
                "Unsafe or inconclusive quorum response",
            )
        else:
            new = wait_for(
                lambda: lab.election()["leader"] == standby,
                "eligible synchronous leader",
                seconds=50,
            )
            require(
                new and lab.election()["leader_lease"] != election["leader_lease"],
                "No new lease",
            )
            lab.wait_primary(standby)
            old = sql_state(lab, primary)
            promoted = sql_state(lab, standby)
            log("promoted", election=lab.election(), old=old, promoted=promoted)
            require(
                promoted == PRIMARY and (old is None or old == REPLICA),
                "Unexpected SQL roles at promotion",
            )
    old = sql_state(lab, primary)
    log("reconnected", fault=fault, old=old, standby=sql_state(lab, standby))
    if fault != "quorum":
        require(old is None or old == REPLICA, "Unexpected SQL role on reconnection")
    current, _ = lab.wait_synced(all_followers=True, seconds=55)
    states = {node: sql_state(lab, node) for node in NODES}
    log("recovered", election=lab.election(), sql=states)
    require(
        states == {n: PRIMARY if n == current else REPLICA for n in NODES},
        "Unverified writer set",
    )
    if fault != "quorum":
        require(current == standby and current != primary, "Stale primary")
    for node in NODES:
        with lab.connect(node=node) as db:
            count = db.execute(
                "SELECT count(*) AS n FROM drill_marker WHERE id=%s", (fault,)
            ).fetchone()
            require(count["n"] == 1, "Missing acknowledged marker")
    log("readback", fault=fault, nodes=list(NODES))


def run(folder, faults):
    folder.mkdir(mode=0o700, parents=True)
    started = time.monotonic()
    sequence = 0

    def log(stage, **attrs):
        nonlocal sequence
        sequence += 1
        append(
            folder / f"{sequence:03d}.json",
            canonical(
                {
                    "at": datetime.now(UTC).isoformat(),
                    "seconds": int(time.monotonic() - started),
                    "stage": stage,
                    **attrs,
                }
            ),
        )

    log(
        "local-only",
        plan=faults,
        watchdog="off",
        production="BLOCKED",
        script_sha256=digest(Path(__file__).read_bytes()),
        overlay_sha256=digest(canonical(overlay())),
    )
    with TemporaryDirectory(prefix="syndra-owned-drill-") as temporary:
        config = Path(temporary) / "three.json"
        config.write_bytes(canonical(overlay()))
        lab = Laboratory()
        lab.compose += ("-f", str(config))
        log("project", name=lab.project)
        try:
            lab.command("up", "-d", "--no-build", "--pull", "never", timeout=60)
            for node in NODES:
                lab.refresh_ports(node)
            log("images", ids=sorted(set(lab.command("images", "-q").splitlines())))
            for fault in faults:
                if time.monotonic() - started > 150:
                    raise RuntimeError("Insufficient isolated lab window")
                exercise(lab, fault, log)
        except BaseException as exc:
            log("failed", error=type(exc).__name__)
            raise
        finally:
            lab.shutdown()
            log("shutdown")
    log("complete", production="BLOCKED")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--fault", choices=FAULTS, action="append", required=True)
    parser.add_argument("--owned-disposable-lab", required=True, action="store_true")
    args = parser.parse_args()
    if len(set(args.fault)) != len(args.fault):
        parser.error("Select each fault once")
    try:
        run(args.output, args.fault)
    except (
        RuntimeError,
        ValueError,
        KeyError,
        OSError,
        psycopg.Error,
        subprocess.SubprocessError,
    ) as exc:
        parser.error(
            f"Lab stopped ({type(exc).__name__}). Check owned project cleanup."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
