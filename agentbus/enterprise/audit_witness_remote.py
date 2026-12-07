"""Serve and independently verify v1 audit receipts over an operator-pinned HTTPS origin."""

from __future__ import annotations

import argparse
import ipaddress
import os
import re
import sqlite3
import ssl
import sys
from hmac import compare_digest
from pathlib import Path
from typing import Annotated, BinaryIO
from urllib.parse import urlsplit

import anyio
import httpx
import uvicorn
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from fastapi import FastAPI, HTTPException, Path as RoutePath, Request
from fastapi.responses import JSONResponse
from starlette.requests import ClientDisconnect

from .audit_merkle import AuditTreeProposal, AuditTreeReceipt, receipt_head, verify_tree_receipt
from .audit_merkle_witness import AuditTreeWitness
from .audit_witness import AnchorChallenge, AnchorReceipt, WitnessLedger, WitnessRegistry, load_witness_registry, verify_receipt


MAX_BODY = 4096
REQUEST_SECONDS = 6
MAX_CHAIN_LINKS = 32
ROUTE = "/v1/witness/checkpoints"
MERKLE_ROUTE = "/v2/witness/trees"
MERKLE_MAX_BODY = 12 * 1024
APPEND_TOKEN_ENV = "SYNDRA_AUDIT_WITNESS_APPEND_TOKEN"
READ_TOKEN_ENV = "SYNDRA_AUDIT_WITNESS_READ_TOKEN"
_TOKEN = re.compile(r"^[A-Za-z0-9_-]{32,256}$")


class WitnessError(RuntimeError):
    """A bounded, credential-free witness protocol error."""


def _ip_address(host: str):
    address = ipaddress.ip_address(host)
    if not address.is_loopback and (address.is_unspecified or address.is_link_local or address.is_multicast or address.is_reserved):
        raise ValueError("Unapproved audit witness IP address")
    if isinstance(address, ipaddress.IPv6Address) and (
        address.scope_id or address.ipv4_mapped or address.sixtofour or address.teredo
    ):
        raise ValueError("Audit witness requires an unscoped native IP address")
    return address


def _origin(url: str) -> str:
    if not url.isascii() or not url or any(ord(c) <= 32 or ord(c) >= 127 or c in "\\?#" for c in url):
        raise ValueError("Audit witness requires a pinned HTTPS origin")
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.password is not None
        or parsed.port == 0 or parsed.path not in ("", "/")
    ):
        raise ValueError("Audit witness requires a pinned HTTPS origin")
    _ip_address(parsed.hostname)
    return url.rstrip("/")


def _token(value: str | None) -> str:
    if value is None or _TOKEN.fullmatch(value) is None:
        raise ValueError("Configure an independent audit witness token")
    return value


