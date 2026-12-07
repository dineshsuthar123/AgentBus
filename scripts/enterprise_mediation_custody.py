"""Publish and independently read the owned invoice evidence through the existing audit witness."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
from zipfile import ZIP_DEFLATED, ZipFile

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from agentbus.enterprise.audit_archive import LocalAuditArchive, canonical_json
from agentbus.enterprise.audit_witness_remote import READ_TOKEN_ENV
from .enterprise_audit_checkpoint_benchmark import Witness
from .enterprise_mediation_evidence import require


EVIDENCE_FILES = (
    "expected-review.json", "review-profile.json", "review.json", "lockdown.json", "export.json",
    "studio-audit-export.json", "action-receipt.json", "target-history.json", "target-restart.json",
    "dispatch-checkpoint.json", "final-checkpoint.json", "inventory.json", "result.json",
    "trust/registry.json", "trust/witness-ca.pem",
)


def publish(witness: Witness, output: Path, label: str, previous_size: int, run) -> dict:
    report = json.loads(run(
        sys.executable, "-m", "agentbus.enterprise.audit_merkle_worker", "once", *witness.common,
        "--origin", witness.origin, "--ca-file", str(witness.root / "tls.pem"), "--archive", str(witness.archive),
        "--max-lag", "600", env=witness.env,
    ))
    publication = report["publication"]
    require(publication is not None and report["published_size"] == report["committed_size"]
            == publication["tree_size"] > previous_size,
            "The owned witness did not publish the complete expected interval")
    checkpoint = witness.head()
    require(checkpoint.tree_size == publication["tree_size"], "Witness head and complete archive publication differ")
    (output / f"{label}-checkpoint.json").write_bytes(canonical_json(checkpoint.model_dump(mode="json")))
    return {
        "first_sequence": previous_size + 1,
        "last_sequence": checkpoint.tree_size,
        "digest": publication["archive_digest"],
    }


def verify_and_export(witness: Witness, output: Path, segments: list[dict], environment: dict, run) -> dict:
    inventory = {"version": 1, "tenant_id": witness.tenant, "witness_stream": witness.witness_id, "segments": segments}
    raw = canonical_json(inventory)
    inventory_hash = hashlib.sha256(raw).hexdigest()
    (output / "inventory.json").write_bytes(raw)
    archive = LocalAuditArchive(witness.archive)
    (output / "archive").mkdir()
    for segment in segments:
        address = segment["digest"]
        (output / "archive" / f"{address}.json").write_bytes(archive.read(address))
    trust = output / "trust"
    trust.mkdir()
    registry = witness.root / "registry.json"
    tls = witness.root / "tls.pem"
    shutil.copyfile(registry, trust / "registry.json")
    shutil.copyfile(tls, trust / "witness-ca.pem")
    checkpoint = output / "final-checkpoint.json"
    env = {**environment, READ_TOKEN_ENV: witness.witness_env[READ_TOKEN_ENV]}

    def command(directory=output, *, pin=inventory_hash, public=registry, store=None, live=True):
        args = [sys.executable, "-m", "scripts.enterprise_mediation_evidence", str(directory),
                "--registry", str(public), "--checkpoint", str(checkpoint), "--inventory-sha256", pin]
        if store is not None:
            args += ["--archive", str(store)]
        if live:
            args += ["--witness-origin", witness.origin, "--witness-ca", str(tls)]
        return args

    result = json.loads(run(*command(store=witness.archive), env=env, timeout=30))
    require(result["signature_checked"] and result["witness_checked"] and result["archive_readback_checked"],
            "Live custody verification did not verify all evidence")
    portable = json.loads(run(*command(live=False), env=environment, timeout=30))
    require(portable["signed_head"] == result["signed_head"] and portable["archive_readback_checked"],
            "The portable bundle does not reproduce the verified archive")

    def rejected(args: list[str], expected_error: str) -> bool:
        denial = subprocess.run(args, env=env, encoding="utf-8", capture_output=True, check=False, timeout=30)
        require(denial.returncode == 1 and not denial.stdout.strip() and expected_error in denial.stderr,
                f"The negative custody check did not fail at {expected_error}")
        return True

    altered = witness.root / "missing-inventory-range"
    altered.mkdir()
    for filename in ("expected-review.json", "review-profile.json", "action-receipt.json", "target-history.json",
                     "target-restart.json", "studio-audit-export.json"):
        shutil.copyfile(output / filename, altered / filename)
    truncated = canonical_json({**inventory, "segments": segments[1:]})
    (altered / "inventory.json").write_bytes(truncated)
    missing_range = rejected(command(altered, pin=hashlib.sha256(truncated).hexdigest(), store=witness.archive),
                             "ranges are missing")
    modified = [{**segments[0], "last_sequence": segments[0]["last_sequence"] + 1}, segments[1]]
    (altered / "inventory.json").write_bytes(canonical_json({**inventory, "segments": modified}))
    altered_range = rejected(command(altered, store=witness.archive), "digest pin")

    empty = witness.root / "unavailable-archive"
    empty.mkdir()
    missing_archive = rejected(command(store=empty), "Archive verification failed")
    wrong_key = Ed25519PrivateKey.generate().public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw,
    )
    wrong_registry = witness.root / "wrong-registry.json"
    wrong_registry.write_bytes(canonical_json([{
        "tenant_id": witness.tenant, "witness_id": witness.witness_id, "public_key": base64.b64encode(wrong_key).decode("ascii"),
    }]))
    wrong_anchor = rejected(command(public=wrong_registry, store=witness.archive), "signature or stream binding failed")

    witness.stop()
    missing_witness = rejected(command(store=witness.archive), "Audit witness response could not be established")
    return {
        **result,
        "negative_custody_checks": {
            "missing_inventory_range_rejected": missing_range,
            "altered_inventory_range_rejected": altered_range,
            "archive_unavailable_rejected": missing_archive,
            "wrong_trust_anchor_rejected": wrong_anchor,
            "witness_unavailable_rejected": missing_witness,
        },
    }


def bundle(output: Path) -> dict:
    inventory = json.loads((output / "inventory.json").read_bytes())
    segments = tuple(f"archive/{segment['digest']}.json" for segment in inventory["segments"])
    destination = output / "signed-invoice-evidence.zip"
    with ZipFile(destination, "x", compression=ZIP_DEFLATED) as artifact:
        for name in (*EVIDENCE_FILES, *segments):
            artifact.write(output / name, name)
    return {
        "filename": destination.name, "size_bytes": destination.stat().st_size,
        "sha256": hashlib.sha256(destination.read_bytes()).hexdigest(),
        "inventory_sha256": hashlib.sha256((output / "inventory.json").read_bytes()).hexdigest(),
        "final_checkpoint_sha256": hashlib.sha256((output / "final-checkpoint.json").read_bytes()).hexdigest(),
    }
