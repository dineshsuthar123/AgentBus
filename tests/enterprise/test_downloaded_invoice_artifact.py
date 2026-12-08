"""Exercise the download wrapper with retained signed fixture bytes."""

import hashlib
from io import BytesIO
import json
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from scripts import enterprise_invoice_artifact as evidence


FIXTURE = (Path(__file__).resolve().parents[2] / "docs/enterprise-readiness/evidence"
           / "campaign-signed-mediation-e31c5a12/signed-invoice-evidence.zip")


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def as_zip(members):
    output = BytesIO()
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
        for name, contents in members:
            archive.writestr(name, contents)
    return output.getvalue()


@pytest.fixture
def signed_members():
    with ZipFile(FIXTURE) as archive:
        files = {name: archive.read(name) for name in archive.namelist()}
    result = json.loads(files["result.json"])
    revision = result["images"]["service"]["revision"]
    # The historical local rehearsal used a separate harness; model the CI bundle shape.
    result["harness_commit"] = revision
    files["result.json"] = json.dumps(result).encode("utf-8")
    return files, revision


def outer_members(files):
    bundle = as_zip(files.items())
    pins = {"filename": evidence.BUNDLE, "size_bytes": len(bundle), "sha256": sha(bundle),
            "inventory_sha256": sha(files["inventory.json"]), "final_checkpoint_sha256": sha(files["final-checkpoint.json"])}
    return {evidence.BUNDLE: bundle, "bundle.json": json.dumps(pins).encode("utf-8"),
            "result.json": files["result.json"]}


def metadata(raw):
    return {"id": 42, "size_in_bytes": len(raw), "digest": "sha256:" + sha(raw)}


def test_verified_outer_and_inner_hashes_stay_distinct(tmp_path, signed_members):
    files, revision = signed_members
    outer = as_zip(outer_members(files).items())
    checked = evidence.verify_downloaded_invoice(outer, metadata(outer), revision, tmp_path / "download")
    assert checked["outer_archive"]["sha256"] == sha(outer)
    assert checked["inner_bundle"]["sha256"] == sha((tmp_path / "download" / evidence.BUNDLE).read_bytes())
    assert checked["inner_bundle"]["sha256"] != checked["outer_archive"]["sha256"]
    assert checked["offline_verification"]["signature_checked"]
    assert checked["offline_verification"]["witness_checked"] is False
    assert checked["studio_live_witness_checked"] is True
    assert checked["independent_customer_trust_anchor"] is False


@pytest.mark.parametrize("problem", ("missing", "duplicate", "traversal", "oversize", "malformed", "outer_hash",
                                     "inner_hash", "bad_signature", "inner_traversal"))
def test_download_rejects_invalid_bytes_before_publication(tmp_path, signed_members, problem, monkeypatch):
    files, revision = signed_members
    expected = "invoice"
    if problem == "bad_signature":
        checkpoint = json.loads(files["final-checkpoint.json"])
        checkpoint["root"] = "0" * 64
        files["final-checkpoint.json"] = json.dumps(checkpoint).encode("utf-8")
        expected = "signature or stream binding failed"
    if problem == "inner_traversal":
        files["archive/../../unexpected"] = b"unsafe"
    outer = outer_members(files)
    if problem == "missing":
        del outer["result.json"]
    elif problem == "traversal":
        outer["../result.json"] = b"unsafe"
    elif problem == "oversize":
        monkeypatch.setattr(evidence, "MAX_EXPANDED_BYTES", 12)
        expected = "exceeded its limit"
    elif problem == "malformed":
        outer["bundle.json"] = b'{"filename":"other","filename":"another"}'
        expected = "Duplicate field"
    elif problem == "inner_hash":
        outer[evidence.BUNDLE] += b"changed"
        expected = "Inner invoice bundle"
    if problem == "duplicate":
        with pytest.warns(UserWarning, match="Duplicate name"):
            archive = as_zip([*outer.items(), ("result.json", b"duplicate")])
    else:
        archive = as_zip(outer.items())
    artifact = metadata(archive)
    if problem == "outer_hash":
        artifact["digest"] = "sha256:" + "0" * 64
        expected = "differs from exact-run metadata"
    output = tmp_path / "download"
    with pytest.raises(ValueError, match=expected):
        evidence.verify_downloaded_invoice(archive, artifact, revision, output)
    assert not output.exists()
