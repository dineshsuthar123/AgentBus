"""Exercise two owned cells and their router against real PostgreSQL and API containers."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
from collections import Counter
from ipaddress import IPv4Network, ip_network
from pathlib import Path
from secrets import token_hex, token_urlsafe
from tempfile import TemporaryDirectory
from time import monotonic, sleep

import httpx

from .enterprise_cells import parse, render

ROOT = Path(__file__).resolve().parents[1]


def docker(*args: str, env: dict[str, str], tolerate_failure: bool = False) -> str:
    result = subprocess.run(["docker", *args], cwd=ROOT, env=env, check=False, capture_output=True, text=True, timeout=180)
    if result.returncode and not tolerate_failure:
        raise RuntimeError(f"Docker {args[0]} failed: {result.stderr[-1000:]}")
    return result.stdout.strip()


def unused_subnets(environment: dict[str, str], count: int) -> tuple[IPv4Network, ...]:
    ids = docker("network", "ls", "-q", env=environment).splitlines()
    networks = json.loads(docker("network", "inspect", *ids, env=environment))
    taken = [
        ip_network(entry["Subnet"])
        for network in networks for entry in network["IPAM"]["Config"] or []
        if "Subnet" in entry and ":" not in entry["Subnet"]
    ]
    available = []
    for candidate in IPv4Network("10.241.0.0/16").subnets(new_prefix=28):
        if all(not candidate.overlaps(subnet) for subnet in taken):
            available.append(candidate)
            if len(available) == count:
                return tuple(available)
    raise RuntimeError("No free private CIDR range for the disposable cell fixture")


def owner(token: str, hostname: str) -> dict:
    return {"Host": hostname, "Authorization": f"Bearer {token}"}


def check_identity(http, headers, tenant):
    response = http.get("/v1/me", headers=headers)
    response.raise_for_status()
    assert response.json()["tenant_id"] == tenant


async def mixed_pressure(base: str, east: dict, west: dict, west_tenant: str) -> dict:
    async with httpx.AsyncClient(base_url=base, trust_env=False, timeout=10,
                                 limits=httpx.Limits(max_connections=160)) as http:
        async def probe_west():
            return [await http.get("/v1/me", headers=west) for _ in range(16)]

        wave = [http.get("/v1/observability/summary", headers=east) for _ in range(128)]
        wave.append(probe_west())
        wave.append(http.put("/v1/security/lockdown", headers=east, json={"enabled": True, "reason": "cell fixture"}))
        started = monotonic()
        results = await asyncio.gather(*wave)
        elapsed = round(monotonic() - started, 3)
    eastern = results[:128]
    western = results[-2]
    assert all(item.status_code == 200 and item.json()["tenant_id"] == west_tenant for item in western)
    assert results[-1].status_code == 200, results[-1].text
    assert all(item.status_code in (200, 429) for item in eastern)
    return {"east_statuses": dict(Counter(str(item.status_code) for item in eastern)),
            "west_successes": len(western), "east_lockdown": True, "elapsed_seconds": elapsed}


async def observe_outage(base: str, east: dict, west: dict, west_tenant: str) -> dict:
    async with httpx.AsyncClient(base_url=base, trust_env=False, timeout=8) as http:
        async def check_east():
            async def request(path):
                try:
                    return (await http.get(path, headers=east)).status_code
                except httpx.TimeoutException:
                    return "timeout"

            health, readiness, identity = await asyncio.gather(*map(request, ("/healthz", "/readyz", "/v1/me")))
            return {"healthz": health, "readyz": readiness, "protected_identity": identity}

        async def check_west():
            times = []
            for _ in range(16):
                started = monotonic()
                reply = await http.get("/v1/me", headers=west)
                assert reply.status_code == 200 and reply.json()["tenant_id"] == west_tenant
                times.append(round((monotonic() - started) * 1000, 3))
            return times

        eastern, western = await asyncio.gather(check_east(), check_west())
        assert eastern["readyz"] in (502, 503, 504, "timeout"), eastern
        assert eastern["protected_identity"] in (502, 503, 504, "timeout"), eastern
        return {"east": eastern, "west_successful": len(western), "west_max_ms": max(western)}


def wait_for_cell(http, hostname):
    deadline = monotonic() + 15
    while monotonic() < deadline:
        try:
            if http.get("/readyz", headers={"Host": hostname}, timeout=3).status_code == 200:
                return
        except httpx.TransportError:
            pass
        sleep(0.25)
    raise RuntimeError(f"Cell did not become ready for {hostname}")


def qualify(service_image: str, studio_image: str, port: int, admission: str) -> dict:
    namespace = "syndra-cell-lab-" + token_hex(3)
    template = json.loads((ROOT / "deploy/cells/preview.json").read_text(encoding="utf-8"))
    layout = parse({**template, "namespace": namespace})
    east, west = layout.cells
    east_tenant, east_host = next(iter(east.tenants.items()))
    west_tenant, west_host = next(iter(west.tenants.items()))
    environment = {key: value for key, value in os.environ.items() if not key.startswith(("SYNDRA_", "OTEL_"))}
    environment.update(SYNDRA_CELL_SERVICE_IMAGE=service_image, SYNDRA_CELL_STUDIO_IMAGE=studio_image,
                       SYNDRA_ENTERPRISE_ADMISSION=admission)
    base = f"http://127.0.0.1:{port}"
    with TemporaryDirectory(prefix="syndra-cells-") as directory:
        origin = Path(directory)
        output = origin / "deployment"
        subnets = unused_subnets(environment, 11)
        render(layout, output, port, private_subnets=subnets[:9])
        networks = []
        cell_commands = {}
        router = ("compose", "-p", f"{namespace}-router", "-f", str(output / "router.compose.json"))
        try:
            tokens = {}
            for cell, subnet in zip(layout.cells, subnets[9:]):
                network = layout.network(cell)
                docker("network", "create", "--internal", "--subnet", str(subnet),
                       "--label", "syndra.disposable=cell-acceptance", network,
                       env=environment)
                networks.append(network)
                env_file = origin / f"{cell.name}.env"
                env_file.write_text(f"SYNDRA_DB_ADMIN_PASSWORD={token_urlsafe(32)}\n"
                                    f"SYNDRA_DB_SERVICE_PASSWORD={token_urlsafe(32)}\n"
                                    f"SYNDRA_IDENTITY_PASSWORD={token_urlsafe(32)}\n", encoding="utf-8")
                command = ("compose", "-p", layout.project(cell), "--env-file", str(env_file),
                           "-f", "deploy/compose/compose.yaml", "-f", str(output / f"{cell.name}.override.yaml"))
                cell_commands[cell.name] = command
                docker(*command, "up", "-d", "--no-build", "--wait", "db", "migrate", "api", "studio", "worker",
                       env=environment)
                for tenant in cell.tenants:
                    result = docker(*command, "run", "--rm", "--no-deps", "-T", "migrate", "agentbus.enterprise",
                                    "bootstrap", "--tenant", tenant, "--name", tenant, "--principal", "cell-owner",
                                    env=environment)
                    tokens[tenant] = json.loads(result)["credential"]["token"]

            docker(*router, "up", "-d", "--no-build", "router", env=environment)
            credentials = {east.name: owner(tokens[east_tenant], east_host), west.name: owner(tokens[west_tenant], west_host)}
            with httpx.Client(base_url=base, trust_env=False, timeout=12) as http:
                wait_for_cell(http, east_host)
                wait_for_cell(http, west_host)
                check_identity(http, credentials[east.name], east_tenant)
                check_identity(http, credentials[west.name], west_tenant)
                misplaced = http.get("/v1/me", headers=owner(tokens[east_tenant], west_host))
                assert misplaced.status_code == 401
                assert http.get("/v1/me", headers=owner(tokens[west_tenant], east_host)).status_code == 401
                assert http.get("/v1/me", headers=owner(tokens[east_tenant], "unknown.cells.invalid")).status_code == 404
                pressure = asyncio.run(mixed_pressure(base, credentials[east.name], credentials[west.name], west_tenant))
                if admission != "off":
                    assert pressure["east_statuses"].get("429", 0) > 0, pressure

                # Each transit network contains only its own Studio and the shared router.
                for cell in layout.cells:
                    inspection = json.loads(docker("network", "inspect", layout.network(cell), env=environment))[0]
                    expected = {f"{layout.project(cell)}-studio-1", f"{namespace}-router-router-1"}
                    assert {item["Name"] for item in inspection["Containers"].values()} == expected
                    assert inspection["Internal"] is True

                command = cell_commands[east.name]
                outages = {}
                for component in ("api", "db"):
                    docker(*command, "stop", component, env=environment)
                    assert not docker(*command, "ps", "--status", "running", "-q", component, env=environment)
                    outages[component] = asyncio.run(
                        observe_outage(base, credentials[east.name], credentials[west.name], west_tenant)
                    )
                    docker(*command, "up", "-d", "--no-build", "--wait", "db", "migrate", "api", "studio", "worker",
                           env=environment)
                    wait_for_cell(http, east_host)
                    check_identity(http, credentials[east.name], east_tenant)
                docker(*command, "up", "-d", "--no-build", "--wait", "--scale", "api=2", "--scale", "worker=2",
                       "db", "migrate", "api", "studio", "worker", env=environment)
                wait_for_cell(http, east_host)
                check_identity(http, credentials[east.name], east_tenant)
                check_identity(http, credentials[west.name], west_tenant)
                assert http.get("/v1/security/lockdown", headers=credentials[east.name]).json()["enabled"] is True
                assert http.get("/v1/security/lockdown", headers=credentials[west.name]).json()["enabled"] is False

            replicas = {}
            for cell in layout.cells:
                cmd = cell_commands[cell.name]
                replicas[cell.name] = {
                    name: len(docker(*cmd, "ps", "--status", "running", "-q", name, env=environment).splitlines())
                    for name in ("api", "worker")
                }
            assert replicas == {"east": {"api": 2, "worker": 2}, "west": {"api": 1, "worker": 1}}, replicas

            images = {}
            for role, reference in (("api", service_image), ("studio", studio_image)):
                info = json.loads(docker("image", "inspect", reference, env=environment))[0]
                images[role] = {"id": info["Id"], "revision": info["Config"]["Labels"]["org.opencontainers.image.revision"]}
            return {"profile": "two-compose-cells", "images": images, "admission": admission, "replicas": replicas,
                    "independent_transit_networks": True, "wrong_cell_credentials_denied": True,
                    "unknown_tenant_host_denied": True, "west_healthy_during_east_outage": True,
                    "east_lockdown_persisted_after_restart": True, "pressure": pressure, "outages": outages,
                    "shared_dependencies": ["router", "Docker engine", "physical host"]}
        finally:
            docker(*router, "down", "--remove-orphans", env=environment, tolerate_failure=True)
            for command in cell_commands.values():
                docker(*command, "down", "--remove-orphans", "-v", env=environment, tolerate_failure=True)
            for network in networks:
                docker("network", "rm", network, env=environment, tolerate_failure=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--service-image", required=True)
    parser.add_argument("--studio-image", required=True)
    parser.add_argument("--admission", choices=("off", "fixed", "adaptive"), default="fixed")
    parser.add_argument("--port", type=int, default=17985)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = qualify(args.service_image, args.studio_image, args.port, args.admission)
    report = json.dumps(result, indent=2, sort_keys=True) + "\n"
    args.output.write_text(report, encoding="utf-8")
    print(report, end="")


if __name__ == "__main__":
    main()
