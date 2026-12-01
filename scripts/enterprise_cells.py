"""Render independent Compose cells and a static tenant-host router."""
from __future__ import annotations

import argparse
import json
import re
from dataclasses import dataclass
from ipaddress import IPv4Network
from pathlib import Path

_SLUG = r"[a-z][a-z0-9-]{0,22}[a-z0-9]"
_TENANT = r"[a-z][a-z0-9-]{0,62}"
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_BASE_NETWORKS = ("front", "data", "proxy", "integrations")


@dataclass(frozen=True)
class Cell:
    name: str
    tenants: dict[str, str]


@dataclass(frozen=True)
class Layout:
    namespace: str
    cells: tuple[Cell, ...]

    def project(self, cell: Cell) -> str:
        return f"{self.namespace}-{cell.name}"

    def network(self, cell: Cell) -> str:
        return f"{self.project(cell)}-ingress"

    @staticmethod
    def alias(cell: Cell) -> str:
        return f"studio-{cell.name}"


def _unique_items(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate field in cell manifest")
    return result


def parse(data: dict) -> Layout:
    if not isinstance(data, dict) or set(data) != {"version", "namespace", "cells"} or type(data["version"]) is not int or data["version"] != 1:
        raise ValueError("Expected cell manifest version 1")
    namespace = data["namespace"]
    if not isinstance(namespace, str) or re.fullmatch(_SLUG, namespace) is None:
        raise ValueError("Invalid deployment namespace")
    entries = data["cells"]
    if not isinstance(entries, list) or not 1 <= len(entries) <= 32:
        raise ValueError("Expected between one and 32 cells")
    cells = []
    cell_names, tenant_names, hosts = set(), set(), set()
    for row in entries:
        if not isinstance(row, dict) or set(row) != {"id", "tenants"}:
            raise ValueError("Invalid cell entry")
        name, tenants = row["id"], row["tenants"]
        if not isinstance(name, str) or re.fullmatch(_SLUG, name) is None or name in cell_names or name in {"front", "router"}:
            raise ValueError("Invalid or duplicate cell identifier")
        if not isinstance(tenants, dict) or not 1 <= len(tenants) <= 256:
            raise ValueError("Expected between one and 256 tenant assignments per cell")
        for tenant, host in tenants.items():
            if not isinstance(tenant, str) or re.fullmatch(_TENANT, tenant) is None or tenant in tenant_names:
                raise ValueError("Invalid or duplicate tenant assignment")
            if (not isinstance(host, str) or len(host) > 253 or "." not in host
                    or not all(re.fullmatch(_LABEL, label) for label in host.split(".")) or host in hosts):
                raise ValueError("Invalid or duplicate tenant hostname")
            tenant_names.add(tenant)
            hosts.add(host)
        cell_names.add(name)
        cells.append(Cell(name, dict(tenants)))
    return Layout(namespace, tuple(cells))


def router_configuration(layout: Layout) -> str:
    assignments = "\n".join(
        f"        {host} http://{layout.alias(cell)}:8081;"
        for cell in layout.cells for host in sorted(cell.tenants.values())
    )
    return """pid /tmp/nginx.pid;
error_log /dev/stderr warn;
events { worker_connections 2048; }
http {
    access_log off;
    server_tokens off;
    resolver 127.0.0.11 valid=2s ipv6=off;
    client_body_temp_path /tmp/client;
    proxy_temp_path /tmp/proxy;
    fastcgi_temp_path /tmp/fastcgi;
    uwsgi_temp_path /tmp/uwsgi;
    scgi_temp_path /tmp/scgi;
    map $host $syndra_cell {
        default "";
""" + assignments + """
    }
    server {
        listen 8081 default_server;
        server_name _;
        client_max_body_size 1m;
        if ($syndra_cell = "") { return 404; }

        location / {
            proxy_pass $syndra_cell$request_uri;
            proxy_http_version 1.1;
            proxy_set_header Host $host;
            proxy_set_header Connection "";
            proxy_set_header X-Forwarded-For $remote_addr;
            proxy_set_header X-Forwarded-Host "";
            proxy_set_header X-Forwarded-Proto "";
            proxy_buffering off;
            proxy_connect_timeout 2s;
            proxy_read_timeout 65s;
            proxy_next_upstream off;
            proxy_redirect off;
            error_page 502 504 = @cell_unavailable;
        }
        location @cell_unavailable {
            default_type application/json;
            add_header Cache-Control no-store always;
            return 503 '{"detail":"Assigned cell unavailable"}';
        }
    }
}
"""


def cell_override(layout: Layout, cell: Cell, private_subnets: tuple[IPv4Network, ...] = ()) -> str:
    base = f"""services:
  migrate:
    image: ${{SYNDRA_CELL_SERVICE_IMAGE:?Set a cell service image}}
  api:
    image: ${{SYNDRA_CELL_SERVICE_IMAGE:?Set a cell service image}}
    environment:
      SYNDRA_ENTERPRISE_ADMISSION: ${{SYNDRA_ENTERPRISE_ADMISSION:-off}}
  worker:
    image: ${{SYNDRA_CELL_SERVICE_IMAGE:?Set a cell service image}}
    environment:
      SYNDRA_ENTERPRISE_WORKER_TENANTS: {",".join(sorted(cell.tenants))}
  studio:
    image: ${{SYNDRA_CELL_STUDIO_IMAGE:?Set a cell Studio image}}
    ports: !reset []
    networks:
      cell-ingress:
        aliases: [{layout.alias(cell)}]
networks:
  cell-ingress:
    name: {layout.network(cell)}
    external: true
"""
    for network, subnet in zip(_BASE_NETWORKS, private_subnets):
        base += f"  {network}:\n    ipam:\n      config: [{{subnet: {subnet}}}]\n"
    return base


def render(layout: Layout, output: Path, port: int, *,
           private_subnets: tuple[IPv4Network, ...] = ()) -> None:
    if not 1024 <= port <= 65535:
        raise ValueError("Use a loopback router port from 1024 to 65535")
    output.mkdir(parents=True, exist_ok=False)
    config = output / "router.conf"
    config.write_text(router_configuration(layout), encoding="utf-8")
    if private_subnets and len(private_subnets) != 1 + len(_BASE_NETWORKS) * len(layout.cells):
        raise ValueError("Expected one explicit subnet per Compose network")
    front = {"ipam": {"config": [{"subnet": str(private_subnets[0])}]}} if private_subnets else {}
    networks = {cell.name: {"name": layout.network(cell), "external": True} for cell in layout.cells}
    router = {
        "services": {
            "router": {
                "image": "${SYNDRA_CELL_STUDIO_IMAGE:?Set the Studio-compatible router image}",
                "command": ["-c", "/etc/nginx/nginx.conf", "-g", "daemon off;"],
                "read_only": True,
                "cap_drop": ["ALL"],
                "security_opt": ["no-new-privileges:true"],
                "tmpfs": ["/tmp:size=32m,mode=1777,nosuid,nodev,noexec"],
                "mem_limit": "96m",
                "pids_limit": 32,
                "ports": [f"127.0.0.1:{port}:8081"],
                "networks": ["front", *networks],
                "volumes": [{"type": "bind", "source": "./router.conf", "target": "/etc/nginx/nginx.conf", "read_only": True}],
            },
        },
        "networks": {"front": front, **networks},
    }
    (output / "router.compose.json").write_text(json.dumps(router, indent=2) + "\n", encoding="utf-8")
    for number, cell in enumerate(layout.cells):
        offset = 1 + number * len(_BASE_NETWORKS)
        chosen = private_subnets[offset:offset + len(_BASE_NETWORKS)]
        (output / f"{cell.name}.override.yaml").write_text(cell_override(layout, cell, chosen), encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--port", type=int, default=17985)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    layout = parse(json.loads(args.manifest.read_text(encoding="utf-8"), object_pairs_hook=_unique_items))
    render(layout, args.output, args.port)


if __name__ == "__main__":
    main()
