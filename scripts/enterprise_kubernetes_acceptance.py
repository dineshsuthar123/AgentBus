"""Verify an explicitly local Minikube enterprise fixture and its database restore."""

from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
from secrets import token_urlsafe
import subprocess
import time
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import httpx

from agentbus.enterprise.runtime.models import digest


ROOT = Path(__file__).resolve().parents[1]
CONTEXT = "syndra-enterprise-qual"
FRESH_CONTEXT = "syndra-architecture-qual"
NAMESPACE = "syndra-qualification"
RELEASE = "qualification"
DEPLOYMENT = RELEASE + "-syndra"
ORIGIN = "http://127.0.0.1:17981"


def call(args, *, data=None, timeout=70, codes=(0,)):
    result = subprocess.run(args, input=data, capture_output=True, cwd=ROOT, timeout=timeout)
    if result.returncode not in codes:
        raise RuntimeError(f"{' '.join(args[:2])} exited with code {result.returncode}")
    return result.stdout


def kube(*args, data=None, timeout=70, codes=(0,)):
    return call(("kubectl", "--context", CONTEXT, "--namespace", NAMESPACE, *args),
                data=data, timeout=timeout, codes=codes)


def kubedata(*args):
    return json.loads(kube(*args, "-o", "json"))


def postgres_fixture_ip():
    deadline = time.monotonic() + 150
    while time.monotonic() < deadline:
        try:
            status = json.loads(kube("get", "pod", "postgres-fixture", "-o", "json", timeout=8))["status"]
            address = status.get("podIP")
            if status.get("phase") == "Running" and address:
                kube("exec", "postgres-fixture", "--", "pg_isready", "-h", "127.0.0.1", timeout=8)
                return address
        except (RuntimeError, subprocess.TimeoutExpired):
            pass
        time.sleep(2)
    raise RuntimeError("The local PostgreSQL fixture did not obtain a running pod and accept connections.")


def psql(dsn, sql, *, database=None):
    return kube("exec", "-i", "postgres-fixture", "--", "psql", "-XAtq", "-U", dsn.username,
                "-d", database or dsn.path.removeprefix("/"), "-v", "ON_ERROR_STOP=1",
                data=sql.encode()).decode().strip()


def get_dsn(secret):
    obj = kubedata("get", "secret", secret)
    value = urlsplit(base64.b64decode(obj["data"]["dsn"]).decode())
    if value.scheme != "postgresql" or value.hostname is None or value.port is None:
        raise RuntimeError("The disposable database Secret has an unexpected format.")
    return obj, value


def replace_dsn(obj, old, host, password=None):
    new = urlunsplit(old._replace(netloc=f"{old.username}:{password or old.password}@{host}:{old.port}"))
    updated = {
        "apiVersion": "v1", "kind": "Secret",
        "metadata": {key: obj["metadata"][key] for key in ("name", "namespace", "resourceVersion")},
        "type": obj["type"], "data": {**obj["data"], "dsn": base64.b64encode(new.encode()).decode()},
    }
    kube("replace", "-f", "-", data=json.dumps(updated).encode())
    return new


def rollout():
    for component in ("api", "studio", "worker", "worker-check"):
        kube("rollout", "status", f"deployment/{DEPLOYMENT}-{component}", "--timeout=110s", timeout=120)


@contextmanager
def studio_forward():
    command = ("kubectl", "--context", CONTEXT, "--namespace", NAMESPACE, "port-forward",
               "--address=127.0.0.1", f"service/{DEPLOYMENT}-studio", "17981:8081")
    with subprocess.Popen(command, cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
        try:
            with httpx.Client(base_url=ORIGIN, trust_env=False, timeout=3) as http:
                end = time.monotonic() + 20
                while time.monotonic() < end and process.poll() is None:
                    try:
                        if http.get("/enterprise/").is_success:
                            yield http
                            return
                    except httpx.RequestError:
                        pass
                    time.sleep(0.2)
            raise RuntimeError("Connecting to the local Studio port-forward failed.")
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=10)


