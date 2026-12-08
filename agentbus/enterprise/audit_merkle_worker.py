"""Operate an enrolled organization's independently witnessed audit archive."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from hashlib import sha256
from hmac import compare_digest
from pathlib import Path

import anyio
import psycopg

from .audit_archive import AuditArchive, LocalAuditArchive, verify_archive
from .audit_merkle_store import MAX_BATCH, complete, enroll, prepare, proof, status
from .audit_witness import load_witness_registry
from .audit_witness_remote import APPEND_TOKEN_ENV, READ_TOKEN_ENV, RemoteWitness, WitnessError
from .db import Database


async def publish_one(
    db: Database, publisher: RemoteWitness, reader: RemoteWitness, archive: AuditArchive, *, batch_size: int = MAX_BATCH,
) -> dict | None:
    tenant, stream, registry = publisher.tenant, publisher.stream, publisher.registry
    with db.transaction(tenant) as conn:
        pending = prepare(conn, tenant, stream, registry, batch_size=batch_size)
    if pending is None:
        return None
    receipt = await publisher.publish_tree(pending.proposal)
    observed = await reader.tree_checkpoint(receipt.tree_size)
    if observed != receipt:
        raise WitnessError("Independent audit witness read did not reproduce the signed checkpoint")
    segment = pending.archive(receipt)
    digest = archive.write(segment)
    verify_archive(archive.read(digest), digest, registry, tenant=tenant, stream=stream)
    if digest != sha256(segment).hexdigest():
        raise ValueError("Audit archive returned a content address for another segment")
    with db.transaction(tenant) as conn:
        complete(conn, pending, receipt, digest, registry)
    return {"tree_size": receipt.tree_size, "archive_digest": digest}


def _positive_interval(value: str) -> float:
    seconds = float(value)
    if not 1 <= seconds <= 30:
        raise argparse.ArgumentTypeError("Checkpoint poll interval must be between 1 and 30 seconds")
    return seconds


def _archive(args) -> AuditArchive:
    s3_options = (args.archive_s3_owner, args.archive_s3_region, args.archive_s3_prefix, args.archive_s3_retain_until)
    if args.archive is not None:
        if any(option is not None for option in s3_options):
            raise ValueError("Choose either local or S3 audit archive custody")
        return LocalAuditArchive(args.archive)
    if any(option is None for option in s3_options):
        raise ValueError("S3 audit custody requires owner, region, prefix and a retention deadline")
    try:
        from .audit_aws import S3ObjectLockAuditArchive
    except ModuleNotFoundError as error:
        raise WitnessError("AWS audit custody requires the syndra[aws-audit] extra") from error
    return S3ObjectLockAuditArchive(
        bucket=args.archive_s3_bucket, owner=args.archive_s3_owner, region=args.archive_s3_region,
        prefix=args.archive_s3_prefix, retain_until=args.archive_s3_retain_until,
    )


async def _run(args, db, registry, selected, archive: AuditArchive) -> None:
    append_token = os.environ[APPEND_TOKEN_ENV]
    read_token = os.environ[READ_TOKEN_ENV]
    if compare_digest(append_token, read_token):
        raise ValueError("Publishing and independent witness reading require distinct credentials")
    publisher = RemoteWitness(args.origin, args.tenant, args.witness_id, registry,
                              token=append_token, ca_file=args.ca_file)
    reader = RemoteWitness(args.origin, args.tenant, args.witness_id, registry,
                           token=read_token, ca_file=args.ca_file)
    while True:
        try:
            published = await publish_one(db, publisher, reader, archive, batch_size=args.batch_size)
            with db.transaction(args.tenant) as conn:
                figures = status(conn, args.tenant)
            lagged = figures["oldest_unpublished_seconds"] > args.max_lag
            print(json.dumps({
                **figures, "publication": published, "publication_delay_exceeded": lagged,
            }), flush=True)
            if args.command == "once":
                if lagged:
                    raise ValueError("Checkpoint delay objective exceeded")
                return
            if published:
                await anyio.sleep(0)
                continue
        except (WitnessError, ValueError, OSError, psycopg.Error):
            if args.command == "once":
                raise
            print(json.dumps({
                "tenant_id": selected.tenant_id, "witness_stream": selected.stream,
                "status": "checkpoint_unavailable",
            }), file=sys.stderr, flush=True)
        await anyio.sleep(args.interval)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("enroll", "once", "run", "status", "proof", "verify-archive"):
        sub = commands.add_parser(command)
        sub.add_argument("--tenant", required=True)
        sub.add_argument("--witness-id", required=True)
        sub.add_argument("--registry", required=True, type=Path)
        if command in {"once", "run", "verify-archive"}:
            custody = sub.add_mutually_exclusive_group(required=True)
            custody.add_argument("--archive", type=Path)
            custody.add_argument("--archive-s3-bucket", help="S3 Object Lock bucket (requires syndra[aws-audit])")
            sub.add_argument("--archive-s3-owner")
            sub.add_argument("--archive-s3-region")
            sub.add_argument("--archive-s3-prefix")
            sub.add_argument("--archive-s3-retain-until", type=datetime.fromisoformat)
        if command in {"once", "run"}:
            sub.add_argument("--origin", required=True)
            sub.add_argument("--ca-file", type=Path)
            sub.add_argument("--batch-size", type=int, choices=range(1, MAX_BATCH + 1), default=MAX_BATCH,
                             metavar=f"1-{MAX_BATCH}")
            sub.add_argument("--max-lag", type=int, default=60, help="Publication delay objective in seconds")
        if command == "run":
            sub.add_argument("--interval", type=_positive_interval, default=2)
        if command == "proof":
            sub.add_argument("--sequence", type=int, required=True)
            sub.add_argument("--from-size", type=int, default=0)
        if command == "verify-archive":
            sub.add_argument("--digest", required=True)
    args = parser.parse_args()
    try:
        registry = load_witness_registry(args.registry)
        selected = registry.registrations.get((args.tenant, args.witness_id))
        if selected is None or selected.status == "revoked":
            raise ValueError("The organization and witness must be registered")
        if args.command in {"once", "run", "verify-archive"}:
            archive = _archive(args)
        if args.command == "verify-archive":
            payload = archive.read(args.digest)
            verified = verify_archive(payload, args.digest, registry, tenant=args.tenant, stream=selected.stream)
            print(json.dumps({
                "verified": True, "tree_size": verified["receipt"]["tree_size"], "events": len(verified["events"]),
            }))
            return
        db = Database(os.environ["SYNDRA_ENTERPRISE_DSN"], max_size=2)
        try:
            db.open()
            db.check()
            if args.command in {"once", "run"}:
                if args.max_lag <= 0 or selected.status != "active":
                    raise ValueError("Publishing requires an active witness and a positive delay objective")
                anyio.run(_run, args, db, registry, selected, archive)
                return
            with db.transaction(args.tenant) as conn:
                if args.command == "enroll":
                    if selected.status != "active":
                        raise ValueError("Enrollment requires an active witness")
                    enroll(conn, args.tenant, selected.stream, registry)
                if args.command == "proof":
                    result = proof(conn, args.tenant, selected.stream, registry, args.sequence, from_size=args.from_size)
                else:
                    result = status(conn, args.tenant)
            print(json.dumps(result))
        finally:
            db.close()
    except KeyboardInterrupt:
        return
    except (ValueError, KeyError, OSError, WitnessError, psycopg.Error):
        parser.exit(1, "Audit checkpoint operation failed. Check the scoped database, witness, and archive configuration.\n")


if __name__ == "__main__":
    main()