def create_witness_app(ledger: WitnessLedger, *, append_token: str, read_token: str) -> FastAPI:
    append_header = "Bearer " + _token(append_token)
    read_header = "Bearer " + _token(read_token)
    if compare_digest(append_header, read_header):
        raise ValueError("Audit witness publish and read credentials must be distinct")
    ledger.prepare()
    tree = AuditTreeWitness(ledger)
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, redirect_slashes=False)

    def authorize(request: Request, expected: str) -> None:
        headers = request.headers.getlist("authorization")
        if len(headers) != 1 or not headers[0].isascii() or not compare_digest(headers[0], expected):
            raise HTTPException(401, "Audit witness credential required", headers={"WWW-Authenticate": "Bearer"})

    def receipt_response(receipt: AnchorReceipt | AuditTreeReceipt) -> JSONResponse:
        return JSONResponse(receipt.model_dump(mode="json"), headers={"cache-control": "no-store"})

    async def read_challenge(request: Request, limit: int) -> bytes:
        authorize(request, append_header)
        media = request.headers.get("content-type", "").partition(";")[0].lower().strip()
        if media != "application/json" or request.headers.get("content-encoding", "identity").lower() != "identity":
            raise HTTPException(415, "Expected an uncompressed JSON challenge")
        body = bytearray()
        try:
            with anyio.fail_after(REQUEST_SECONDS):
                async for chunk in request.stream():
                    if len(body) + len(chunk) > limit:
                        raise HTTPException(413, "Audit witness challenge exceeds its size limit")
                    body.extend(chunk)
        except (TimeoutError, ClientDisconnect) as error:
            raise HTTPException(408, "Audit witness challenge was interrupted") from error
        return bytes(body)

    @app.post(ROUTE)
    async def append(request: Request) -> JSONResponse:
        payload = await read_challenge(request, MAX_BODY)
        try:
            challenge = AnchorChallenge.model_validate_json(payload)
        except ValueError as error:
            raise HTTPException(422, "Invalid audit witness challenge") from error
        if challenge.tenant_id != ledger.selected.tenant_id:
            raise HTTPException(404, "Audit witness organization not found")
        try:
            receipt = await anyio.to_thread.run_sync(ledger.append, challenge)
        except ValueError as error:
            raise HTTPException(409, "Audit witness refused the checkpoint") from error
        except (OSError, sqlite3.Error) as error:
            raise HTTPException(503, "Audit witness ledger unavailable") from error
        return receipt_response(receipt)

    def read(request: Request, sequence: int | None = None) -> JSONResponse:
        authorize(request, read_header)
        try:
            receipt = ledger.checkpoint(sequence)
        except (ValueError, OSError, sqlite3.Error) as error:
            raise HTTPException(503, "Audit witness ledger unavailable") from error
        if receipt is None:
            raise HTTPException(404, "Audit witness checkpoint not found")
        return receipt_response(receipt)

    @app.get(ROUTE + "/head")
    def head(request: Request) -> JSONResponse:
        return read(request)

    @app.get(ROUTE + "/{sequence}")
    def checkpoint(request: Request, sequence: Annotated[int, RoutePath(ge=1, le=2**63 - 1)]) -> JSONResponse:
        return read(request, sequence)

    @app.post(MERKLE_ROUTE)
    async def append_tree(request: Request) -> JSONResponse:
        payload = await read_challenge(request, MERKLE_MAX_BODY)
        try:
            proposal = AuditTreeProposal.model_validate_json(payload)
        except ValueError as error:
            raise HTTPException(422, "Invalid audit tree proposal") from error
        if (proposal.head.tenant_id, proposal.head.witness_stream) != (ledger.selected.tenant_id, ledger.selected.stream):
            raise HTTPException(404, "Audit tree stream not found")
        try:
            receipt = await anyio.to_thread.run_sync(tree.append, proposal)
        except ValueError as error:
            raise HTTPException(409, "Audit witness refused the tree checkpoint") from error
        except (OSError, sqlite3.Error) as error:
            raise HTTPException(503, "Audit witness ledger unavailable") from error
        return receipt_response(receipt)

    def read_tree(request: Request, size: int | None = None) -> JSONResponse:
        authorize(request, read_header)
        try:
            receipt = tree.checkpoint(size)
        except (ValueError, OSError, sqlite3.Error) as error:
            raise HTTPException(503, "Audit witness ledger unavailable") from error
        if receipt is None:
            raise HTTPException(404, "Audit tree checkpoint not found")
        return receipt_response(receipt)

    @app.get(MERKLE_ROUTE + "/head")
    def tree_head(request: Request) -> JSONResponse:
        return read_tree(request)

    @app.get(MERKLE_ROUTE + "/{size}")
    def tree_at(request: Request, size: Annotated[int, RoutePath(ge=1, le=2**63 - 1)]) -> JSONResponse:
        return read_tree(request, size)

    return app


