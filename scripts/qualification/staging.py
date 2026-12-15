"""Render review inputs only. Never contacts a cluster, cloud, IdP or target."""

from __future__ import annotations

import argparse
import ipaddress
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .external import Wire, append, canonical, decode, digest, read

Label = Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,28}[a-z0-9]$")]
DNS = Annotated[str, Field(pattern=r"^[a-z0-9.-]{3,180}$")]


class Site(Wire):
    version: Literal["syndra-staging-v1"]
    release: Label
    namespace: Label
    domain: DNS
    zones: list[Label] = Field(min_length=3, max_length=3)
    tenants: list[
        Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")]
    ] = Field(min_length=2, max_length=2)
    service_image: str = Field(
        pattern=r"^[a-z0-9.-]+/[a-z0-9._/-]+@sha256:[a-f0-9]{64}$"
    )
    databases: str
    applications: str
    identity: str
    ingress_class: Label
    ingress_namespace: Label
    ingress_label: Label

    @model_validator(mode="after")
    def separated(self):
        scopes = (self.databases, self.applications, self.identity)
        nets = [ipaddress.IPv4Network(n) for n in scopes]
        private = [
            ipaddress.IPv4Network(n)
            for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
        ]
        if (
            len(set(self.zones)) != 3
            or len(set(self.tenants)) != 2
            or len(self.domain.split(".")) < 2
            or any(
                not p or len(p) > 63 or p.startswith("-") or p.endswith("-")
                for p in self.domain.split(".")
            )
            or any(
                n.prefixlen < 16 or not any(n.subnet_of(r) for r in private)
                for n in nets
            )
            or nets[0].num_addresses < 8
            or nets[1].num_addresses < 8
            or any(
                component in ("", ".", "..")
                for component in self.service_image.split("/")
            )
            or any(n.overlaps(other) for i, n in enumerate(nets) for other in nets[:i])
        ):
            raise ValueError(
                "Review separate private networks, zone IDs, tenants and DNS"
            )
        return self


def etcd(site, member):
    fqdn = f"{member}.{site.domain}"
    tls = {
        "cert-file": "/etc/syndra/etcd/cert.pem",
        "key-file": "/etc/syndra/etcd/key.pem",
        "trusted-ca-file": "/etc/syndra/etcd/ca.pem",
        "client-cert-auth": True,
    }
    return {
        "name": member,
        "data-dir": "/var/lib/etcd",
        "listen-client-urls": "https://0.0.0.0:2379",
        "advertise-client-urls": f"https://{fqdn}:2379",
        "listen-peer-urls": "https://0.0.0.0:2380",
        "initial-advertise-peer-urls": f"https://{fqdn}:2380",
        "initial-cluster": ",".join(
            f"dcs{i}=https://dcs{i}.{site.domain}:2380" for i in range(1, 4)
        ),
        "initial-cluster-state": "new",
        "initial-cluster-token": f"{site.release}-bootstrap",
        "client-transport-security": tls,
        "peer-transport-security": {
            k: v.replace("/etcd/", "/peers/") if isinstance(v, str) else v
            for k, v in tls.items()
        },
    }


def patroni(site, member):
    tls = "/etc/syndra/pki"
    host = member + "." + site.domain
    peer = {
        "cafile": f"{tls}/ca.pem",
        "certfile": f"{tls}/peer.pem",
        "keyfile": f"{tls}/peer-key.pem",
    }
    sql = {
        "fsync": "on",
        "synchronous_commit": "remote_apply",
        "ssl": "on",
        "ssl_cert_file": f"{tls}/postgres.pem",
        "ssl_key_file": f"{tls}/postgres-key.pem",
        "ssl_ca_file": f"{tls}/ca.pem",
        "password_encryption": "scram-sha-256",
        "archive_mode": "on",
        "archive_timeout": "300s",
        "archive_command": "/usr/bin/pgbackrest --stanza=syndra archive-push %p",
        "restore_command": "/usr/bin/pgbackrest --stanza=syndra archive-get %f %p",
    }
    return {
        "scope": site.release,
        "name": member,
        "namespace": "/syndra/",
        "watchdog": {
            "mode": "required",
            "device": "/dev/watchdog",
            "safety_margin": -1,
        },
        "restapi": {
            "listen": "0.0.0.0:8008",
            "connect_address": f"{host}:8008",
            "verify_client": "required",
            **peer,
        },
        "ctl": {**peer, "insecure": False},
        "etcd3": {
            "protocol": "https",
            "hosts": [f"dcs{i}.{site.domain}:2379" for i in range(1, 4)],
            "cacert": "/etc/syndra/etcd/ca.pem",
            "cert": f"{tls}/dcs.pem",
            "key": f"{tls}/dcs-key.pem",
        },
        "bootstrap": {
            "dcs": {
                "ttl": 40,
                "loop_wait": 5,
                "retry_timeout": 5,
                "check_timeline": True,
                "failsafe_mode": False,
                "synchronous_mode": True,
                "synchronous_mode_strict": True,
                "synchronous_node_count": 1,
                "postgresql": {
                    "use_pg_rewind": True,
                    "use_slots": True,
                    "parameters": sql,
                },
            },
            "initdb": [{"encoding": "UTF8"}, "data-checksums"],
            "pg_hba": [
                "local all all peer",
                "host all postgres 127.0.0.1/32 scram-sha-256",
                f"hostssl replication syndra_ha_replicator {site.databases} scram-sha-256",
                f"hostssl all postgres {site.databases} scram-sha-256",
                f"hostssl syndra syndra_enterprise_service {site.applications} scram-sha-256",
            ],
        },
        "postgresql": {
            "data_dir": "/var/lib/postgresql/patroni",
            "listen": "0.0.0.0:5432",
            "connect_address": f"{host}:5432",
            "authentication": {
                "superuser": {"username": "postgres"},
                "replication": {
                    "username": "syndra_ha_replicator",
                    "sslmode": "verify-full",
                    "sslrootcert": f"{tls}/ca.pem",
                },
            },
        },
    }


