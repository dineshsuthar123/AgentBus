"""Verify audit tree proofs, an independently stored witness, and archive-gated retention."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from functools import cache
from hashlib import sha256
from pathlib import Path

import pytest

anyio = pytest.importorskip("anyio")
psycopg = pytest.importorskip("psycopg")
pytest.importorskip("cryptography")
pytest.importorskip("psycopg_pool")

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from psycopg.rows import dict_row

from agentbus.enterprise.audit import append_event
from agentbus.enterprise.audit_archive import LocalAuditArchive, canonical_json, verify_archive
from agentbus.enterprise.audit_merkle import (
    AuditTreeHead,
    AuditTreeProposal,
    consistency_path,
    inclusion_path,
    leaf_hash,
    tree_root,
    verify_consistency,
    verify_inclusion,
)
from agentbus.enterprise.audit_merkle_store import enroll, prepare, proof, status
from agentbus.enterprise.audit_witness import AnchorChallenge, attest
from agentbus.enterprise.audit_witness_remote import APPEND_TOKEN_ENV, READ_TOKEN_ENV, RemoteWitness, WitnessError
from agentbus.enterprise.db import Database, scoped_transaction

from test_control_plane import client, network_app, success
from test_remote_audit_witness import _pem, _registration, _registry, _witness, tls_material
from test_retention import WITNESS_ID, audit_history


def _oracle(tenant, digests):
    """Compute a separate RFC-shape tree directly from leaf inputs."""

    @cache
    def subtree(start: int, size: int) -> bytes:
        if size == 0:
            return sha256(b"").digest()
        if size == 1:
            leaf = bytes.fromhex(sha256(canonical_json({
                "event_digest": digests[start], "sequence": start + 1, "tenant_id": tenant, "version": 2,
            })).hexdigest())
            return sha256(b"\x00" + leaf).digest()
        split = 1
        while split * 2 < size:
            split *= 2
        return sha256(b"\x01" + subtree(start, split) + subtree(start + split, size - split)).digest()

    def node(height, index):
        width = 2**height
        return subtree(index * width, width)

    return subtree, node


def _digests(size):
    return [sha256(str(i).encode()).hexdigest() for i in range(size)]


def _proposal(tenant, stream, digests, previous):
    size = len(digests)
    oracle, node = _oracle(tenant, digests)
    return AuditTreeProposal(
        head=AuditTreeHead(tenant_id=tenant, witness_stream=stream, tree_size=size,
                           root=oracle(0, size).hex(), last_digest=digests[-1]),
        previous_size=previous, consistency=consistency_path(node, previous, size),
        last_inclusion=inclusion_path(node, size - 1, size),
    )


def test_rfc_shaped_audit_tree_proofs_match_independent_oracle():
    digests = _digests(66)
    oracle, node = _oracle("audit-tenant", digests)
    for size in range(len(digests) + 1):
        root = tree_root(node, size).hex()
        assert root == oracle(0, size).hex()
        for index in range(size):
            leaf = leaf_hash("audit-tenant", index + 1, digests[index])
            assert leaf == oracle(index, 1)
            path = inclusion_path(node, index, size)
            assert verify_inclusion(leaf, index, size, path, root)
            assert not verify_inclusion(leaf, index, size, path + ["0" * 64], root)
            assert not verify_inclusion(leaf_hash("foreign-tenant", index + 1, digests[index]), index, size, path, root)
        for previous in range(size + 1):
            old = oracle(0, previous).hex()
            path = consistency_path(node, previous, size)
            assert verify_consistency(previous, size, old, root, path)
            assert not verify_consistency(previous, size, old, root, path + ["0" * 64])


def test_merkle_witness_rejects_forks_and_verifies_extension(tmp_path, tls_material):
    tenant, stream, key_name = "authority-audit", "tenant-evidence", "key-one"
    original = Ed25519PrivateKey.generate()
    successor = Ed25519PrivateKey.generate()
    private = tmp_path / "v2.key"
    private.write_bytes(_pem(original))
    registry_path = tmp_path / "registry.json"
    registry = _registry(registry_path, _registration(tenant, key_name, original, stream_id=stream))
    witness_db = tmp_path / "witness.sqlite3"
    all_digests = _digests(11)

    async def first_generation(origin, append, read):
        publisher = RemoteWitness(origin, tenant, key_name, registry, token=append, ca_file=tls_material[0])
        verifier = RemoteWitness(origin, tenant, key_name, registry, token=read, ca_file=tls_material[0])
        first = _proposal(tenant, stream, all_digests[:5], 0)
        receipt = await publisher.publish_tree(first)
        assert receipt == await verifier.tree_checkpoint()
        assert receipt == await publisher.publish_tree(first)
        with pytest.raises(WitnessError, match="HTTP 401"):
            await verifier.publish_tree(first)
        with pytest.raises(WitnessError, match="HTTP 401"):
            await publisher.tree_checkpoint()
        with pytest.raises(WitnessError, match="HTTP 409"):
            await publisher.publish_tree(_proposal(tenant, stream, ["b" * 64] + all_digests[1:5], 0))
        return receipt

    with _witness(tmp_path, tls_material, tenant=tenant, witness_id=key_name, key_file=private,
                  registry_path=registry_path, database=witness_db) as connection:
        first_receipt = anyio.run(first_generation, *connection)

    private.write_bytes(_pem(successor))
    registry = _registry(
        registry_path, _registration(tenant, key_name, original, status="retired", stream_id=stream),
        _registration(tenant, "key-two", successor, stream_id=stream),
    )

    async def next_generation(origin, append, read):
        publisher = RemoteWitness(origin, tenant, "key-two", registry, token=append, ca_file=tls_material[0])
        verifier = RemoteWitness(origin, tenant, "key-two", registry, token=read, ca_file=tls_material[0])
        correct = _proposal(tenant, stream, all_digests[:9], 5)
        incompatible = _proposal(tenant, stream, [*all_digests[:2], "b" * 64, *all_digests[3:9]], 5)
        with pytest.raises(WitnessError, match="HTTP 409"):
            await publisher.publish_tree(incompatible)
        assert await verifier.tree_checkpoint() == first_receipt
        second_receipt = await publisher.publish_tree(correct)
        assert second_receipt == await verifier.tree_checkpoint()
        assert (await verifier.tree_checkpoint(5)) == first_receipt
        assert second_receipt.witness_id == "key-two"
        assert verify_consistency(5, 9, first_receipt.root, second_receipt.root, correct.consistency)
        assert not verify_consistency(9, 5, second_receipt.root, first_receipt.root, [])

    with _witness(tmp_path, tls_material, tenant=tenant, witness_id="key-two", key_file=private,
                  registry_path=registry_path, database=witness_db) as connection:
        anyio.run(next_generation, *connection)


def _worker(subcommand, tenant, registry, *extra, env, crash=False):
    if crash:
        launch = [sys.executable, "-c", (
            "import os; from agentbus.enterprise import audit_merkle_worker as worker; "
            "worker.LocalAuditArchive.write = lambda *_: os._exit(42); worker.main()"
        )]
    else:
        launch = [sys.executable, "-m", "agentbus.enterprise.audit_merkle_worker"]
    return subprocess.run(
        [*launch, subcommand, "--tenant", tenant, "--registry", str(registry), "--witness-id", WITNESS_ID, *extra],
        env=env, capture_output=True, check=False, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def test_merkle_checkpoint_worker_archives_before_retention(audit_history, tmp_path, tls_material):
    (alpha, beta), settings, old_tail, key, key_file, legacy_ledger = audit_history
    tenant, foreign = alpha["tenant_id"], beta["tenant_id"]
    registry_path = Path(os.environ["SYNDRA_ENTERPRISE_WITNESS_KEYS_FILE"])
    registry = _registry(registry_path, _registration(tenant, WITNESS_ID, key))
    archive_dir = tmp_path / "detached-audit-archive"
    archive_dir.mkdir()
    archive = LocalAuditArchive(archive_dir)
    db = Database(settings.dsn, max_size=2)
    db.open()
    try:
        with db.transaction(tenant) as conn:
            enroll(conn, tenant, WITNESS_ID, registry)
        with db.transaction(foreign) as conn:
            assert conn.execute("SELECT count(*) AS rows FROM audit_merkle_streams").fetchone()["rows"] == 0
        with pytest.raises(RuntimeError, match="rollback"), db.transaction(tenant) as conn:
            append_event(conn, tenant, "owner", "fixture.rolled_back", "preview", {})
            raise RuntimeError("rollback")
        with db.transaction(tenant) as conn:
            assert status(conn, tenant)["committed_size"] == old_tail["sequence"]

        with network_app(settings) as server, client(server, alpha["credential"]["token"]) as owner:
            success(owner.put("/v1/audit/retention", json={"retention_days": 30}))
            challenge = success(owner.get("/v1/audit/anchor-challenge", params={"sequence": old_tail["sequence"]}))
            v1 = attest(legacy_ledger, key, WITNESS_ID, AnchorChallenge.model_validate(challenge))
            success(owner.post("/v1/audit/anchors", json=v1.model_dump(mode="json")), 201)
            sweep = {"through_sequence": old_tail["sequence"], "witness_id": WITNESS_ID}
            assert owner.post("/v1/audit/retention/sweep", json=sweep).status_code == 409
            with db.transaction(tenant) as conn:
                before_count = conn.execute("SELECT count(*) AS n FROM audit_events").fetchone()["n"]
            with pytest.raises(psycopg.errors.CheckViolation, match="witnessed archive"), db.transaction(tenant) as conn:
                conn.execute("SELECT retire_audit_prefix(%s,%s,%s,%s)", (
                    old_tail["sequence"], old_tail["digest"], WITNESS_ID, "owner",
                ))
            with db.transaction(tenant) as conn:
                assert conn.execute("SELECT count(*) AS n FROM audit_events").fetchone()["n"] == before_count

            with _witness(tmp_path, tls_material, tenant=tenant, witness_id=WITNESS_ID, key_file=key_file,
                          registry_path=registry_path, database=tmp_path / "independent-v2.sqlite3") as connection:
                origin, append_token, read_token = connection
                worker_env = {**os.environ, "SYNDRA_ENTERPRISE_DSN": settings.dsn,
                              APPEND_TOKEN_ENV: append_token, READ_TOKEN_ENV: read_token}
                options = (
                    "--archive", str(archive_dir), "--origin", origin, "--ca-file", str(tls_material[0]),
                    "--batch-size", "2", "--max-lag", "8640000",
                )
                crashed = _worker("once", tenant, registry_path, *options, env=worker_env, crash=True)
                assert crashed.returncode == 42, crashed.stderr.decode()
                independent = RemoteWitness(origin, tenant, WITNESS_ID, registry, token=read_token, ca_file=tls_material[0])
                first_receipt = anyio.run(independent.tree_checkpoint)
                assert first_receipt.tree_size == 2
                with db.transaction(tenant) as conn:
                    state = status(conn, tenant)
                    assert (state["indexed_size"], state["published_size"]) == (2, 0)
                    assert state["signature_confirmed_size"] == 0
                    assert state["witness_read_confirmed_size"] == 0
                    assert state["archive_read_confirmed_size"] == 0
                assert list(archive_dir.iterdir()) == []
                retried = _worker("once", tenant, registry_path, *options, env=worker_env)
                assert retried.returncode == 0, retried.stderr.decode()
                first = json.loads(retried.stdout)["publication"]
                assert first["tree_size"] == 2
                second_run = _worker("once", tenant, registry_path, *options, env=worker_env)
                assert second_run.returncode == 0, second_run.stderr.decode()
                second = json.loads(second_run.stdout)["publication"]
                assert second["tree_size"] == 4
                checkpoint = success(owner.get("/v1/observability/summary"))["audit_checkpoint"]
                assert checkpoint["published_size"] == checkpoint["indexed_size"] == 4
                assert checkpoint["signature_confirmed_size"] == 4
                assert checkpoint["witness_read_confirmed_size"] == 4
                assert checkpoint["archive_read_confirmed_size"] == 4
                assert checkpoint["committed_size"] > 4
                assert checkpoint["oldest_unpublished_seconds"] is not None
                with client(server, beta["credential"]["token"]) as other:
                    assert "audit_checkpoint" not in success(other.get("/v1/observability/summary"))

            hold = success(owner.post("/v1/audit/holds", json={"from_sequence": 2, "case_reference": "audit-review"}), 201)
            assert owner.post("/v1/audit/retention/sweep", json=sweep).status_code == 409
            success(owner.post(f"/v1/audit/holds/{hold['id']}/release"))
            assert success(owner.post("/v1/audit/retention/sweep", json=sweep))["deleted"] == old_tail["sequence"]
            assert success(owner.get("/v1/audit/export"))["integrity_valid"] is True

        segment = archive.read(first["archive_digest"])
        body = verify_archive(segment, first["archive_digest"], registry, tenant=tenant, stream=WITNESS_ID)
        assert [event["sequence"] for event in body["events"]] == [1, 2]
        tampered = {**body, "events": body["events"][:1]}
        wire = canonical_json(tampered)
        with pytest.raises(ValueError, match="complete interval"):
            verify_archive(wire, sha256(wire).hexdigest(), registry, tenant=tenant, stream=WITNESS_ID)
        second_body = verify_archive(archive.read(second["archive_digest"]), second["archive_digest"],
                                     registry, tenant=tenant, stream=WITNESS_ID)
        assert second_body["previous"] == body["receipt"]
        with db.transaction(tenant) as conn:
            bundle = proof(conn, tenant, WITNESS_ID, registry, 1, from_size=2)
        assert verify_inclusion(bytes.fromhex(bundle["leaf_hash"]), 0, 4, bundle["inclusion"], bundle["receipt"]["root"])
        assert verify_consistency(2, 4, first_receipt.root, bundle["receipt"]["root"], bundle["consistency"])
        with db.transaction(foreign) as conn:
            assert conn.execute("SELECT count(*) AS n FROM audit_merkle_nodes").fetchone()["n"] == 0
    finally:
        db.close()


@pytest.mark.parametrize("mutation, expected", [
    ("DELETE FROM audit_events WHERE sequence = 2", "missing events"),
    ("UPDATE audit_events SET details = '{\"tampered\":true}' WHERE sequence = 2", "canonical digest-chain"),
])
def test_merkle_index_rejects_omitted_or_changed_source_rows(audit_history, tmp_path, mutation, expected):
    (alpha, _), settings, _, key, _, _ = audit_history
    tenant = alpha["tenant_id"]
    registry = _registry(tmp_path / "new-registry.json", _registration(tenant, WITNESS_ID, key))
    with psycopg.connect(settings.dsn, row_factory=dict_row, autocommit=True) as service:
        with scoped_transaction(service, tenant) as conn:
            enroll(conn, tenant, WITNESS_ID, registry)
        with psycopg.connect(os.environ["SYNDRA_ENTERPRISE_TEST_ADMIN_DSN"], autocommit=True) as admin:
            with scoped_transaction(admin, tenant) as conn:
                conn.execute(mutation + " AND tenant_id = %s", (tenant,))
        with pytest.raises(ValueError, match=expected), scoped_transaction(service, tenant) as conn:
            prepare(conn, tenant, WITNESS_ID, registry)
        with scoped_transaction(service, tenant) as conn:
            assert conn.execute("SELECT count(*) AS n FROM audit_merkle_nodes").fetchone()["n"] == 0
