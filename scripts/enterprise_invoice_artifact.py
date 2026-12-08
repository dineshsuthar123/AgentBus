"""Verify the owned invoice bundle downloaded from an authenticated Actions run."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import hashlib
from io import BytesIO
import json
from pathlib import Path
import re
import stat
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from .enterprise_mediation_evidence import EVIDENCE_FILES, verify_signed_directory


MAX_ARCHIVE_BYTES = 2 * 1024 * 1024
MAX_EXPANDED_BYTES = 8 * 1024 * 1024
BUNDLE = "signed-invoice-evidence.zip"
OUTER_FILES = {BUNDLE, "bundle.json", "result.json"}
SHA256 = re.compile(r"[0-9a-f]{64}")
SEGMENT_PATH = re.compile(r"archive/[0-9a-f]{64}\.json")


async def _download(repository: str, artifact_id: int) -> bytes:
    process = await asyncio.create_subprocess_exec(
        "gh", "api", f"repos/{repository}/actions/artifacts/{artifact_id}/zip",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(90):
            try:
                await process.stdout.readexactly(MAX_ARCHIVE_BYTES + 1)
            except asyncio.IncompleteReadError as done:
                data = done.partial
            else:
                raise ValueError("Signed invoice download exceeded its byte limit")
            if await process.wait():
                raise RuntimeError(f"GitHub invoice artifact download failed for artifact {artifact_id}")
        return data
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.communicate()


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _object(raw: bytes) -> dict:
    def no_duplicates(pairs):
        result = {}
        for key, item in pairs:
            if key in result:
                raise ValueError("Duplicate field in invoice evidence JSON")
            result[key] = item
        return result

    value = json.loads(raw, object_pairs_hook=no_duplicates)
    if not isinstance(value, dict):
        raise ValueError("Invoice evidence JSON must be an object")
    return value


def _read_archive(raw: bytes, expected: set[str], *, segments: bool = False) -> dict[str, bytes]:
    if not 0 < len(raw) <= MAX_ARCHIVE_BYTES:
        raise ValueError("Invoice archive is outside the allowed size")
    with ZipFile(BytesIO(raw)) as archive:
        entries = archive.infolist()
        names = {item.filename for item in entries}
        extras = names - expected
        valid_extras = len(extras) == 2 and all(SEGMENT_PATH.fullmatch(name) for name in extras) if segments else not extras
        if len(entries) != len(names) or not expected.issubset(names) or not valid_extras:
            raise ValueError("Missing, duplicate or unexpected invoice archive member")
        if (sum(item.file_size for item in entries) > MAX_EXPANDED_BYTES
                or any(item.orig_filename != item.filename or item.is_dir() or item.flag_bits & 1
                       or item.file_size > MAX_ARCHIVE_BYTES
                       or stat.S_IFMT(item.external_attr >> 16) not in {0, stat.S_IFREG} for item in entries)):
            raise ValueError("Invoice archive member exceeded its limit or was not a regular file")
        return {item.filename: archive.read(item) for item in entries}


def verify_downloaded_invoice(raw: bytes, artifact: dict, revision: str, output: Path) -> dict:
    outer_digest = _sha(raw)
    if len(raw) != artifact["size_in_bytes"] or f"sha256:{outer_digest}" != artifact["digest"]:
        raise ValueError("Downloaded invoice artifact size or digest differs from exact-run metadata")
    outer = _read_archive(raw, OUTER_FILES)
    manifest = _object(outer["bundle.json"])
    pins = ("sha256", "inventory_sha256", "final_checkpoint_sha256")
    if (manifest.keys() != {"filename", "size_bytes", *pins} or manifest["filename"] != BUNDLE
            or type(manifest["size_bytes"]) is not int
            or not all(isinstance(manifest[key], str) and SHA256.fullmatch(manifest[key]) for key in pins)):
        raise ValueError("Malformed invoice bundle manifest")
    inner = outer[BUNDLE]
    if len(inner) != manifest["size_bytes"] or _sha(inner) != manifest["sha256"]:
        raise ValueError("Inner invoice bundle size or digest differs from its manifest")
    delivered = _object(outer["result.json"])
    if (delivered["harness_commit"] != revision
            or any(delivered["images"][role]["revision"] != revision for role in ("service", "studio"))):
        raise ValueError("Downloaded invoice evidence does not pin the exact source")

    files = _read_archive(inner, set(EVIDENCE_FILES), segments=True)
    if files["result.json"] != outer["result.json"]:
        raise ValueError("Inner and outer invoice results differ")
    inventory = _object(files["inventory.json"])
    expected_segments = {f"archive/{segment['digest']}.json" for segment in inventory["segments"]}
    if files.keys() != set(EVIDENCE_FILES) | expected_segments:
        raise ValueError("Archived invoice segments differ from the declared inventory")
    if (_sha(files["inventory.json"]) != manifest["inventory_sha256"]
            or _sha(files["final-checkpoint.json"]) != manifest["final_checkpoint_sha256"]):
        raise ValueError("Invoice inventory or checkpoint differs from its manifest pin")
    with TemporaryDirectory(prefix="syndra-invoice-verify-") as temporary:
        root = Path(temporary)
        for name, payload in files.items():
            destination = root / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(payload)
        offline = verify_signed_directory(
            root, pinned_digest=manifest["inventory_sha256"], registry_path=root / "trust/registry.json",
            checkpoint_path=root / "final-checkpoint.json",
        )
    studio = delivered["independently_verified"]
    linkage = ("receipt_sha256", "operation_id", "signed_dispatch_head", "signed_head", "target_writes",
               "final_unresolved_actions", "target_recreation_verified")
    if (not all(offline[key] is True for key in ("signature_checked", "content_and_target_consistency",
                                                "archive_readback_checked"))
            or studio["witness_checked"] is not True or studio["archive_readback_checked"] is not True
            or any(studio[key] != offline[key] for key in linkage)):
        raise ValueError("Downloaded invoice verification disagrees with the exact-run Studio result")

    output.mkdir()
    (output / "github-artifact.zip").write_bytes(raw)
    for name, payload in outer.items():
        (output / name).write_bytes(payload)
    return {
        "trust_source": "authenticated exact-run GitHub artifact metadata and outer archive digest",
        "outer_archive": {"artifact_id": artifact["id"], "sha256": outer_digest, "size_bytes": len(raw)},
        "inner_bundle": manifest,
        "checked_outer_files_sha256": {name: _sha(payload) for name, payload in outer.items()},
        "checked_inner_files_sha256": {name: _sha(payload) for name, payload in files.items()},
        "offline_verification": offline,
        "studio_live_witness_checked": studio["witness_checked"],
        "studio_archive_readback_checked": studio["archive_readback_checked"],
        "independent_customer_trust_anchor": False,
    }


def download_and_verify_invoice(repository: str, artifact: dict, revision: str, output: Path) -> dict:
    if (type(artifact["id"]) is not int or artifact["id"] < 1
            or type(artifact["size_in_bytes"]) is not int or not 0 < artifact["size_in_bytes"] <= MAX_ARCHIVE_BYTES):
        raise ValueError("Signed invoice artifact identity or size is outside the allowed bounds")
    return verify_downloaded_invoice(asyncio.run(_download(repository, artifact["id"])), artifact, revision, output)