def wait_for_job(http, headers, job_id, *, allow_gateway_transition=False):
    deadline = time.monotonic() + 50
    while time.monotonic() < deadline:
        response = http.get(f"/v1/runtime/jobs/{job_id}", headers=headers)
        if not (allow_gateway_transition and response.status_code in {502, 503, 504}):
            job = response.raise_for_status().json()
            if job["status"] == "succeeded":
                assert job["result"]["match"] is True and job["fence"] == 1
                return job["status"]
        time.sleep(0.4)
    raise RuntimeError("The recovered worker did not complete the persisted job.")


def fixture_workload(admin):
    psql(admin, """
        SET search_path = syndra_enterprise, pg_catalog;
        INSERT INTO organizations (id,name) VALUES ('qualification','Qualification') ON CONFLICT DO NOTHING;
        INSERT INTO principals (tenant_id,id,role) VALUES ('qualification','cluster-check-owner','owner')
          ON CONFLICT DO NOTHING;
    """)
    provision = """
import os
from agentbus.enterprise.auth import Principal
from agentbus.enterprise.db import Database
from agentbus.enterprise.models import AgentInput
from agentbus.enterprise.registry import create_agent, issue_agent_credential
db = Database(os.environ["SYNDRA_ENTERPRISE_DSN"])
db.open()
try:
    actor = Principal("qualification", "cluster-check-owner", "owner")
    agent = create_agent(db, actor, AgentInput(name="Disposable Kubernetes workload probe"))
    print(issue_agent_credential(db, actor, agent["id"], 600)["token"])
finally:
    db.close()
"""
    return kube("exec", "-i", f"deployment/{DEPLOYMENT}-api", "--", "python", "-", data=provision.encode()).decode().strip()


def verify_policy(image):
    suffix = uuid4().hex[:8]
    pod_name = "unlabelled-check-" + suffix
    receiver = "unlabelled-receiver-" + suffix
    service = kubedata("get", "svc", DEPLOYMENT + "-api")["spec"]["clusterIP"]
    probe = """
import sys, urllib.request
for url, expected in zip(sys.argv[1::2], sys.argv[2::2]):
    try:
        with urllib.request.urlopen(url, timeout=3) as response:
            assert response.status == 200
        actual = "allowed"
    except (TimeoutError, urllib.error.URLError):
        actual = "denied"
    if actual != expected:
        raise SystemExit("unexpected network policy result")
    print(actual)
"""
    try:
        kube("run", receiver, "--image", image, "--image-pull-policy", "Never", "--restart=Never",
             "--command", "--", "python", "-m", "http.server", "8090", "--directory", "/tmp")
        kube("wait", "--for=condition=Ready", f"pod/{receiver}", "--timeout=45s", timeout=50)
        peer = kubedata("get", "pod", receiver)["status"]["podIP"]
        peer_url = f"http://{peer}:8090/"
        output = kube("run", pod_name, "--image", image, "--image-pull-policy", "Never",
                      "--restart=Never", "--attach=true", "--pod-running-timeout=45s",
                      "--command", "--", "python", "-c", probe, peer_url, "allowed",
                      f"http://{service}:8080/healthz", "denied", timeout=55)
        assert b"allowed" in output and b"denied" in output
        blocked = kube("exec", f"deployment/{DEPLOYMENT}-api", "--", "python", "-c", probe, peer_url, "denied")
        assert b"denied" in blocked
    finally:
        kube("delete", "pod", pod_name, receiver, "--ignore-not-found=true", "--wait=false")


def restore(admin):
    name = "qualification_restore_" + uuid4().hex[:10]
    query = "SELECT id,audit_sequence,audit_digest FROM syndra_enterprise.organizations ORDER BY id;"
    expected = psql(admin, query)
    dump = kube("exec", "postgres-fixture", "--", "pg_dump", "-U", admin.username,
                "-d", admin.path.removeprefix("/"), "-Fc")
    psql(admin, f'CREATE DATABASE "{name}" TEMPLATE template0;')
    try:
        kube("exec", "-i", "postgres-fixture", "--", "pg_restore", "-U", admin.username,
             "-d", name, "--exit-on-error", data=dump)
        assert expected and expected == psql(admin, query, database=name)
        return {"matching_audit_heads": len(expected.splitlines()), "sha256": hashlib.sha256(dump).hexdigest()}
    finally:
        psql(admin, f'DROP DATABASE "{name}";')