def application(site):
    values = {
        "databaseDurability": "remote_apply",
        "api": {
            "image": site.service_image,
            "replicas": 2,
            "admission": "fixed",
            "existingSecret": "syndra-service-db",
            "dsnKey": "dsn",
        },
        "worker": {"enabled": True, "replicas": 2, "tenants": ",".join(site.tenants)},
        "migration": {"enabled": False},
        "studio": {"enabled": False},
        "oidc": {
            "issuer": f"https://id.{site.domain}",
            "audience": site.release,
            "jwksUrl": f"https://id.{site.domain}/.well-known/jwks.json",
        },
        "network": {
            "databaseCIDR": site.databases,
            "identityCIDR": site.identity,
            "ingressNamespace": site.ingress_namespace,
            "ingressPodLabels": {"app.kubernetes.io/name": site.ingress_label},
        },
    }
    outputs = {"values.json": values}
    for kind in ("api", "worker"):
        name = f"{site.release}-syndra-{kind}"
        labels = {
            "app.kubernetes.io/name": "syndra-enterprise",
            "app.kubernetes.io/instance": site.release,
            "app.kubernetes.io/component": kind,
        }
        placement = {
            "affinity": {
                "nodeAffinity": {
                    "requiredDuringSchedulingIgnoredDuringExecution": {
                        "nodeSelectorTerms": [
                            {
                                "matchExpressions": [
                                    {
                                        "key": "topology.kubernetes.io/zone",
                                        "operator": "In",
                                        "values": site.zones,
                                    }
                                ]
                            }
                        ],
                    }
                }
            },
            "topologySpreadConstraints": [
                {
                    "topologyKey": "topology.kubernetes.io/zone",
                    "minDomains": 3,
                    "maxSkew": 1,
                    "whenUnsatisfiable": "DoNotSchedule",
                    "labelSelector": {"matchLabels": labels},
                }
            ],
        }
        outputs[f"{kind}-patch.json"] = {"spec": {"template": {"spec": placement}}}
        outputs[f"{kind}-pdb.json"] = {
            "apiVersion": "policy/v1",
            "kind": "PodDisruptionBudget",
            "metadata": {"name": name, "namespace": site.namespace},
            "spec": {"minAvailable": 1, "selector": {"matchLabels": labels}},
        }
    endpoint = f"api.{site.domain}"
    outputs["ingress.json"] = {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "Ingress",
        "metadata": {"name": site.release, "namespace": site.namespace},
        "spec": {
            "ingressClassName": site.ingress_class,
            "tls": [{"hosts": [endpoint], "secretName": "syndra-tls"}],
            "rules": [
                {
                    "host": endpoint,
                    "http": {
                        "paths": [
                            {
                                "path": "/",
                                "pathType": "Prefix",
                                "backend": {
                                    "service": {
                                        "name": f"{site.release}-syndra-api",
                                        "port": {"number": 8080},
                                    }
                                },
                            }
                        ]
                    },
                }
            ],
        },
    }
    return outputs


def connector_roles(site):
    """Separate, opt-in permissions for a named staging target outside the app."""
    namespace = site.namespace + "-target"
    group = "rbac.authorization.k8s.io"
    items = []
    for identity, verb in (("observer", "get"), ("writer", "patch")):
        name = site.release + "-" + identity
        metadata = {"namespace": namespace, "name": name}
        items.extend(
            [
                {
                    "apiVersion": "v1",
                    "kind": "ServiceAccount",
                    "metadata": metadata,
                    "automountServiceAccountToken": False,
                },
                {
                    "apiVersion": group + "/v1",
                    "kind": "Role",
                    "metadata": metadata,
                    "rules": [
                        {
                            "apiGroups": ["apps"],
                            "resources": ["deployments"],
                            "resourceNames": [site.release + "-probe"],
                            "verbs": [verb],
                        }
                    ],
                },
                {
                    "apiVersion": group + "/v1",
                    "kind": "RoleBinding",
                    "metadata": metadata,
                    "subjects": [{"kind": "ServiceAccount", **metadata}],
                    "roleRef": {"apiGroup": group, "kind": "Role", "name": name},
                },
            ]
        )
    return {"apiVersion": "v1", "kind": "List", "items": items}


def render(site, output):
    output.mkdir(mode=0o700, parents=True)
    documents = application(site)
    documents["target-roles.json"] = connector_roles(site)
    for i in range(1, 4):
        documents[f"dcs{i}.json"] = etcd(site, f"dcs{i}")
        documents[f"pg{i}.json"] = patroni(site, f"pg{i}")
    for name, data in documents.items():
        append(output / name, canonical(data))
    inventory = {
        "state": "BLOCKED",
        "kind": "offline-render",
        "site_sha256": digest(canonical(site.model_dump())),
        "placement": {
            zone: [f"pg{i}", f"dcs{i}"] for i, zone in enumerate(site.zones, 1)
        },
        "files": {name: digest(canonical(obj)) for name, obj in documents.items()},
    }
    append(output / "inventory.json", canonical(inventory))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        render(Site.model_validate(decode(read(args.site))), args.output)
    except (ValueError, OSError, RecursionError) as exc:
        parser.error(f"Render refused ({type(exc).__name__})")


if __name__ == "__main__":
    main()