class RemoteWitness:
    """Call the witness using a separate credential and verify the returned receipt."""

    def __init__(
        self, origin: str, tenant: str, witness_id: str, registry: WitnessRegistry, *,
        token: str, ca_file: Path | None = None,
    ):
        self.origin = _origin(origin)
        self.tenant = tenant
        selected = registry.registrations.get((tenant, witness_id))
        if selected is None:
            raise ValueError("Audit witness stream has no configured trust")
        self.registry = registry
        self.stream = selected.stream
        self.keys = {tenant: {
            member.witness_id: registry.verification_keys[tenant][member.witness_id]
            for member in registry.members(selected) if member.status != "revoked"
        }}
        self._headers = {"Authorization": "Bearer " + _token(token), "Accept-Encoding": "identity"}
        self._tls = ssl.create_default_context(cafile=str(ca_file) if ca_file else None)

    async def _exchange(self, path: str, data: dict | None) -> bytes:
        method = "GET" if data is None else "POST"
        body = bytearray()
        try:
            with anyio.fail_after(REQUEST_SECONDS):
                async with httpx.AsyncClient(
                    verify=self._tls, trust_env=False, follow_redirects=False, timeout=REQUEST_SECONDS,
                    headers=self._headers,
                ) as http:
                    async with http.stream(method, self.origin + path, json=data) as response:
                        if response.status_code != 200:
                            raise WitnessError(f"Audit witness refused the request with HTTP {response.status_code}")
                        media = response.headers.get("content-type", "").partition(";")[0].lower().strip()
                        if media != "application/json" or response.headers.get("content-encoding", "identity").lower() != "identity":
                            raise WitnessError("Audit witness returned an unsupported receipt encoding")
                        async for chunk in response.aiter_raw():
                            if len(body) + len(chunk) > MAX_BODY:
                                raise WitnessError("Audit witness response exceeds its size limit")
                            body.extend(chunk)
        except (TimeoutError, httpx.HTTPError, ValueError) as error:
            raise WitnessError("Audit witness response could not be established") from error
        return bytes(body)

    async def _fetch(self, suffix: str, challenge: AnchorChallenge | None = None) -> AnchorReceipt:
        if challenge is not None and challenge.tenant_id != self.tenant:
            raise WitnessError("Audit challenge belongs to another organization")
        data = None if challenge is None else challenge.model_dump(mode="json")
        raw = await self._exchange(ROUTE + suffix, data)
        try:
            receipt = AnchorReceipt.model_validate_json(raw)
        except ValueError as error:
            raise WitnessError("Audit witness receipt is malformed") from error
        if receipt.tenant_id != self.tenant or not verify_receipt(receipt, self.keys):
            raise WitnessError("Audit witness returned an untrusted receipt")
        return receipt

    async def publish(self, challenge: AnchorChallenge) -> AnchorReceipt:
        receipt = await self._fetch("", challenge)
        compare_local_checkpoint(challenge, receipt)
        return receipt

    async def _fetch_tree(self, suffix: str, proposal: AuditTreeProposal | None = None) -> AuditTreeReceipt:
        data = None if proposal is None else proposal.model_dump(mode="json")
        raw = await self._exchange(MERKLE_ROUTE + suffix, data)
        try:
            receipt = AuditTreeReceipt.model_validate_json(raw)
        except ValueError as error:
            raise WitnessError("Audit tree receipt is malformed") from error
        if receipt.tenant_id != self.tenant or not verify_tree_receipt(receipt, self.registry, stream=self.stream):
            raise WitnessError("Audit witness returned an untrusted tree receipt")
        return receipt

    async def publish_tree(self, proposal: AuditTreeProposal) -> AuditTreeReceipt:
        if (proposal.head.tenant_id, proposal.head.witness_stream) != (self.tenant, self.stream):
            raise WitnessError("Audit tree belongs to another tenant or stream")
        receipt = await self._fetch_tree("", proposal)
        if receipt_head(receipt) != proposal.head:
            raise WitnessError("Audit witness substituted a different tree")
        return receipt

    async def tree_checkpoint(self, size: int | None = None) -> AuditTreeReceipt:
        if size is None:
            return await self._fetch_tree("/head")
        if type(size) is not int or not 1 <= size <= 2**63 - 1:
            raise ValueError("Invalid audit tree checkpoint size")
        receipt = await self._fetch_tree(f"/{size}")
        if receipt.tree_size != size:
            raise WitnessError("Audit witness substituted a requested tree checkpoint")
        return receipt

    async def checkpoint(self, sequence: int) -> AnchorReceipt:
        if type(sequence) is not int or not 1 <= sequence <= 2**63 - 1:
            raise ValueError("Invalid audit witness checkpoint sequence")
        receipt = await self._fetch(f"/{sequence}")
        if receipt.sequence != sequence:
            raise WitnessError("Audit witness substituted a requested checkpoint")
        return receipt

    async def head(self, *, trusted_floor: AnchorReceipt | None = None) -> AnchorReceipt:
        latest = await self._fetch("/head")
        if trusted_floor is None:
            return latest
        if trusted_floor.tenant_id != self.tenant or not verify_receipt(trusted_floor, self.keys):
            raise WitnessError("The verifier's saved checkpoint is untrusted")
        cursor = latest
        try:
            with anyio.fail_after(REQUEST_SECONDS * 2):
                for _ in range(MAX_CHAIN_LINKS):
                    if cursor.sequence <= trusted_floor.sequence:
                        break
                    if cursor.previous_sequence is None or cursor.previous_sequence < trusted_floor.sequence:
                        raise WitnessError("The witness head does not extend the verifier's saved checkpoint")
                    previous = await self.checkpoint(cursor.previous_sequence)
                    if previous.digest != cursor.previous_digest:
                        raise WitnessError("The witness checkpoint history has a broken link")
                    cursor = previous
        except TimeoutError as error:
            raise WitnessError("Audit witness history verification deadline exceeded") from error
        if cursor != trusted_floor:
            raise WitnessError("Witness rollback or a bounded history gap was detected")
        return latest