def initialize_postgres_fixture():
    admin_password = token_urlsafe(32)
    service_password = token_urlsafe(32)
    admin_user = "syndra_preview_admin"
    service_user = "syndra_enterprise_service"
    image = "postgres:17.9-bookworm"
    database = "syndra"
    call(("docker", "image", "inspect", image), timeout=30)
    call(("minikube", "-p", CONTEXT, "image", "load", image), timeout=140)

    def create(kind, name, fields):
        kube("create", "-f", "-", data=json.dumps({
            "apiVersion": "v1", "kind": kind, "metadata": {"name": name}, **fields,
        }).encode())

    create("Namespace", NAMESPACE, {})
    create("Pod", "postgres-fixture", {
        "spec": {
            "automountServiceAccountToken": False,
            "restartPolicy": "Never",
            "containers": [{
                "name": "postgres", "image": image, "imagePullPolicy": "Never",
                "env": [
                    {"name": "POSTGRES_DB", "value": database},
                    {"name": "POSTGRES_USER", "value": admin_user},
                    {"name": "POSTGRES_PASSWORD", "value": admin_password},
                    {"name": "POSTGRES_INITDB_ARGS", "value": "--auth-host=scram-sha-256"},
                    {"name": "SYNDRA_DB_SERVICE_PASSWORD", "value": service_password},
                ],
            }],
        },
    })
    host = postgres_fixture_ip()
    admin = f"postgresql://{admin_user}:{admin_password}@{host}:5432/{database}"
    service = f"postgresql://{service_user}:{service_password}@{host}:5432/{database}"
    psql(urlsplit(admin), (ROOT / "deploy/compose/postgres-init.sql").read_text(encoding="utf-8"))
    create("Secret", "syndra-migration-db", {"stringData": {"dsn": admin}})
    create("Secret", "syndra-service-db", {"stringData": {"dsn": service}})


