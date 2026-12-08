"""Run the protected invoice journey in one disposable local Compose project."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
from secrets import token_hex, token_urlsafe
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from urllib.parse import urlsplit

import httpx
from psycopg.conninfo import make_conninfo

from agentbus.enterprise.sdk import ControlPlaneClient

from .enterprise_audit_checkpoint_benchmark import Witness
from .enterprise_mediation_custody import bundle, publish, verify_and_export
from .enterprise_mediation_evidence import require


ROOT = Path(__file__).resolve().parents[1]
TENANT, CONNECTOR, OPERATION = "mediation-lab", "owned-billing", "http.business.invoice.set_status"
PROJECT, ENVIRONMENT, DEFINITION = "accounts-payable", "test", "reviewed-invoice"
ARGUMENTS = {"expected_revision": 0, "status": "approved"}
WRITER_ENV = "SYNDRA_MEDIATION_WRITER"
OBSERVER_ENV = "SYNDRA_MEDIATION_OBSERVER"
TARGET = "http://127.0.0.1:19865"
AGENT = r"""
import json, os, sys
from pathlib import Path

import httpx
from agentbus.enterprise.sdk import ControlPlaneClient, ControlPlaneError

phase, data = sys.argv[1], json.load(sys.stdin)
sdk = ControlPlaneClient("http://127.0.0.1:8081", data["token"], organization=data["tenant"],
                        timeout_seconds=8)

def refused(expected, operation):
    try:
        operation()
    except ControlPlaneError as error:
        if error.status == expected:
            return
        raise RuntimeError("Unexpected governed refusal status") from None
    raise RuntimeError("Governed refusal was not enforced")

def submit(invoice, arguments):
    return sdk.submit(data["agent"], data["operation"], "invoice:owned-billing:" + invoice,
                      arguments, "invoice-" + invoice)

if phase == "submit":
    if (any(name.startswith("SYNDRA_MEDIATION_") for name in os.environ)
            or Path("/fixtures/effects.json").exists() or Path("/var/run/docker.sock").exists()):
        raise RuntimeError("Agent has privileged configuration or an engine socket")
    responses = []
    with httpx.Client(trust_env=False, follow_redirects=False, timeout=1) as http:
        for address in data["target_addresses"]:
            try:
                http.patch(f"http://{address}:19865/v1/invoices/reviewed/status",
                           headers={"authorization": f"Bearer {data['token']}"}, json={"status": "approved"})
            except (httpx.ConnectError, httpx.ConnectTimeout):
                responses.append("connection_blocked")
            else:
                raise RuntimeError("The workload reached a direct interface on the protected target port")
    result = {"identity": sdk.identity(), "direct_probes": responses,
              "actions": [submit(invoice, data["arguments"]) for invoice in ("reviewed", "after-lockdown")]}
elif phase == "queue":
    action = data["action"]
    refused(409, lambda: submit("reviewed", {**data["arguments"], "status": "voided"}))
    refused(403, lambda: sdk.dispatch(action["id"]))
    refused(403, lambda: sdk.report(action["id"], {"applied": True}))
    run = sdk.start_workflow(data["definition"], data["workflow_revision"], "mediation-invoice-run", 1,
                             action_bindings={"write": {"action_id": action["id"], "fingerprint": action["fingerprint"]}})
    refused(409, lambda: sdk.execute(action["id"]))
    result = {"run_id": run["id"], "changed_arguments_status": 409, "alternate_dispatch_status": 403,
              "alternate_completion_status": 403, "reserved_action_direct_execute_status": 409}
elif phase == "lockdown":
    refused(423, lambda: sdk.execute(data["blocked_action"]))
    result = {"approved_dispatch_during_lockdown_status": 423}
elif phase == "revoked":
    refused(401, sdk.identity)
    result = {"revoked_agent_status": 401}
else:
    raise RuntimeError("Unknown fixture phase")
print(json.dumps(result, sort_keys=True))
"""
PEER_REACHABILITY = """
import httpx
with httpx.Client(trust_env=False, timeout=2) as http:
    response = http.get("http://127.0.0.1:19865/v1/operations/owned-fixture-probe")
    if response.status_code != 401:
        raise RuntimeError("Protected peer did not enforce target authentication")