def compare_local_checkpoint(local: AnchorChallenge, witnessed: AnchorReceipt) -> None:
    """Compare a local claim with a receipt verified by the independent witness client."""
    if local.tenant_id != witnessed.tenant_id:
        raise WitnessError("Audit checkpoint organization mismatch")
    if local.sequence < witnessed.sequence:
        raise WitnessError("The local audit checkpoint is behind the independent witness")
    if local.sequence > witnessed.sequence:
        raise WitnessError("Read local audit evidence at the independent witness sequence")
    if local.digest != witnessed.digest:
        raise WitnessError("The local audit digest conflicts with the independent witness")


async def _operate(args, registry: WitnessRegistry) -> AnchorReceipt:
    env_name = APPEND_TOKEN_ENV if args.operation == "publish" else READ_TOKEN_ENV
    witness = RemoteWitness(args.origin, args.tenant, args.witness_id, registry,
                            token=_token(os.getenv(env_name)), ca_file=args.ca_file)
    if args.operation == "publish":
        return await witness.publish(AnchorChallenge.model_validate_json(_read_document(sys.stdin.buffer)))
    floor = None
    if args.trusted_floor:
        with args.trusted_floor.open("rb") as source:
            floor = AnchorReceipt.model_validate_json(_read_document(source))
    receipt = await witness.head(trusted_floor=floor)
    if args.operation == "check":
        compare_local_checkpoint(AnchorChallenge.model_validate_json(_read_document(sys.stdin.buffer)), receipt)
    return receipt


def _read_document(source: BinaryIO) -> bytes:
    data = source.read(MAX_BODY + 1)
    if len(data) > MAX_BODY:
        raise ValueError("Audit witness document exceeds its size limit")
    return data


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="operation", required=True)
    for operation in ("serve", "publish", "head", "check"):
        command = commands.add_parser(operation)
        command.add_argument("--registry", type=Path, required=True)
        command.add_argument("--tenant", required=True)
        command.add_argument("--witness-id", required=True)
        if operation != "serve":
            command.add_argument("--origin", required=True)
            command.add_argument("--ca-file", type=Path)
            if operation in ("head", "check"):
                command.add_argument("--trusted-floor", type=Path)
    server = commands.choices["serve"]
    server.add_argument("--ledger", type=Path, required=True)
    custody = server.add_mutually_exclusive_group(required=True)
    custody.add_argument("--private-key", type=Path)
    custody.add_argument("--kms-key-arn", help="AWS-generated Ed25519 KMS key ARN (requires syndra[aws-audit])")
    server.add_argument("--certificate", type=Path, required=True)
    server.add_argument("--tls-key", type=Path, required=True)
    server.add_argument("--bind", default="127.0.0.1")
    server.add_argument("--port", type=int, default=9443)
    args = parser.parse_args()
    try:
        registry = load_witness_registry(args.registry)
        if args.operation != "serve":
            print(anyio.run(_operate, args, registry).model_dump_json())
            return
        if not 1 <= args.port <= 65535:
            raise ValueError("Bind requires a valid port")
        host = str(_ip_address(args.bind))
        if args.kms_key_arn is None:
            key = load_pem_private_key(args.private_key.read_bytes(), password=None)
            if not isinstance(key, Ed25519PrivateKey):
                raise ValueError("The witness requires a PEM Ed25519 private key")
        else:
            try:
                from .audit_aws import KmsAuditSigningKey
            except ModuleNotFoundError as error:
                raise WitnessError("AWS audit custody requires the syndra[aws-audit] extra") from error
            key = KmsAuditSigningKey(args.kms_key_arn)
        ledger = WitnessLedger(args.ledger, key, args.tenant, args.witness_id, registry)
        app = create_witness_app(ledger, append_token=_token(os.getenv(APPEND_TOKEN_ENV)), read_token=_token(os.getenv(READ_TOKEN_ENV)))
        uvicorn.run(app, host=host, port=args.port, ssl_certfile=str(args.certificate), ssl_keyfile=str(args.tls_key),
                    access_log=False, limit_concurrency=16, timeout_graceful_shutdown=3)
    except WitnessError as error:
        parser.exit(1, f"{error}\n")
    except (ValueError, TypeError, OSError, sqlite3.Error):
        parser.exit(1, "Invalid witness configuration, key, checkpoint or ledger.\n")


if __name__ == "__main__":
    main()
