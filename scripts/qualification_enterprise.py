"""Candidate-bound, single-host Enterprise trials. See docs/qualification/enterprise-lab.md."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import platform
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from scripts.enterprise_ha_load_summary import _observed, summarise
from scripts.enterprise_workflow_snapshot import local_snapshot, retain_trial

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "deploy/compose"
LOCK = ROOT / "scripts/qualification_enterprise.lock"
IMAGES = {
    "postgres:17.9-bookworm": "47f917f7409eacd22fc5dfb1dee634e1b55cf0c01d1a7eb701be2227a03e0641",
    "otel/opentelemetry-collector:0.133.0": "01268c1bf7f561f1df20a0ea2875db8cb388508f1845a96c8e9ff83efe970a80",
    "quay.io/coreos/etcd:v3.6.6": "ea8a4698f22200bf0322fd8ed6e0b106a3107db649bd61f654e1a9fc14d9a17e",
    "python:3.12-slim-bookworm": "44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64",
    "node:22-alpine": "2dcba0c1231f6aeb65339ab6c76a46f4c1e5f697de5a48243abdcbf50edbc498",
    "nginx:1.28-alpine": "a8b39bd9cf0f83869a2162827a0caf6137ddf759d50a171451b335cecc87d236",
}


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def cmd(*args, env=None, timeout=60):
    # Never print interpolated Compose output, bearer responses, or subprocess exceptions.
    result = subprocess.run(
        args, cwd=ROOT, env=env, timeout=timeout, capture_output=True, check=True
    )
    return result.stdout.decode("utf-8").strip()


def environment():
    return {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(
            ("SYNDRA_", "AGENTBUS_", "COMPOSE_", "DOCKER_HOST", "OTEL_")
        )
    }


def preflight(candidate):
    if (
        not re.fullmatch("[a-f0-9]{40}", candidate)
        or cmd("git", "rev-parse", "HEAD") != candidate
    ):
        raise ValueError("candidate mismatch")
    if cmd("git", "status", "--porcelain"):
        raise ValueError("dirty source")
    if (COMPOSE / ".env").exists() or os.getenv("DOCKER_HOST"):
        raise ValueError("use isolated Compose checkout and local context")
    context = cmd("docker", "context", "show")
    endpoint = cmd(
        "docker",
        "context",
        "inspect",
        context,
        "--format",
        '{{ (index .Endpoints "docker").Host }}',
    )
    if not endpoint.startswith(("npipe:////./pipe/", "unix:///")):
        raise ValueError("local Docker required")
    if cmd("docker", "ps", "-q"):
        raise ValueError("other containers running")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 17980))
    disk = shutil.disk_usage(ROOT).free
    cpu, ram, version = cmd(
        "docker", "info", "--format", "{{.NCPU}} {{.MemTotal}} {{.ServerVersion}}"
    ).split()
    if disk < 10 * 2**30 or int(cpu) < 8 or int(ram) < 7 * 2**30:
        raise ValueError("insufficient resources")
    for image, digest in IMAGES.items():
        observed = json.loads(
            cmd(
                "docker", "image", "inspect", image, "--format", "{{json .RepoDigests}}"
            )
        )
        if not any(item.endswith("@sha256:" + digest) for item in observed):
            raise ValueError("image digest mismatch")
    return {
        "docker": version,
        "compose": cmd("docker", "compose", "version", "--short"),
        "host": platform.system(),
        "python": platform.python_version(),
        "cpu": int(cpu),
        "ram": int(ram),
        "free_bytes": disk,
        "base_images": IMAGES,
        "constraints_sha256": sha(LOCK),
        "tree": cmd("git", "rev-parse", "HEAD^{tree}"),
        "topology": "one Docker host, two APIs, two workers",
    }


def build(candidate, out, inputs):
    tags = {}
    with tempfile.TemporaryDirectory(dir=out) as temp:
        root = Path(temp)
        tar = subprocess.check_output(
            (
                "git",
                "archive",
                candidate,
                "agentbus",
                "syndra",
                "pyproject.toml",
                "README.md",
                "LICENSE",
                "MANIFEST.in",
                "studio",
                "extensions/vscode/src/generated/protocol.ts",
                "deploy/compose",
            ),
            cwd=ROOT,
        )
        with tarfile.open(fileobj=io.BytesIO(tar)) as archive:
            archive.extractall(root, filter="data")
        shutil.copyfile(LOCK, root / "qualification.lock")
        for role in ("service", "studio"):
            file = root / "deploy/compose" / (role + ".Dockerfile")
            recipe = file.read_text(encoding="utf-8")
            for image, digest in IMAGES.items():
                recipe = recipe.replace(
                    "FROM " + image, "FROM " + image.split(":")[0] + "@sha256:" + digest
                )
            if role == "service":
                ignore = Path(str(file) + ".dockerignore")
                with ignore.open("a") as stream:
                    stream.write("\n!qualification.lock\n")
                recipe = recipe.replace(
                    "WORKDIR /app",
                    "WORKDIR /app\nCOPY qualification.lock ./\n"
                    "RUN python -m pip install --no-cache-dir -r qualification.lock",
                )
                recipe = recipe[
                    : recipe.index("RUN python -m pip install --no-cache-dir --upgrade")
                ] + (
                    "RUN python -m pip install --no-index --no-build-isolation --no-deps . "
                    "&& python -m pip check && groupadd"
                    + recipe.split("&& groupadd")[1]
                )
            file.write_text(recipe, encoding="utf-8", newline="\n")
            tag = f"syndra-lab-{role}:{candidate}"
            cmd(
                "docker",
                "build",
                "--quiet",
                "--label",
                "org.opencontainers.image.revision=" + candidate,
                "-t",
                tag,
                "-f",
                str(file),
                str(root),
                timeout=600,
            )
            tags[role] = tag
            inputs[role] = {
                "id": cmd("docker", "image", "inspect", tag, "--format", "{{.Id}}"),
                "revision": candidate,
                "dockerfile_sha256": sha(file),
            }
    return tags


@contextmanager
def isolated():
    # The original harness names this file explicitly. Credentials live in the
    # private environment of this disposable project only.
    path = COMPOSE / ".env"
    with path.open("xb"):
        identity = path.stat()
    try:
        yield {
            **environment(),
            **{
                key: secrets.token_urlsafe(32)
                for key in (
                    "SYNDRA_DB_ADMIN_PASSWORD",
                    "SYNDRA_DB_SERVICE_PASSWORD",
                    "SYNDRA_IDENTITY_PASSWORD",
                )
            },
        }
    finally:
        if identity.st_ino == path.stat().st_ino and not path.stat().st_size:
            path.unlink()


def plan(stage):
    result = json.loads((COMPOSE / "ha-degradation-plan.json").read_bytes())
    chosen = (
        {"healthy-fixed", "slow-stream-fixed", "closed-fixed"}
        if stage == "short"
        else {"sustained-fixed-degraded"}
    )
    result["trials"] = [t for t in result["trials"] if t["name"] in chosen]
    if stage == "sustained":
        result["trials"][0]["seconds"] = 600
    return result


def local(out, candidate, env, tags, inputs, number):
    project = "syndra-enterprise-load-" + secrets.token_hex(4)
    overrides = [
        str(COMPOSE / name)
        for name in (
            "architecture-load.override.yaml",
            "admission.override.yaml",
            "workflow-wake.override.yaml",
        )
    ]
    # Leave any networks from earlier local trials untouched. This private
    # subnet is distinct from both the legacy and synchronous fixtures.
    catalog = out / f"local-{number}-connectors.json"
    catalog.write_bytes((COMPOSE / "mixed-load-connectors.json").read_bytes().replace(
        b"172.30.236.", b"172.30.238."
    ))
    network = out / f"local-{number}-network.yaml"
    network.write_text(
        "services:\n  api:\n    volumes:\n      - "
        + json.dumps(catalog.as_posix() + ":/fixtures/mixed-load-connectors.json:ro")
        + "\n  load-east:\n    networks:\n      load-peer:\n        ipv4_address: 172.30.238.11"
        + "\n  load-west:\n    networks:\n      load-peer:\n        ipv4_address: 172.30.238.12"
        + "\nnetworks:\n  load-peer:\n    ipam:\n      config: !override\n        - subnet: 172.30.238.0/24\n",
        encoding="utf-8",
    )
    overrides.append(str(network))
    inputs[f"local_{number}"] = {"network_sha256": sha(network), "catalog_sha256": sha(catalog)}
    local_env = {
        **env,
        "SYNDRA_ENTERPRISE_LOAD_PROJECT": project,
        "SYNDRA_STUDIO_PORT": "17980",
        "SYNDRA_ENTERPRISE_LOAD_OVERRIDES": json.dumps(overrides),
        "SYNDRA_ARCHITECTURE_SERVICE": tags["service"],
        "SYNDRA_ARCHITECTURE_PEER": tags["service"],
        "SYNDRA_ARCHITECTURE_STUDIO": tags["studio"],
        "SYNDRA_ENTERPRISE_ADMISSION": "fixed",
    }
    compose = ["docker", "compose", "-p", project, "--env-file", str(COMPOSE / ".env")]
    for file in (
        COMPOSE / "compose.yaml",
        COMPOSE / "mixed-load.override.yaml",
        *overrides,
    ):
        compose.extend(["-f", str(file)])
    compose.extend(["--profile", "telemetry"])
    trial = {
        "name": f"local-mixed-{number}",
        "seconds": 120,
        "rate": 40,
        "delay_ms": 0,
        "stream_ms": 0,
        "interrupt_at": None,
    }
    file = out / (trial["name"] + ".json")

    def owned(*args):
        return cmd(*compose, *args, env=local_env, timeout=100)

    verified = False
    try:
        cmd(
            *compose,
            "up",
            "--no-build",
            "--wait",
            "-d",
            "--scale",
            "api=2",
            "--scale",
            "worker=2",
            "migrate",
            "api",
            "studio",
            "worker",
            "telemetry",
            env=local_env,
            timeout=180,
        )
        with retain_trial(
            file, project, "syndra",
            stop=lambda: owned("stop", "studio", "api", "worker"),
            query=lambda: local_snapshot(owned),
        ):
            cmd(
                sys.executable,
                "-m",
                "scripts.enterprise_mixed_load",
                "--clients",
                "100",
                "--seconds",
                "120",
                "--arrival-rate",
                "40",
                "--warmup-seconds",
                "20",
                "--output",
                str(file),
                env=local_env,
                timeout=380,
            )
        verified = True
    finally:
        if verified:
            owned("down", "--volumes")
        else:
            owned("stop")
    raw = json.loads(file.read_bytes())
    settings = plan("short")
    settings["warmup_seconds"] = 20
    profile = {
        "source": candidate,
        "application": candidate,
        "images": {"api": inputs["service"]},
    }
    # Share the exact offered/outcome, segment, warmup and deadline checks.
    observed = _observed(
        dict(
            raw,
            config=trial,
            timing=None,
            lock_waits=None,
            primary="local",
            synchronous_standby=None,
        ),
        trial,
        settings,
        profile,
    )
    return evaluate(observed, trial, file, local_run=True)


def evaluate(row, trial, file, *, local_run=False):
    counts = row["accounting"]
    reasons = []
    if any(counts[k] for k in ("unresolved_effect", "driver_miss", "other_failure")):
        reasons.append("unresolved effects, driver misses or other failures")
    if (
        not row["segments"]
        or not counts["timely_correct"]
        or not row["success_latency"]["samples"]
    ):
        reasons.append("missing completed workload")
    if "offer_seconds" in row and not row["offer_seconds"]:
        reasons.append("missing offer observations")
    if row["sampling_errors"] or row["resources"]["final_ready_jobs"] != 0:
        reasons.append("incomplete resources or backlog")
    if row["engineering_objective"]["met"] is False:
        reasons.append("historical engineering objective")
    if local_run and (
        row["timely_correct_per_planned_second"] < 37.30
        or (row["success_latency"]["percentiles_ms"] or {}).get("p99", float("inf"))
        > 4630
    ):
        reasons.append("local goodput or latency")
    if not local_run and trial["rate"]:
        controls = row["control_observations"]
        for key in ("revoke", "revoke_preissued", "cancel", "lockdown"):
            observation = controls.get(key, {})
            if (
                observation.get("authorization", {}).get("state") != "denied"
                or not row["control_timings"]
                .get(key, {})
                .get("observed_committed_audit_event")
                or (
                    key in {"cancel", "lockdown"}
                    and observation.get("effect", {}).get("state")
                    != "no_dispatch_or_effect"
                )
            ):
                reasons.append("incomplete or failed control " + key)
    if trial["stream_ms"] and row["timely_fraction"] < 0.90:
        reasons.append("slow-stream timely fraction")
    if trial["seconds"] == 600:
        events = row["network_events"]
        for peer in ("api-replica", "worker"):
            if [e["event"] for e in events if e.get("peer") == peer] != [
                "stopped",
                "started",
            ]:
                reasons.append("missing recovery " + peer)
        if sum(e["event"] == "renewed_credentials" for e in events) < 2:
            reasons.append("missing credential renewals")
        if (row["resources"]["checkpointer"]["delta"] or {}).get("num_timed", 0) < 2:
            reasons.append("insufficient checkpoints")
        if (row.get("timed_checkpoints") or {}).get("inside", 0) < 2:
            reasons.append("v2 requires two timed checkpoint starts inside measurement")
        if row["timely_fraction"] < 0.99:
            reasons.append("sustained deadline")
    return {
        "name": trial["name"],
        "status": "FAIL" if reasons else "PASS",
        "reasons": reasons,
        "durability": "local" if local_run else "remote_apply",
        "report_sha256": sha(file),
        "timed_checkpoints": row.get("timed_checkpoints"),
        **{
            k: row[k]
            for k in (
                "accounting",
                "journey_accounting",
                "successful_journeys_per_second",
                "timely_fraction",
                "timely_correct_per_planned_second",
                "success_latency",
                "refusal_latency",
                "resources",
                "network_events",
                "segments",
            )
        },
    }


def run(stage, candidate, out, report):
    inputs = report["inputs"]
    tags = build(candidate, out, inputs)
    with isolated() as env:
        env["SYNDRA_QUALIFICATION_DIAGNOSTICS"] = "1"
        if stage == "short":
            for n in (1, 2):
                print("Starting local mixed", n, flush=True)
                report["trials"].append(local(out, candidate, env, tags, inputs, n))
        else:
            env["SYNDRA_QUALIFICATION_WORKER_SOAK"] = "1"
        specification = plan(stage)
        frozen = out / "plan.json"
        frozen.write_text(json.dumps(specification, indent=2), encoding="utf-8")
        destination = out / "synchronous"
        print("Starting synchronous", stage, flush=True)
        cmd(
            sys.executable,
            "-m",
            "scripts.enterprise_ha_load",
            "--plan",
            str(frozen),
            "--application",
            candidate,
            "--service-image",
            tags["service"],
            "--peer-image",
            tags["service"],
            "--studio-image",
            tags["studio"],
            "--output",
            str(destination),
            env=env,
            timeout=1800,
        )
        result = summarise(destination)
        profile = result["profile"]
        if (
            not result["complete"]
            or result["plan"] != specification
            or profile["source"] != candidate
            or profile["application"] != candidate
            or profile["images"]["api"]["id"] != inputs["service"]["id"]
            or profile["images"]["studio"]["id"] != inputs["studio"]["id"]
        ):
            raise ValueError("incomplete or wrong candidate")
        for row in result["trials"]:
            trial = row["trial"]
            report["trials"].append(
                evaluate(row, trial, destination / (trial["name"] + ".json"))
            )
    if (
        cmd("docker", "ps", "-q")
        or cmd("git", "rev-parse", "HEAD") != candidate
        or cmd("git", "status", "--porcelain")
    ):
        raise ValueError("cleanup or candidate changed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--stage", choices=("preflight", "short", "sustained"), required=True
    )
    args = parser.parse_args()
    start = time.monotonic()
    path = args.output.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    report = {
        "status": "BLOCKED",
        "candidate": args.candidate,
        "stage": args.stage,
        "trials": [],
        "reasons": [],
        "inputs": {},
    }
    with path.open("x", encoding="utf-8") as file:
        json.dump(report, file)
    try:
        report["inputs"] = preflight(args.candidate)
        report["status"] = "FAIL"
        if args.stage != "preflight":
            run(args.stage, args.candidate, path.parent, report)
        if (
            len(report["trials"])
            != {"short": 5, "sustained": 1, "preflight": 0}[args.stage]
        ):
            report["reasons"].append("trial count")
        if any(t["status"] != "PASS" for t in report["trials"]):
            report["reasons"].append("trial gates")
        if not report["reasons"]:
            report["status"] = "PASS"
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        RuntimeError,
        subprocess.SubprocessError,
    ) as error:
        report["reasons"].append(type(error).__name__)
        if isinstance(error, subprocess.CalledProcessError):
            report["reasons"].append(
                Path(error.cmd[0]).name + " exit " + str(error.returncode)
            )
    finally:
        report["duration_seconds"] = round(time.monotonic() - start, 3)
        path.write_text(
            json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    print(report["status"], report["reasons"])
    return 0 if report["status"] == "PASS" else 2


if __name__ == "__main__":
    raise SystemExit(main())