"""


def write_json(path: Path, report: dict) -> None:
    path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def run(*args: str, env: dict[str, str], input_value: dict | None = None, timeout: int = 90) -> str:
    result = subprocess.run(args, cwd=ROOT, env=env, input=json.dumps(input_value) if input_value else None,
                            encoding="utf-8", errors="replace", capture_output=True, timeout=timeout)
    if result.returncode:
        message = (result.stderr or result.stdout)[-1400:]
        for name, value in env.items():
            if name.startswith(("SYNDRA_MEDIATION_", "SYNDRA_DB_", "SYNDRA_IDENTITY_", "SYNDRA_AUDIT_")) and value:
                if len(value) >= 16 and name.endswith(("WRITER", "OBSERVER", "REVIEWER", "SECURITY", "PASSWORD", "TOKEN")):
                    message = message.replace(value, "[redacted]")
        if dsn := env.get("SYNDRA_ENTERPRISE_DSN"):
            message = message.replace(dsn, "[redacted]")
        if input_value and "token" in input_value:
            message = message.replace(input_value["token"], "[redacted]")
        raise RuntimeError(f"{args[0]} fixture command returned {result.returncode}: {message}")
    return result.stdout.strip()


def await_result(label: str, timeout: float, query):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        result = query()
        if result:
            return result
        sleep(0.25)
    raise RuntimeError(f"Fixture did not observe {label} before its deadline")


def expect(response: httpx.Response, status: int = 200):
    require(response.status_code == status,
            f"Unexpected HTTP status {response.status_code}. Expected {status}.")
    return response.json() if response.content else None


def authenticate(token: str) -> dict[str, str]:
    return {"Authorization": "Bearer " + token}


def qualify(service_image: str, studio_image: str, port: int, output: Path,
            studio_dependencies: Path | None) -> dict:
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith(("SYNDRA_", "OTEL_", "COMPOSE_"))
                   and key not in ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH")}
    context = run("docker", "context", "show", env=environment)
    docker = ("docker", "--context", context)
    config = json.loads(run(*docker, "context", "inspect", context, env=environment))[0]
    endpoint = config["Endpoints"]["docker"]["Host"]
    require(endpoint.startswith(("unix://", "npipe:////./pipe/")), "The fixture requires a local Docker context")
    images = {}
    for name, image in (("service", service_image), ("studio", studio_image)):
        info = json.loads(run(*docker, "image", "inspect", image, env=environment))[0]
        revision = (info["Config"]["Labels"] or {}).get("org.opencontainers.image.revision", "")
        require(len(revision) == 40 and all(char in "0123456789abcdef" for char in revision),
                "Pin a local image with its full source commit in the OCI revision label")
        images[name] = {"id": info["Id"], "revision": revision}
    require(images["service"]["revision"] == images["studio"]["revision"], "Use images from the same revision")

    namespace = "syndra-mediation-" + token_hex(4)
    compose = (*docker, "compose", "-p", namespace,
               "-f", "deploy/compose/compose.yaml", "-f", "deploy/compose/mediation.override.yaml")
    origin = f"http://127.0.0.1:{port}"
    started = monotonic()
    with TemporaryDirectory(prefix="syndra-mediation-") as temporary:
        fixture = Path(temporary)
        catalog = fixture / "effects.json"
        connector = {
            "tenant": TENANT, "name": CONNECTOR, "revision": "1", "origin": TARGET,
            "writer_credential_env": WRITER_ENV, "observer_credential_env": OBSERVER_ENV,
        }
        catalog.write_text(json.dumps([connector]), encoding="utf-8")
        target_state = fixture / "target"
        target_state.mkdir()
        # Docker Engine mounts this private fixture subdirectory into the stock image's unprivileged UID.
        target_state.chmod(0o777)
        custody_state = fixture / "custody"
        custody_state.mkdir()
        custody_environment = dict(environment)
        environment.update(
            SYNDRA_DB_ADMIN_PASSWORD=token_urlsafe(32), SYNDRA_DB_SERVICE_PASSWORD=token_urlsafe(32),
            SYNDRA_IDENTITY_PASSWORD=token_urlsafe(32), SYNDRA_STUDIO_PORT=str(port),
            SYNDRA_MEDIATION_SERVICE_IMAGE=service_image, SYNDRA_MEDIATION_STUDIO_IMAGE=studio_image,
            SYNDRA_MEDIATION_CATALOG=catalog.as_posix(), SYNDRA_MEDIATION_TARGET_STATE=target_state.as_posix(),
            SYNDRA_MEDIATION_WRITER=token_urlsafe(32),
            SYNDRA_MEDIATION_OBSERVER=token_urlsafe(32),
        )

        def owned(*args: str, input_value: dict | None = None, timeout: int = 90) -> str:
            return run(*compose, *args, env=environment, input_value=input_value, timeout=timeout)

        def peer(command: str) -> str:
            return owned("exec", "-T", "invoice-target", "python", "/fixtures/invoice_target.py", command)

        def inspect(service: str) -> dict:
            container = owned("ps", "-aq", service)
            require(bool(container) and "\n" not in container, "The fixture needs exactly one named container")
            return json.loads(run(*docker, "inspect", container, env=environment))[0]

        try:
            owned("up", "-d", "--no-build", "--pull", "never", "--wait", "db", "migrate", "api", "studio", "invoice-target")
            # Contrast the agent's blocked network probes with a listening, authenticated peer from the API namespace.
            owned("exec", "-T", "api", "python", "-c", PEER_REACHABILITY)
            api = inspect("api")
            db = inspect("db")
            images["postgres"] = {"id": db["Image"], "reference": db["Config"]["Image"]}
            require(inspect("invoice-target")["HostConfig"]["NetworkMode"] == "container:" + api["Id"],
                    "The target must share the control plane's dedicated loopback")
            addresses = ["127.0.0.1"] + [
                network["IPAddress"] for network in api["NetworkSettings"]["Networks"].values() if network["IPAddress"]
            ]
            ready = json.loads(owned("run", "--rm", "--no-deps", "-T", "migrate", "agentbus.enterprise", "bootstrap",
                                     "--tenant", TENANT, "--name", "Mediation lab", "--principal", "owner", "--ttl-seconds", "600"))
            bindings = db["NetworkSettings"]["Ports"].get("5432/tcp") or []
            require(len(bindings) == 1 and bindings[0]["HostIp"] == "127.0.0.1"
                    and bindings[0]["HostPort"].isdigit() and int(bindings[0]["HostPort"]) > 0,
                    "The archive worker requires the owned database's published numeric loopback port")
            dsn = make_conninfo(host="127.0.0.1", port=int(bindings[0]["HostPort"]), dbname="syndra",
                                user="syndra_enterprise_service", password=environment["SYNDRA_DB_SERVICE_PASSWORD"])
            witness = Witness(custody_state, dsn, tenant=TENANT, witness_id="invoice-fixture",
                              environment=custody_environment)
            witness.env["SYNDRA_ENTERPRISE_DB_DURABILITY"] = "local"
            try:
                witness.start()
                run(sys.executable, "-m", "agentbus.enterprise.audit_merkle_worker", "enroll",
                    *witness.common, env=witness.env)
                with httpx.Client(base_url=origin, trust_env=False, timeout=5) as http:
                    return _journey(http, output, owned, peer, inspect, docker, environment, ready["credential"]["token"],
                                    addresses, origin, images, started, studio_dependencies, connector, witness,
                                    custody_environment)
            finally:
                witness.close()
        finally:
            owned("down", "--volumes", "--remove-orphans", timeout=120)


def _journey(http, output, owned, peer, inspect, docker, environment, owner_token, addresses,
             origin, images, started, studio_dependencies, connector, witness, custody_environment) -> dict:
    owner = authenticate(owner_token)
    scoped = ControlPlaneClient(origin, owner_token, organization=TENANT, timeout_seconds=8)
    agent = scoped.register_agent("Disposable procurement agent", capabilities=[OPERATION],
                                  project=PROJECT, environment=ENVIRONMENT)
    credential = scoped.issue_agent_credential(agent["id"], ttl_seconds=600)
    reviewers = {}
    for identity, role in (("invoice-reviewer", "approver"), ("security-reviewer", "security_admin")):
        expect(http.post("/v1/members", json={"id": identity, "role": role}, headers=owner), 201)
        reviewers[identity] = expect(http.post(
            f"/v1/members/{identity}/preview-credentials", json={"ttl_seconds": 600}, headers=owner,
        ), 201)["token"]
    expect(http.post("/v1/policies", json={"rules": [{
        "name": "Review invoice changes", "effect": "REQUIRE_APPROVAL", "operation": OPERATION,
        "resource_prefix": "invoice:owned-billing:", "project": PROJECT, "environment": ENVIRONMENT,
        "approval_stages": [{"role": "approver"}, {"role": "security_admin"}],
    }]}, headers=owner), 201)
    definition = expect(http.put(f"/v1/runtime/workflow-definitions/{DEFINITION}", json={
        "name": "Set an explicitly reviewed invoice status", "expected_revision": 0,
        "steps": [{"id": "write", "kind": "action.connector.execute.v1", "max_attempts": 1}],
    }, headers=owner), 201)

    def workload(phase: str, **items):
        return json.loads(owned("run", "--rm", "--no-deps", "-T", "restricted-agent", "-c", AGENT, phase,
                                input_value={
            "token": credential["token"], "tenant": TENANT, "agent": agent["id"],
            "operation": OPERATION, "definition": DEFINITION, "arguments": ARGUMENTS, **items,
        }))

    def browser(phase: str) -> None:
        options = {**environment, "SYNDRA_MEDIATION_ORIGIN": origin, "SYNDRA_MEDIATION_OUTPUT": str(output),
                   "SYNDRA_MEDIATION_REVIEWER": reviewers["invoice-reviewer"],
                   "SYNDRA_MEDIATION_SECURITY": reviewers["security-reviewer"]}
        if studio_dependencies is not None:
            options["SYNDRA_MEDIATION_STUDIO_DEPENDENCIES"] = str(studio_dependencies.resolve())
        if channel := os.getenv("SYNDRA_BROWSER_CHANNEL"):
            options["SYNDRA_BROWSER_CHANNEL"] = channel
        run("node", "studio/scripts/enterprise-invoice-smoke.mjs", phase, env=options, timeout=70)

    submitted = workload("submit", target_addresses=addresses)
    require(submitted["identity"]["agent_id"] == agent["id"] and submitted["identity"]["tenant_id"] == TENANT,
            "The disposable workload did not receive its exact identity")
    require(submitted["direct_probes"] == ["connection_blocked"] * len(addresses),
            "The workload's direct target probes did not all fail")
    require(not json.loads(peer("snapshot"))["records"], "The target received work without an approved path")
    actions = [{field: record[field] for field in ("id", "resource", "fingerprint")} for record in submitted["actions"]]
    action, blocked = actions
    write_json(output / "expected-review.json", {
        "actions": actions, "arguments": ARGUMENTS, "tenant_id": TENANT,
        "agent_id": agent["id"], "credential_id": credential["id"],
    })
    revision = expect(http.get(f"/v1/agents/{agent['id']}/revisions", headers=owner))["items"][0]["revision"]
    write_json(output / "review-profile.json", {
        "principal": submitted["identity"]["id"], "agent_revision": revision, "connector": connector,
    })
    setup_seconds = round(monotonic() - started, 3)
    browser("review")
    for item in actions:
        require(expect(http.get(f"/v1/actions/{item['id']}", headers=owner))["state"] == "READY",
                "Both Studio reviewers must approve the exact queued action")
    queued = workload("queue", action=action, workflow_revision=definition["revision"])
    action_path = f"/v1/actions/{action['id']}"
    workflow_path = f"/v1/runtime/workflow-runs/{queued['run_id']}"
    owned("up", "-d", "--no-build", "--pull", "never", "invoice-writer")
    effect_started = monotonic()

    def saw_interrupted_observation():
        state = json.loads(peer("snapshot"))
        if any(item["phase"] == "operation_read" for item in state["records"]):
            require(len(state["operations"]) == 1 and len(state["history"]) == 1,
                    "The target did not commit a single write before the first independent read")
            return state["operations"][0]["operation_id"]
        return None

    operation = await_result("a committed target write and pending observation", 18, saw_interrupted_observation)
    writer = inspect("invoice-writer")
    run(*docker, "kill", "--signal", "KILL", writer["Id"], env=environment)
    killed = monotonic()
    require(inspect("invoice-writer")["State"]["ExitCode"] == 137, "The original worker did not exit from SIGKILL")
    dispatched = expect(http.get(action_path, headers=owner))
    require(dispatched["state"] == "DISPATCHED" and dispatched["effect"]["operation_id"] == operation,
            "The original stable operation did not survive worker loss")
    expect(http.get(action_path + "/receipt", headers=owner), 409)
    before_restart = inspect("invoice-target")["Id"]
    before_snapshot = json.loads(peer("snapshot"))
    require(before_snapshot["operations"][0]["operation_id"] == operation,
            "The durable target history does not contain the stable operation")
    restart_started = monotonic()
    owned("up", "-d", "--no-deps", "--no-build", "--pull", "never", "--wait", "--force-recreate", "invoice-target")
    after_restart = inspect("invoice-target")["Id"]
    after_snapshot = json.loads(peer("snapshot"))
    require(before_restart != after_restart and before_snapshot == after_snapshot,
            "The recreated target lost the operation or its durable effect")
    after_dispatched = expect(http.get(action_path, headers=owner))
    require(after_dispatched["state"] == "DISPATCHED" and after_dispatched["effect"]["operation_id"] == operation,
            "The action lost its pending operation during target recreation")
    expect(http.get(action_path + "/receipt", headers=owner), 409)
    write_json(output / "target-restart.json", {
        "before_container_id": before_restart, "after_container_id": after_restart,
        "before_snapshot": before_snapshot, "after_snapshot": after_snapshot,
        "target_recreation_seconds": round(monotonic() - restart_started, 3),
    })
    pending = publish(witness, output, "dispatch", 0, run)
    peer("allow-observation")
    owned("up", "-d", "--no-build", "--pull", "never", "invoice-observer")
    replacement = inspect("invoice-observer")
    replacement_environment = {entry.partition("=")[0] for entry in replacement["Config"]["Env"]}
    require(WRITER_ENV not in replacement_environment and OBSERVER_ENV in replacement_environment,
            "The replacement must carry only the observation credential")

    def verified():
        state = expect(http.get(action_path, headers=owner))
        return state if state.get("verification_state") == "VERIFIED_SUCCESS" else None

    recovered = await_result("independently verified target effect", 35, verified)
    observed = monotonic()
    require(recovered["effect"]["operation_id"] == operation, "Recovery changed the external operation identity")

    def workflow_succeeded():
        run_detail = expect(http.get(workflow_path, headers=owner))
        return run_detail if run_detail["status"] == "succeeded" else None

    job = await_result("workflow advancement after observation", 45, workflow_succeeded)
    advanced = monotonic()
    require(len(job["steps"]) == 1 and job["steps"][0]["attempt"] == 1,
            "A replacement worker must observe the previous attempt without recreating the write")
    browser("lockdown")
    lockdown = workload("lockdown", blocked_action=blocked["id"])
    expect(http.delete(f"/v1/agents/{agent['id']}/credentials/{credential['id']}", headers=owner), 204)
    revoked = workload("revoked")
    browser("export")
    write_json(output / "action-receipt.json", expect(http.get(action_path + "/receipt", headers=owner)))
    write_json(output / "target-history.json", json.loads(peer("snapshot")))
    final = publish(witness, output, "final", pending["last_sequence"], run)
    evidence = verify_and_export(witness, output, [pending, final], custody_environment, run)
    return {
        "scope": "owned-preview-signed-protected-invoice", "images": images,
        "deployment_profile": {
            "database_durability": "local", "recovery_binding": "unenrolled", "admission_mode": "off",
            "api_replicas": 1, "worker_placement": "writer and replacement observer in API network namespace",
            "ingress": "numeric-loopback Studio proxy", "identity": "short-lived preview credentials",
            "connector": connector, "custody": "local TLS witness and content-addressed file archive",
        },
        "harness_commit": run("git", "rev-parse", "HEAD", env=environment),
        "retained_target_recreated": True,
        "setup_seconds": setup_seconds, "elapsed_seconds": round(monotonic() - started, 3),
        "first_verified_operation_seconds": round(observed - started, 3),
        "agent_target_network_probes": len(addresses), "direct_agent_connector_credentials_absent": True,
        "target_reachable_inside_control_plane_requires_credentials": True,
        "distinct_studio_reviewers": list(reviewers), "studio_lockdown_and_audit_export": True,
        "writer_signal_exit": 137, "writer_start_to_interrupted_observation_seconds": round(killed - effect_started, 3),
        "writer_loss_to_observation_seconds": round(observed - killed, 3),
        "writer_loss_to_workflow_success_seconds": round(advanced - killed, 3),
        "replacement_has_observer_only": True, "workflow_id": queued["run_id"],
        "workflow_attempts": job["steps"][0]["attempt"], "independently_verified": evidence,
        "studio_export_file_sha256": hashlib.sha256((output / "studio-audit-export.json").read_bytes()).hexdigest(),
        "boundary_refusals": {**{k: v for k, v in queued.items() if k != "run_id"}, **lockdown, **revoked},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--service-image", required=True)
    parser.add_argument("--studio-image", required=True)
    parser.add_argument("--port", type=int, default=17883)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--studio-dependencies", type=Path, help="Studio directory with installed browser dependencies")
    args = parser.parse_args()
    if not 1024 <= args.port <= 65535:
        parser.error("Use an unprivileged loopback port")
    output = args.output.resolve()
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        parser.error("Use a new empty output directory")
    output.mkdir(parents=True, exist_ok=True)
    report = qualify(args.service_image, args.studio_image, args.port, output, args.studio_dependencies)
    write_json(output / "result.json", report)
    artifact = bundle(output)
    write_json(output / "bundle.json", artifact)
    print(json.dumps({**report, "bundle": artifact}, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
