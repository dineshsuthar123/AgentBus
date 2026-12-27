"""Run the predeclared load trials on a disposable local PostgreSQL/Patroni cluster."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from uuid import uuid4

from psycopg import sql
from psycopg.conninfo import make_conninfo

from agentbus.enterprise.db import migrate
from scripts.enterprise_load_diagnostics import checkpoint_starts, statement_metrics
from scripts.enterprise_mixed_load import latency_summary
from scripts.enterprise_patroni_acceptance import NODES, ROOT, laboratory
from scripts.enterprise_workflow_snapshot import patroni_trial

COMPOSE = ROOT / "deploy/compose"
OVERRIDES = tuple(COMPOSE / name for name in (
    "architecture-load.override.yaml", "admission.override.yaml", "workflow-wake.override.yaml",
    "ha-load.override.yaml",
))
INGRESS = r'''
    map $http_x_syndra_bench_id $load_log {
        default 0;
        "~^[0-9a-f]{32}$" 1;
    }
    log_format isolated_load escape=json '{"id":"$http_x_syndra_bench_id","status":$status,"epoch":"$msec",'
        '"lane":"$syndra_control_request","total_seconds":"$request_time",'
        '"connect_seconds":"$upstream_connect_time","header_seconds":"$upstream_header_time",'
        '"upstream_seconds":"$upstream_response_time"}';
'''


def write_json(path: Path, payload) -> None:
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")


def prepare_inputs(output: Path) -> tuple[Path, Path]:
    source = json.loads((COMPOSE / "mixed-load-connectors.json").read_text(encoding="utf-8"))
    source.extend([{**row, "tenant": "benchmark-gamma"} for row in source if row["tenant"] == "benchmark-beta"])
    for row in source:
        row["endpoint"] = row["endpoint"].replace("172.30.236.", "172.30.237.")
    connector_file = output / "connectors.json"
    write_json(connector_file, source)
    nginx = (COMPOSE / "nginx.conf").read_text(encoding="utf-8")
    # The ID is synthetic and the log deliberately excludes paths, headers, bodies, and client addresses.
    assert nginx.count("    access_log off;") == 1
    rendered = nginx.replace("    access_log off;", INGRESS + "    access_log /dev/stdout isolated_load if=$load_log;")
    nginx_file = output / "nginx.conf"
    nginx_file.write_text(rendered, encoding="utf-8", newline="\n")
    return connector_file, nginx_file


def summarise_timings(ingress: str, api: str, controls: dict, steps=()) -> dict:
    ingress_steps = {}
    request_ids = {request for journey in steps for request in journey}
    if (len(request_ids) != sum(map(len, steps))
            or any(not re.fullmatch(r"[0-9a-f]{32}", request) for request in request_ids)):
        raise ValueError("Invalid or reused synthetic request ID")
    groups: dict = defaultdict(Counter)
    by_id = {phase["request_id"]: phase for phase in controls.values()}
    malformed = 0
    loop_samples = []
    sampled_requests = []
    ingress_seconds: dict = defaultdict(Counter)
    for line in ingress.splitlines():
        if not line.startswith('{"id":'):
            continue
        item = json.loads(line)
        if item["id"] in by_id:
            by_id[item["id"]].setdefault("ingress", []).append(item)
        if item["id"] in request_ids:
            if item["id"] in ingress_steps:
                raise ValueError("Duplicate synthetic request at ingress")
            ingress_steps[item["id"]] = {"status": item["status"], "total_ms": round(float(item["total_seconds"]) * 1000)}
        lane = "control" if item["lane"] == "1" else "execution"
        outcome = "refused" if item["status"] == 429 else "success" if 200 <= item["status"] < 300 else "other"
        if "epoch" in item:
            ingress_seconds[int(float(item["epoch"])), lane, outcome][round(float(item["total_seconds"]) * 1000)] += 1
        for key in ("total_seconds", "connect_seconds", "header_seconds", "upstream_seconds"):
            times = re.findall(r"\d+(?:\.\d+)?", item[key])
            if times:
                groups[lane, outcome, key][min(60_000, round(sum(map(float, times)) * 1000))] += 1
    for line in api.splitlines():
        if "syndra-load-loop {" in line:
            loop_samples.append(json.loads(line.partition("syndra-load-loop ")[2]))
            continue
        if "syndra-load {" not in line:
            continue
        try:
            item = json.loads(line.partition("syndra-load ")[2])
        except ValueError:
            malformed += 1
            continue
        if item["id"] in by_id:
            by_id[item["id"]].setdefault("application", []).append(item)
        status = item.get("status", 0)
        outcome = "refused" if status == 429 else "success" if 200 <= status < 300 else "other"
        if len(sampled_requests) < 10_000:
            sampled_requests.append(item)
        for key in ("admission_ms", "headers_ms", "occupied_ms"):
            if key in item:
                groups[item["lane"], outcome, key][min(60_000, round(item[key]))] += 1
        for boundary in ("occupancy_on_admission", "occupancy_on_release"):
            for resource, count in item.get(boundary, {}).items():
                groups[item["lane"], outcome, f"{boundary}.{resource}"][count] += 1
        for phase, values in item["phases"].items():
            groups[item["lane"], outcome, phase][min(60_000, round(values["ms"]))] += 1
    return {
        "window": "Proxy and API observations cover warmup, measurement and drain. Driver header histograms cover post-warmup responses.",
        "sampling": "Proxy includes every request with a synthetic ID. API includes control routes and approximately 1/16 of execution traffic.",
        "malformed_application_lines": malformed, "ingress_steps": ingress_steps,
        "schema_version": 2, "event_loop_windows": loop_samples, "sampled_requests": sampled_requests,
        "proxy_seconds": [
            {"epoch": epoch, "lane": lane, "outcome": outcome, "count": sum(hist.values()),
             "percentiles_ms": latency_summary(hist)}
            for (epoch, lane, outcome), hist in sorted(ingress_seconds.items())
        ],
        "segments": [
            {"lane": lane, "outcome": outcome, "phase": phase, "count": sum(hist.values()),
             ("percentiles_count" if phase.startswith("occupancy_on_") else "percentiles_ms"): latency_summary(hist)}
            for (lane, outcome, phase), hist in sorted(groups.items())
        ],
    }


def run(args) -> None:
    head = subprocess.check_output(("git", "rev-parse", "HEAD"), cwd=ROOT, text=True).strip()
    if subprocess.check_output(("git", "status", "--porcelain"), cwd=ROOT, text=True).strip():
        raise ValueError("Use a clean committed application and benchmark harness")
    plan_path = args.plan.resolve(strict=True)
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    if plan["application_durability"] != "remote_apply" or plan["replicas"] != {"api": 2, "worker": 2}:
        raise ValueError("This acceptance requires the two-API/two-worker synchronous profile")
    if len({row["name"] for row in plan["trials"]}) != len(plan["trials"]) or not 1 <= len(plan["trials"]) <= 20:
        raise ValueError("Invalid bounded trial inventory")
    for trial in plan["trials"]:
        if (not re.fullmatch(r"[a-z][a-z0-9-]{0,35}", trial["name"]) or trial["mode"] not in {"fixed", "adaptive"}
                or not 20 <= trial["seconds"] <= 600):
            raise ValueError("Invalid benchmark trial")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    connector, nginx = prepare_inputs(output)
    write_json(output / "plan.json", plan)
    credential_file = COMPOSE / ".env"
    if not credential_file.is_file():
        raise ValueError("Configure the local Compose fixture before running the load profile")
    project = "syndra-enterprise-load-" + uuid4().hex[:8]
    images = {"api": args.service_image, "studio": args.studio_image, "peer": args.peer_image,
              "collector": "otel/opentelemetry-collector:0.133.0"}

    def inspect(image):
        metadata = json.loads(subprocess.check_output(("docker", "image", "inspect", image), text=True))[0]
        return {"id": metadata["Id"], "revision": (metadata["Config"].get("Labels") or {}).get(
            "org.opencontainers.image.revision")}

    inventory = {role: inspect(image) for role, image in images.items()}
    if not all(inventory[role]["revision"] == args.application for role in ("api", "studio")):
        raise ValueError("Application and Studio images must pin the predeclared application revision")
    with laboratory() as lab:
        migrate(lab.dsn())
        with lab.connect(database="syndra") as seed:
            seed.execute("CREATE EXTENSION IF NOT EXISTS pg_stat_statements")
        inventory.update(postgres=inspect("syndra-patroni-qualification:pg17.9-patroni4.1.5"),
                         dcs=inspect("quay.io/coreos/etcd:v3.6.6"))
        connection = {
            "host": ",".join(f"{node}-db" for node in NODES), "port": "5432,5432,5432",
            "connect_timeout": 2, "target_session_attrs": "read-write", "sslmode": "disable",
        }
        env = {
            **os.environ, "SYNDRA_ENTERPRISE_LOAD_PROJECT": project, "SYNDRA_STUDIO_PORT": "17980",
            "SYNDRA_ENTERPRISE_LOAD_OVERRIDES": json.dumps([str(path) for path in OVERRIDES]),
            "SYNDRA_ARCHITECTURE_SERVICE": images["api"], "SYNDRA_ARCHITECTURE_STUDIO": images["studio"],
            "SYNDRA_ARCHITECTURE_PEER": images["peer"], "SYNDRA_LOAD_HA_NETWORK": f"{lab.project}_application",
            "SYNDRA_LOAD_HA_CONNECTORS": connector.as_posix(), "SYNDRA_LOAD_HA_NGINX": nginx.as_posix(),
            "SYNDRA_ENTERPRISE_LOAD_HA_STATS": " ".join(lab.command("ps", "--format", "{{.Name}}").splitlines()),
        }
        compose = ("docker", "compose", "-p", project, "--env-file", str(credential_file),
                   "-f", str(COMPOSE / "compose.yaml"), "-f", str(COMPOSE / "mixed-load.override.yaml"),
                   *(entry for path in OVERRIDES for entry in ("-f", str(path))), "--profile", "telemetry")

        def shell(*command, timeout=90, check=True):
            result = subprocess.run(command, cwd=ROOT, env=env, capture_output=True, text=True, check=False,
                                    encoding="utf-8", errors="replace", timeout=timeout)
            if check and result.returncode:
                safe = result.stderr[-4000:]
                for secret in (lab.admin_password, lab.service_password, lab.environment["SYNDRA_HA_REPLICATION_PASSWORD"]):
                    safe = safe.replace(secret, "[redacted]")
                raise RuntimeError(f"Owned load step failed ({result.returncode}): {safe}")
            return result.stdout

        profile = {
            "source": head, "application": args.application, "images": inventory,
            "seed": "One freshly migrated empty PostgreSQL 17 database cloned for each trial",
            "scope": "One Docker host, one etcd member, three PostgreSQL nodes, no watchdog",
            "patroni": lab.election(),
            "patroni_config_sha256": hashlib.sha256((ROOT / "deploy/patroni/patroni.yaml").read_bytes()).hexdigest(),
            "recovery_gate": "unenrolled disposable database",
            "identity": "Synthetic per-tenant credentials. Controlled read-only MCP peers and owned counter writes.",
            "ingress": "Loopback Nginx with bounded timing logs",
            "owned_connector_subnet": "172.30.237.0/24",
            "worker_placement": "Two independent worker processes on the same Docker host",
            "evidence": "Local operator-controlled files",
            "configuration_sha256": {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                                     for path in (*OVERRIDES, connector, nginx, plan_path, COMPOSE / "mcp-peer.py")},
            "resources": {"api_and_worker_each_cpu": 1, "api_and_worker_each_mib": 512,
                          "primary_and_followers_each_cpu": 1, "primary_and_followers_each_mib": 512},
            "docker": json.loads(shell("docker", "info", "--format", "{{json .}}")),
        }
        profile["docker"] = {name: profile["docker"][name] for name in ("NCPU", "MemTotal", "ServerVersion", "OSType")}
        write_json(output / "profile.json", profile)
        status = {}
        try:
            for index, trial in enumerate(plan["trials"]):
                name = trial["name"]
                case = output / (name + ".json")
                database = f"load_case_{index + 1}"
                folder = output / name
                folder.mkdir()
                status[name] = {"status": "running"}
                write_json(output / "status.json", status)
                print("Starting", name, flush=True)
                primary, standby = lab.wait_synced()
                with lab.connect(node=primary) as conn:
                    conn.execute(sql.SQL("CREATE DATABASE {} TEMPLATE syndra").format(sql.Identifier(database)))
                env.update(
                    SYNDRA_ENTERPRISE_LOAD_DATABASE=database,
                    SYNDRA_ENTERPRISE_LOAD_METRICS_DSN=lab.dsn(database=database),
                    SYNDRA_LOAD_HA_ADMIN_DSN=make_conninfo(**connection, user="postgres",
                                                          dbname=database, password=lab.admin_password),
                    SYNDRA_LOAD_HA_SERVICE_DSN=make_conninfo(**connection, user="syndra_enterprise_service",
                                                            dbname=database, password=lab.service_password),
                    SYNDRA_ENTERPRISE_ADMISSION=trial["mode"],
                    SYNDRA_ARCHITECTURE_EAST_DELAY_MS=str(trial["delay_ms"]),
                    SYNDRA_LOAD_HA_EAST_STREAM_MS=str(trial["stream_ms"]),
                    SYNDRA_ENTERPRISE_LOAD_SLOW_STREAM="1" if trial["stream_ms"] else "0",
                )
                if plan.get("experiment") == "observer-calibration-v1":
                    # Independent non-qualifying comparison. Preserve the original
                    # API profile in both arms and measure the additional sampler.
                    if trial["seconds"] != 35 or trial["rate"] != 25 or trial["mode"] != "fixed":
                        raise ValueError("Invalid observer calibration plan")
                    enabled = "1" if trial["observer"] else "0"
                    env.update(SYNDRA_QUALIFICATION_DIAGNOSTICS=enabled,
                               SYNDRA_LOAD_OBSERVER_CALIBRATION="1",
                               SYNDRA_LOAD_WORKER_SAMPLE=enabled)
                shell(*compose, "up", "-d", "--no-build", "--wait", "--scale", "api=2", "--scale", "worker=2",
                      "migrate", "api", "studio", "worker", "telemetry", timeout=150)
                start = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                options = ["--profile", "degradation", "--arrival-rate", str(trial["rate"])] if trial["rate"] else []
                if trial["interrupt_at"]:
                    options += ["--interrupt-at", str(trial["interrupt_at"]), "--fault-target", "api-replica"]
                with patroni_trial(
                    lab, case, project, database,
                    stop=lambda: shell(*compose, "stop", "studio", "api", "worker", timeout=70),
                ):
                    shell(sys.executable, "-m", "scripts.enterprise_mixed_load", "--clients", str(plan["clients"]),
                          "--seconds", str(trial["seconds"]), "--warmup-seconds", str(plan["warmup_seconds"]),
                          "--journey-deadline-ms", str(plan["engineering_objectives"]["journey_deadline_ms"]),
                          "--output", str(case), *options, timeout=trial["seconds"] + 230)
                report = json.loads(case.read_text(encoding="utf-8"))
                if report["service_commit"] != args.application or report["service_image"] != inventory["api"]["id"]:
                    raise ValueError("Unexpected application image in load report")
                ingress = shell(*compose, "logs", "--since", start, "--no-color", "--no-log-prefix", "studio")
                api = shell(*compose, "logs", "--since", start, "--no-color", "--no-log-prefix", "api")
                report["timing"] = summarise_timings(
                    ingress, api, report["control_timings"], report["diagnostics"]["request_steps"],
                )
                worker = shell(*compose, "logs", "--since", start, "--no-color", "--no-log-prefix", "worker")
                claims = [json.loads(line.partition("syndra-load-claim ")[2])
                          for line in worker.splitlines() if "syndra-load-claim {" in line]
                report["timing"]["claims"] = claims[:40_000]
                report["timing"]["claims_truncated"] = len(claims) > 40_000
                primary_log = lab.command("logs", "--since", start, "--timestamps", "--no-color", primary, timeout=25)
                report["timed_checkpoints"] = checkpoint_starts(primary_log, report["measurement"])
                lock_waits = [float(value) for value in re.findall(r"acquired [^\n]+ after ([0-9.]+) ms", primary_log)]
                report["lock_waits"] = {"completed_waits_above_150ms": len(lock_waits), "max_ms": max(lock_waits, default=0)}
                with lab.connect(node=primary, database=database) as conn:
                    statements = statement_metrics(conn)
                report["top_restricted_role_statements"] = statements
                report.update(config=trial, primary=primary, synchronous_standby=standby)
                write_json(case, report)
                status[name] = {"status": "observed", "report_sha256": hashlib.sha256(case.read_bytes()).hexdigest()}
                write_json(output / "status.json", status)
                shell(*compose, "stop", "load-east", "load-west", "telemetry", timeout=70)
        except BaseException as error:
            if status:
                current = next(reversed(status))
                status[current]["status"] = "failed"
                status[current]["error_type"] = type(error).__name__
            write_json(output / "status.json", status)
            raise
        finally:
            if status:
                shell(*compose, "stop" if lab.preserve_volumes else "down", timeout=90)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, default=COMPOSE / "ha-degradation-plan.json")
    parser.add_argument("--application", required=True)
    parser.add_argument("--service-image", required=True)
    parser.add_argument("--studio-image", required=True)
    parser.add_argument("--peer-image", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not re.fullmatch(r"[a-f0-9]{40}", args.application):
        parser.error("Select a full application commit")
    run(args)


if __name__ == "__main__":
    main()