def qualify(helm, revision, *, fresh_local=False):
    nodes = json.loads(call(("kubectl", "--context", CONTEXT, "get", "nodes", "-o", "json")))["items"]
    if len(nodes) != 1 or nodes[0]["metadata"]["name"] != CONTEXT:
        raise RuntimeError("This check is scoped to the named single-node Minikube fixture.")
    if fresh_local:
        initialize_postgres_fixture()
    host = postgres_fixture_ip()
    dsn_admin_obj, admin = get_dsn("syndra-migration-db")
    dsn_service_obj, service = get_dsn("syndra-service-db")
    assert service.username == "syndra_enterprise_service"
    replace_dsn(dsn_admin_obj, admin, host)
    password = token_urlsafe(32)
    psql(admin, f"ALTER ROLE syndra_enterprise_service PASSWORD '{password}';")
    fresh_dsn = replace_dsn(dsn_service_obj, service, host, password)
    api = f"syndra-enterprise-service:qual-{revision[:8]}"
    studio = f"syndra-enterprise-studio:qual-{revision[:8]}"
    for image in (api, studio):
        detected = call(("docker", "image", "inspect", image, "--format", "{{json .Config.Labels}}"))
        assert json.loads(detected).get("org.opencontainers.image.revision") == revision
        call(("minikube", "-p", CONTEXT, "image", "load", image), timeout=140)
    chart = ROOT / "deploy" / "helm" / "syndra-enterprise"
    call((helm, "upgrade", "--install", RELEASE, str(chart), "--kube-context", CONTEXT, "-n", NAMESPACE,
          "--reset-values", "--wait", "--wait-for-jobs", "--timeout", "180s",
          "--set", f"api.image={api},api.replicas=2,studio.image={studio},network.databaseCIDR={host}/32",
          "--set", "oidc.issuer=https://identity.example.test,oidc.audience=syndra-api,oidc.jwksUrl=https://identity.example.test/jwks",
          "--set", "worker.enabled=true,worker.tenants=qualification,worker.replicas=2,worker.additionalPools.check.tenants=qualification"),
         timeout=200)
    rollout()
    verify_policy(api)
    pods = kubedata("get", "pods", "-l", f"app.kubernetes.io/instance={RELEASE}")["items"]
    assert all(not pod["spec"].get("automountServiceAccountToken", True) for pod in pods)
    assert all(container["securityContext"]["readOnlyRootFilesystem"]
               and container["resources"].get("limits")
               for pod in pods for container in pod["spec"]["containers"])
    validate = """
import json, psycopg, sys
old, new = json.load(sys.stdin)
with psycopg.connect(new, connect_timeout=4) as connection:
    (restricted,) = connection.execute("SELECT NOT (rolsuper OR rolbypassrls) FROM pg_roles WHERE rolname = current_user").fetchone()
    assert restricted
try:
    with psycopg.connect(old, connect_timeout=4):
        raise SystemExit(1)
except psycopg.OperationalError:
    pass
"""
    old_dsn = urlunsplit(service._replace(netloc=f"{service.username}:{service.password}@{host}:{service.port}"))
    kube("exec", "-i", f"deployment/{DEPLOYMENT}-api", "--", "python", "-c", validate,
         data=json.dumps([old_dsn, fresh_dsn]).encode())
    token = fixture_workload(admin)
    headers = {"Authorization": "Bearer " + token}
    main_worker = f"deployment/{DEPLOYMENT}-worker"
    with studio_forward() as http:
        assert http.get("/v1/me").status_code == 401
        assert http.get("/enterprise/").headers.get("content-security-policy")
        assert http.get("/v1/me", headers=headers).raise_for_status().json()["role"] == "service_agent"
        kube("scale", main_worker, "--replicas=0")
        try:
            kube("rollout", "status", main_worker, "--timeout=45s")
            document = {"cluster": CONTEXT}
            job = http.post("/v1/runtime/jobs", headers=headers, json={
                "idempotency_key": uuid4().hex, "kind": "digest.verify.v1",
                "payload": {"document": document, "expected_sha256": digest(document)},
            }).raise_for_status().json()
            assert job["status"] == "queued"
        finally:
            kube("scale", main_worker, "--replicas=2")
        rollout()
        wait_for_job(http, headers, job["id"])
        kube("rollout", "restart", f"deployment/{DEPLOYMENT}-api")
        rollout()
        # Studio can briefly retain an upstream connection to an old API pod.
        wait_for_job(http, headers, job["id"], allow_gateway_transition=True)
    migrations = psql(admin, "SELECT count(*) FROM syndra_enterprise.schema_migrations;")
    return {
        "source_commit": revision, "kubernetes": nodes[0]["status"]["nodeInfo"]["kubeletVersion"],
        "database_migrations": int(migrations), "api_replicas_after_rollout": 2,
        "worker_replicas_after_recovery": 2, "second_worker_pool": "check",
        "unlabelled_api_ingress": "blocked", "unlabelled_api_egress": "blocked",
        "runtime_classes": len(kubedata("get", "runtimeclasses")["items"]),
        "service_role": "restricted", "service_tokens_automounted": False,
        "old_database_secret_rejected": True, "verified_workload_survived_restarts": True,
        "restore": restore(admin),
    }


def main():
    global CONTEXT
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--helm", required=True, type=Path)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--fresh-local", action="store_true", help="Initialize the dedicated architecture fixture.")
    args = parser.parse_args()
    if args.fresh_local:
        CONTEXT = FRESH_CONTEXT
    config_name = "architecture-kubeconfig.yaml" if args.fresh_local else "completion-kubeconfig.yaml"
    expected = ROOT / ".tmp" / config_name
    if Path(os.environ.get("KUBECONFIG", "")).resolve() != expected.resolve():
        parser.error(f"Set KUBECONFIG to the local fixture file {expected}.")
    revision = call(("git", "rev-parse", "--verify", args.revision + "^{commit}")).decode().strip()
    report = qualify(str(args.helm.resolve()), revision, fresh_local=args.fresh_local)
    output = json.dumps(report, indent=2, sort_keys=True) + "\n"
    args.output.write_text(output, encoding="utf-8")
    print(output, end="")


if __name__ == "__main__":
    main()
