"""Build local images or provision disposable loopback identity or Kubernetes fixtures."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path
from zipfile import ZipFile

import httpx
from psycopg.conninfo import make_conninfo

from scripts import enterprise_kubernetes_acceptance as kube
from scripts.qualification_enterprise import (
    COMPOSE,
    ROOT,
    build,
    cmd,
    isolated,
    preflight,
)

HELM_WINDOWS_ZIP = "18e7d1b970dfb6f4f8ddbbd1659d75d90ca818a47519411c4cc305b918508d36"
KEYCLOAK = "quay.io/keycloak/keycloak@sha256:b12c63c23040beff917078db3d32acfefae21383dc96362cd4b47dd7a9e3ec43"


def inspect_inputs(candidate, state):
    if (
        not re.fullmatch("[a-f0-9]{40}", candidate)
        or cmd("git", "rev-parse", "HEAD") != candidate
        or cmd("git", "status", "--porcelain")
    ):
        raise ValueError("Require a clean candidate checkout")
    endpoint = cmd(
        "docker",
        "context",
        "inspect",
        cmd("docker", "context", "show"),
        "--format",
        '{{ (index .Endpoints "docker").Host }}',
    )
    if os.getenv("DOCKER_HOST") or not endpoint.startswith(
        ("npipe:////./pipe/", "unix:///")
    ):
        raise ValueError("Require a local Docker engine")
    images = {k: f"syndra-lab-{k}:{candidate}" for k in ["service", "studio"]}
    for name, img in images.items():
        info = json.loads(cmd("docker", "image", "inspect", img))[0]
        if info["Config"]["Labels"]["org.opencontainers.image.revision"] != candidate:
            raise ValueError("Unexpected image")
        state[name] = info["Id"]
    return images


def identity(out, state, images):
    project = "syndra-identity-lab-" + secrets.token_hex(6)
    state["namespace"] = project
    (out / "started.json").write_text(json.dumps(state, indent=2), encoding="utf-8")
    config = out / "images.json"
    services = {n: {"image": images["service"]} for n in ["api", "migrate", "worker"]}
    # Keep the product data network internal. Docker needs a dedicated
    # gateway network for the admin fixture's numeric loopback mapping.
    services["db"] = {
        "ports": ["127.0.0.1::5432"],
        "networks": {"data": {}, "fixture_admin": {"gw_priority": 1}},
    }
    services["studio"] = {"image": images["studio"]}
    services["identity"] = {"image": KEYCLOAK}
    config.write_text(
        json.dumps({"services": services, "networks": {"fixture_admin": {}}}, indent=2),
        encoding="utf-8",
    )
    compose = [
        "docker",
        "compose",
        "-p",
        project,
        "--profile",
        "identity",
        "-f",
        str(COMPOSE / "compose.yaml"),
        "-f",
        str(COMPOSE / "oidc.override.yaml"),
        "-f",
        str(config),
    ]
    with isolated() as env:
        env.update(SYNDRA_IDENTITY_PORT="17890", SYNDRA_STUDIO_PORT="17880")
        try:
            state["phase"] = "start"
            cmd(
                *compose,
                "up",
                "-d",
                "--wait",
                "--no-build",
                "--pull",
                "never",
                "db",
                "identity",
                "api",
                "migrate",
                "studio",
                env=env,
                timeout=180,
            )
            state["phase"] = "probe"
            db = cmd(*compose, "port", "db", "5432", env=env)
            if not re.fullmatch("127[.]0[.]0[.]1:[1-9][0-9]{0,4}", db):
                raise ValueError("Loopback required")
            deadline = time.monotonic() + 120
            with httpx.Client(timeout=3, trust_env=False) as client:
                while time.monotonic() < deadline:
                    try:
                        r = client.get(
                            "http://127.0.0.1:17890/realms/syndra-preview/.well-known/openid-configuration"
                        )
                        if (
                            r.status_code == 200
                            and r.json()["issuer"]
                            == "http://127.0.0.1:17890/realms/syndra-preview"
                        ):
                            break
                    except httpx.HTTPError:
                        pass
                    time.sleep(1)
                else:
                    raise ValueError("Identity not ready")
            env.update(
                SYNDRA_IDENTITY_TEST_ADMIN="syndra-preview-admin",
                SYNDRA_IDENTITY_TEST_ADMIN_PASSWORD=env["SYNDRA_IDENTITY_PASSWORD"],
                SYNDRA_ENTERPRISE_TEST_ADMIN_DSN=make_conninfo(
                    host="127.0.0.1",
                    port=int(db.split(":")[1]),
                    user="syndra_preview_admin",
                    password=env["SYNDRA_DB_ADMIN_PASSWORD"],
                    dbname="syndra",
                ),
            )
            for kind in ["oidc", "saml"]:
                state["phase"] = kind
                options = ["--saml"] if kind == "saml" else []
                result = cmd(
                    sys.executable,
                    "-m",
                    "scripts.enterprise_identity_acceptance",
                    *options,
                    "--output",
                    str(out / (kind + ".json")),
                    env=env,
                    timeout=125,
                )
                report = json.loads(result)
                if not (
                    report["source_commit"] == state["revision"]
                    and report["pkce_s256"] is True
                    and report["signed_in"] is True
                    and report["logout"] is True
                    and (kind != "saml" or report["saml_round_trip"] is True)
                ):
                    raise ValueError("Incomplete identity evidence")
                state[kind] = report
        finally:
            cmd(*compose, "down", "--remove-orphans", "--volumes", env=env, timeout=140)


def kubernetes(out, state, images, helm_archive):
    if (
        os.name != "nt"
        or not helm_archive
        or hashlib.sha256(helm_archive.read_bytes()).hexdigest() != HELM_WINDOWS_ZIP
    ):
        raise ValueError("Require the pinned Windows Helm release")
    helm = out / "helm.exe"
    with ZipFile(helm_archive) as z:
        helm.write_bytes(z.read("windows-amd64/helm.exe"))
    namespace = "syndra-candidate-" + secrets.token_hex(5)
    if (
        Path.home() / ".minikube" / "profiles" / namespace
    ).exists() or namespace in cmd(
        "docker", "ps", "-a", "--format", "{{.Names}}"
    ).splitlines():
        raise RuntimeError("Namespace in use")
    state.update(namespace=namespace, helm=cmd(str(helm), "version", "--short"))
    (out / "started.json").write_text(json.dumps(state, indent=2), encoding="utf-8")
    revision = state["revision"]
    # Only this CLI process and its children use the disposable configuration.
    kube.CONTEXT = namespace
    os.environ.update(
        MINIKUBE_HOME=str(out / "minikube"),
        KUBECONFIG=str(out / "kubeconfig"),
        HELM_CACHE_HOME=str(out / "helm-cache"),
        HELM_CONFIG_HOME=str(out / "helm-config"),
        HELM_DATA_HOME=str(out / "helm-data"),
    )
    tags = {}
    started = False
    try:
        for role, source in images.items():
            alias = f"syndra-enterprise-{role}:qual-{revision[:8]}"
            if (
                alias
                in cmd(
                    "docker", "image", "ls", "--format", "{{.Repository}}:{{.Tag}}"
                ).splitlines()
            ):
                raise RuntimeError("Tag already in use")
            cmd("docker", "image", "tag", source, alias)
            tags[alias] = state[role]
        state["phase"] = "create"
        started = True
        cmd(
            "minikube",
            "start",
            "-p",
            namespace,
            "--driver=docker",
            "--cpus=4",
            "--memory=4096",
            "--cni=calico",
            "--listen-address=127.0.0.1",
            "--wait-timeout=5m",
            timeout=560,
        )
        state["phase"] = "verify"
        doc = json.loads(
            cmd(
                "kubectl",
                "--context",
                namespace,
                "config",
                "view",
                "--minify",
                "-o",
                "json",
            )
        )
        if len(doc["clusters"]) != 1 or not re.fullmatch(
            "https://(localhost|127[.]0[.]0[.]1):[0-9]{2,5}",
            doc["clusters"][0]["cluster"]["server"],
        ):
            raise RuntimeError("Loopback required")
        state["report"] = kube.qualify(str(helm), revision, fresh_local=True)
    finally:
        if started:
            cmd("minikube", "delete", "-p", namespace, timeout=130)
        for ref, ident in tags.items():
            if cmd("docker", "image", "inspect", ref, "--format", "{{.Id}}") == ident:
                cmd("docker", "image", "rm", ref)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("fixture", choices=["images", "identity", "kubernetes"])
    p.add_argument("--candidate", required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--helm-archive", type=Path)
    args = p.parse_args()
    if not __debug__ or os.getenv("DOCKER_HOST") or os.getenv("DOCKER_CONTEXT"):
        p.error("Use assertions and the default local Docker context")
    out = args.output.resolve()
    if not out.is_relative_to((ROOT / ".tmp").resolve()):
        p.error("Use a fresh private directory under .tmp")
    out.mkdir(parents=True, exist_ok=False)
    state = {
        "revision": args.candidate,
        "fixture": args.fixture,
        "phase": "inputs",
        "result": "FAIL",
    }
    start = time.monotonic()
    try:
        if args.fixture == "images":
            state["inputs"] = preflight(args.candidate)
            build(args.candidate, out, state["inputs"])
        images = inspect_inputs(args.candidate, state)
        if args.fixture == "identity":
            identity(out, state, images)
        elif args.fixture == "kubernetes":
            kubernetes(out, state, images, args.helm_archive)
        state["phase"] = "complete"
        state["result"] = "PASS"
    except (
        OSError,
        RuntimeError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
    ) as exc:
        state["error"] = type(exc).__name__
    finally:
        state["duration_seconds"] = round(time.monotonic() - start, 3)
        (out / "summary.json").write_text(
            json.dumps(state, indent=2, sort_keys=True), encoding="utf-8"
        )
        print(state["phase"], state["result"])
    return int(state["result"] != "PASS")


if __name__ == "__main__":
    sys.exit(main())
