"""Independent test identities. These keys and observations confer no release authority."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from scripts.qualification import __main__ as runner
from scripts.qualification.assessment import assess, candidate, ledger
from scripts.qualification.external import (
    CASES,
    Evidence,
    Policy,
    Review,
    canonical,
    contract,
    decode,
    digest,
    identity,
    receive,
)
from scripts.qualification.inventory import inventory
from scripts.qualification.requirements import ASSERTIONS, EXTRA

NOW = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)
SHA = "a" * 40
CONFIG = "b" * 64
ARTIFACTS = {"test.whl": digest(b"wheel")}


def stamp(hours):
    return (NOW + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def signed(key, **fields):
    return {**fields, "signature": key.sign(canonical(fields)).hex()}


@pytest.fixture(scope="module")
def catalog():
    return inventory({"sha": SHA}, {}, runner.GATES)


class Fixture:
    def __init__(self, tmp_path, catalog, gate="terminal", profile="native"):
        self.store = tmp_path / "external"
        self.packet = tmp_path / "incoming"
        self.packet.mkdir()
        self.state = {
            "inputs": {
                "source": {"sha": SHA, "tree": "b" * 40, "clean": True},
                "artifacts": ARTIFACTS,
                "config_sha256": CONFIG,
            },
            "gates": {},
            "history": {},
        }
        self.state["identity"] = digest(runner.encoded(self.state["inputs"]))
        self.scope = profile + "/" + gate
        self.contract = contract(profile, gate, self.state, catalog["capabilities"])
        self.keys = {name: Ed25519PrivateKey.generate() for name in ("lab", "auditor")}
        ci = {
            "repository": "dineshsuthar123/AgentBus",
            "repository_id": 1295666253,
            "app_id": 15368,
            "workflow": ".github/workflows/ci.yml",
            "branch": "main",
            "event": "push",
            "commit": SHA,
            "run_id": 217,
            "attempt": 1,
        }
        self.policy = Policy.model_validate(
            {
                "version": "syndra-trust-v1",
                "campaign_sha256": self.state["identity"],
                "max_age_days": 5,
                "heads": {},
                "signers": {
                    name: {
                        "ed25519": key.public_key()
                        .public_bytes(Encoding.Raw, PublicFormat.Raw)
                        .hex(),
                        "role": "producer" if name == "lab" else "reviewer",
                        "scopes": [self.scope],
                        "revoked": False,
                    }
                    for name, key in self.keys.items()
                },
                "configurations": {
                    self.scope: dict.fromkeys(self.contract["expected"], CONFIG)
                },
                "ci": {self.scope: ci} if gate == "matrix" else {},
            }
        )
        self.body = {
            "version": "syndra-evidence-v1",
            "contract": copy.deepcopy(self.contract),
            "producer": "lab",
            "started": stamp(-2),
            "finished": stamp(-1),
            "attachments": {},
            "ci": ci if gate == "matrix" else None,
            "supersedes": None,
        }
        for cell, cases in self.contract["expected"].items():
            self.attach(
                cell,
                {
                    "version": "syndra-observation-v1",
                    "cell": cell,
                    "platform_version": "test-1.0",
                    "configuration_sha256": CONFIG,
                    "outcomes": {
                        case: {
                            "status": "PASS",
                            "executions": 1,
                            "record_sha256": digest((cell + case).encode()),
                        }
                        for case in cases
                    },
                },
            )

    def attach(self, cell, value):
        data = canonical(value)
        (self.packet / f"{cell}.json").write_bytes(data)
        self.body["attachments"][cell] = digest(data)

    def import_packet(self, key=None):
        body = signed(key or self.keys["lab"], **self.body)
        (self.packet / "evidence.json").write_bytes(canonical(body))
        return receive(self.packet, self.store, self.contract)

    def run(self, stage=None, *, now=NOW):
        return ledger(self.store, self.contract, self.policy, now, stage=stage)

    def review(self, receipt, *, key=None, **changes):
        fields = {
            "version": "syndra-review-v1",
            "scope": self.scope,
            "evidence_sha256": receipt,
            "reviewer": "auditor",
            "decision": "ACCEPT",
            "decided": stamp(0),
            "expires": stamp(36),
            "rationale_sha256": CONFIG,
            "supersedes": None,
            **changes,
        }
        return Review.model_validate(signed(key or self.keys["auditor"], **fields))


def test_every_operation_has_stable_assertions_but_no_implicit_execution(catalog):
    rows = catalog["capabilities"]
    assert len({r["operation_id"] for r in rows}) == len(rows)
    assert all(
        r["requirements"]
        and all(
            result == {"state": "NOT_RUN", "executed_cases": {}}
            for result in r["acceptance"].values()
        )
        for r in rows
    )
    for kind, names in EXTRA.items():
        assert kind in ASSERTIONS
        assert names <= {
            r["interface"] for r in rows if kind in r["requirements"].values()
        }
    assert set(CASES) == {k for k, gate in runner.GATES.items() if not gate["command"]}


def test_accepted_operation_is_not_overall_readiness_or_cross_profile(
    tmp_path, catalog
):
    fx = Fixture(tmp_path, catalog, "assurance", "self-hosted")
    receipt = fx.import_packet()
    assert fx.run()["state"] == "BLOCKED"
    assert fx.run(receipt)["state"] == "BLOCKED"
    result = fx.run(fx.review(receipt))
    assert result["state"] == "BLOCKED" and "checkpoint" in result["reason"]
    fx.policy.heads[fx.scope] = result["head"]
    assert fx.run()["state"] == "PASS"
    report = assess(
        tmp_path,
        fx.state,
        fx.policy,
        NOW,
        runner.GATES,
        copy.deepcopy(catalog),
        runner.evidence_files,
    )
    row = next(
        r
        for r in report["capabilities"]
        if r["interface"] == "POST /v1/actions/{action_id}/execute"
    )
    assert row["acceptance"]["self-hosted"]["state"] == "PASS"
    assert row["acceptance"]["saas"]["state"] == "BLOCKED"
    assert set(row["acceptance"]["self-hosted"]["executed_cases"]) == set(
        row["requirements"]
    )
    assert all(r["state"] == "BLOCKED" for r in report["profiles"].values())
    assert report["profiles"]["native"]["gates"]["fleet"]["applicable"] is False
    assert report["profiles"]["native"]["gates"]["fleet"]["reason"]
    fx.state["history"]["wheel"] = [{"state": "FAIL"}]
    fx.contract = contract(
        "self-hosted", "assurance", fx.state, catalog["capabilities"]
    )
    assert fx.run()["state"] == "BLOCKED"


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("candidate", "d" * 40),
        ("source_tree", "e" * 40),
        ("artifacts", {"test.whl": "f" * 64}),
        ("configuration_sha256", "0" * 64),
        ("profile", "saas"),
        ("procedure", "terminal-v2"),
        ("workload", "other"),
        ("gate", "assurance"),
        ("expected", {}),
        ("campaign_sha256", "f" * 64),
    ],
)
def test_exact_contract_from_checkout(tmp_path, catalog, field, replacement):
    fx = Fixture(tmp_path, catalog)
    fx.body["contract"][field] = replacement
    with pytest.raises(ValueError, match="contract"):
        fx.import_packet()


def test_local_distribution_and_source_are_rechecked(tmp_path, catalog, monkeypatch):
    fx = Fixture(tmp_path, catalog)
    monkeypatch.setattr(runner, "source", lambda: fx.state["inputs"]["source"])
    (tmp_path / "campaign.json").write_bytes(runner.encoded(fx.state))
    wheel = tmp_path / "test.whl"
    wheel.write_bytes(b"wheel")
    assert candidate(tmp_path, tmp_path, runner) == fx.state
    wheel.write_bytes(b"changed")
    with pytest.raises(ValueError, match="artifacts"):
        candidate(tmp_path, tmp_path, runner)
    monkeypatch.setattr(runner, "source", lambda: {"clean": False})
    with pytest.raises(ValueError, match="revision"):
        candidate(tmp_path, tmp_path, runner)


@pytest.mark.parametrize(
    "corrupt",
    [
        "extra",
        "zip",
        "path",
        "secret",
        "missing",
        "oversized",
        "changed",
        "hidden",
        "external",
        "duplicate",
        "wrong-cell",
        "hardlink",
        "zero",
        "unknown",
    ],
)
def test_untrusted_packets_are_inert(tmp_path, catalog, corrupt):
    fx = Fixture(tmp_path, catalog)
    cell = "linux-terminal"
    path = fx.packet / f"{cell}.json"
    obs = decode(path.read_bytes())
    if corrupt == "extra":
        (fx.packet / "extra.py").write_text("raise SystemExit(77)")
    elif corrupt == "zip":
        import zipfile

        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("../../unsafe", "must never be created")
        fx.body["attachments"][cell] = digest(path.read_bytes())
    elif corrupt == "path":
        fx.body["attachments"]["../outside"] = CONFIG
    elif corrupt == "secret":
        fx.attach(cell, {**obs, "platform_version": "github_pat_example"})
    elif corrupt == "missing":
        path.unlink()
    elif corrupt == "oversized":
        path.write_bytes(b" " * 512_001)
    elif corrupt == "changed":
        path.write_bytes(path.read_bytes() + b" ")
    elif corrupt == "hidden":
        fx.attach(cell, {**obs, "api_key": "private"})
    elif corrupt == "external":
        fx.attach(cell, {**obs, "$ref": "https://example.invalid/secret"})
    elif corrupt == "duplicate":
        path.write_bytes(b'{"cell":"linux-terminal",' + path.read_bytes()[1:])
        fx.body["attachments"][cell] = digest(path.read_bytes())
    elif corrupt == "wrong-cell":
        fx.attach(cell, {**obs, "cell": "windows-terminal"})
    elif corrupt == "hardlink":
        (tmp_path / "alias").hardlink_to(path)
    elif corrupt == "zero":
        obs["outcomes"]["paste"]["executions"] = 0
        fx.attach(cell, obs)
    else:
        fx.body["public_key"] = CONFIG
    with pytest.raises((ValueError, FileNotFoundError)):
        fx.import_packet()
    assert not fx.store.exists() and not (tmp_path / "unsafe").exists()


@pytest.mark.parametrize(
    "corrupt",
    [
        "matrix-cell",
        "case",
        "repository_id",
        "event",
        "branch",
        "commit",
        "workflow",
        "attempt",
        "run_id",
        "app_id",
        "config",
        "no-ci",
    ],
)
def test_matrix_requires_all_cells_and_pinned_ci(tmp_path, catalog, corrupt):
    fx = Fixture(tmp_path, catalog, "matrix")
    assert len(fx.body["attachments"]) == 16
    if corrupt == "matrix-cell":
        fx.body["attachments"].popitem()
    elif corrupt == "case":
        cell = "windows-cp311-utf8-0"
        obs = decode((fx.packet / (cell + ".json")).read_bytes())
        del obs["outcomes"]["shell"]
        fx.attach(cell, obs)
    elif corrupt == "config":
        fx.policy.configurations[fx.scope]["windows-cp311-utf8-0"] = "0" * 64
    elif corrupt == "no-ci":
        fx.body["ci"] = None
    else:
        fx.body["ci"][corrupt] = {
            "workflow": ".github/workflows/enterprise-preview.yml",
            "event": "pull_request",
            "branch": "feature",
            "commit": "d" * 40,
        }.get(corrupt, 4)
    with pytest.raises(ValueError):
        fx.run(fx.import_packet())


@pytest.mark.parametrize(
    "corrupt",
    [
        "forged",
        "self",
        "untrusted",
        "scope",
        "evidence",
        "expired",
        "revoked",
        "stale",
        "second-key-identity",
        "producer",
        "signature",
        "future",
    ],
)
def test_independence_and_trust_cannot_come_from_packet(tmp_path, catalog, corrupt):
    fx = Fixture(tmp_path, catalog)
    if corrupt == "producer":
        with pytest.raises(ValueError, match="signature"):
            fx.run(fx.import_packet(Ed25519PrivateKey.generate()))
        return
    receipt = fx.import_packet()
    fx.run(receipt)
    changes = {
        "self": {"reviewer": "lab", "key": fx.keys["lab"]},
        "untrusted": {"reviewer": "unknown"},
        "scope": {"scope": "saas/assurance"},
        "evidence": {"evidence_sha256": CONFIG},
        "forged": {"key": Ed25519PrivateKey.generate()},
        "expired": {"decided": stamp(-1), "expires": stamp(0)},
        "future": {"decided": stamp(2)},
    }.get(corrupt, {})
    item = fx.review(receipt, **changes)
    if corrupt == "revoked":
        fx.policy.signers["auditor"].revoked = True
    if corrupt == "second-key-identity":
        fx.policy.signers["auditor"].ed25519 = fx.policy.signers["lab"].ed25519
    if corrupt == "signature":
        item.rationale_sha256 = "d" * 64
    with pytest.raises(ValueError):
        fx.run(item, now=NOW + timedelta(days=7) if corrupt == "stale" else NOW)
    assert len(list((fx.store / fx.scope).glob("*.json"))) == 1


def test_append_only_failures_and_expiry_revocation_and_rollback(tmp_path, catalog):
    fx = Fixture(tmp_path, catalog)
    cell = "windows-terminal"
    passed = decode((fx.packet / (cell + ".json")).read_bytes())
    failed = copy.deepcopy(passed)
    failed["outcomes"]["screen-reader"]["status"] = "FAIL"
    fx.attach(cell, failed)
    first = fx.import_packet()
    assert fx.run(first)["state"] == "FAIL"
    with pytest.raises(ValueError, match="failed"):
        fx.run(fx.review(first))
    rejection = fx.review(first, decision="REJECT")
    fx.run(rejection)
    fx.attach(cell, passed)
    with pytest.raises(ValueError, match="predecessor"):
        fx.run(fx.import_packet())
    fx.body["supersedes"] = first
    second = fx.import_packet()
    assert fx.run(second)["state"] == "BLOCKED"
    accept = fx.review(second, supersedes=identity(rejection))
    fx.policy.heads[fx.scope] = fx.run(accept)["head"]
    assert fx.run()["state"] == "PASS"
    assert fx.run(now=NOW + timedelta(hours=36))["state"] == "BLOCKED"
    fx.policy.signers["lab"].revoked = True
    assert fx.run()["state"] == "BLOCKED"
    fx.policy.signers["lab"].revoked = False
    revoke = fx.review(second, decision="REVOKE", supersedes=identity(accept))
    result = fx.run(revoke)
    assert result["state"] == "BLOCKED"
    assert [r["observed"] for r in result["history"]] == ["FAIL", "PASS"]
    with pytest.raises(ValueError):
        fx.run(fx.review(second, supersedes=identity(revoke)))
    fx.policy.heads[fx.scope] = result["head"]
    (fx.store / fx.scope / "00000005.json").unlink()
    assert fx.run()["state"] == "BLOCKED"


def test_tampering_with_stored_data_breaks_readiness(tmp_path, catalog):
    fx = Fixture(tmp_path, catalog)
    receipt = fx.import_packet()
    fx.run(receipt)
    fx.policy.heads[fx.scope] = fx.run(fx.review(receipt))["head"]
    assert fx.run()["state"] == "PASS"
    path = fx.store / "receipts" / f"{receipt}.json"
    payload = json.loads(path.read_bytes())
    assert identity(Evidence.model_validate(payload["evidence"])) == receipt
    payload["attachments"]["linux-terminal"] += " "
    path.write_bytes(canonical(payload))
    result = assess(
        tmp_path,
        fx.state,
        fx.policy,
        NOW,
        runner.GATES,
        copy.deepcopy(catalog),
        runner.evidence_files,
    )
    terminal = result["profiles"]["native"]["gates"]["terminal"]
    assert terminal["state"] == "BLOCKED" and "Invalid" in terminal["reason"]


def test_separate_execution_requires_real_latest_attempt_and_exact_inputs(
    tmp_path, catalog, monkeypatch
):
    from scripts.qualification.assessment import automated

    fx = Fixture(tmp_path, catalog)
    monkeypatch.setattr(runner, "source", lambda: fx.state["inputs"]["source"])
    (tmp_path / "test.whl").write_bytes(b"wheel")
    runner.save(tmp_path / "campaign.json", fx.state)
    name = "control"
    spec = runner.GATES[name]
    extra = tmp_path / "executions" / name
    run = copy.deepcopy(fx.state)
    run["inputs"]["config_sha256"] = "f" * 64
    run["identity"] = digest(runner.encoded(run["inputs"]))
    run["gates"][name] = {"state": "PASS"}
    runner.save(extra / "campaign.json", run)

    def check():
        state = candidate(tmp_path, tmp_path, runner)
        return automated(tmp_path, state, name, spec, runner.evidence_files)["state"]

    assert check() == "BLOCKED"
    from types import SimpleNamespace

    from scripts.qualification.evidence import CONTROL, VERDICT

    args = SimpleNamespace(dist=tmp_path, service=None, studio=None)
    expected = "\n".join([*("acceptance: " + label for label in CONTROL), VERDICT])
    monkeypatch.setattr(runner, "snapshot", lambda _: run["inputs"])
    monkeypatch.setattr(
        runner.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(
            returncode=0, stdout=expected.encode(), stderr=b""
        ),
    )
    record = runner.execute(name, extra, args, run["inputs"], run["identity"])
    path = extra / name / record["attempt"] / "result.json"
    run["history"][name] = [record]
    run["gates"][name] = record
    runner.save(extra / "campaign.json", run)
    assert check() == "PASS"
    path.write_bytes(b"{}")
    assert check() == "BLOCKED"
    run["inputs"]["source"]["sha"] = "e" * 40
    run["identity"] = digest(runner.encoded(run["inputs"]))
    runner.save(extra / "campaign.json", run)
    with pytest.raises(ValueError, match="mismatched"):
        check()


def test_cli_intake_stages_leave_original_campaign_intact(
    tmp_path, catalog, monkeypatch, capsys
):
    from scripts.qualification import assessment

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(assessment, "datetime", Frozen)
    fx = Fixture(tmp_path, catalog)
    output = tmp_path / "trusted"
    source = tmp_path / "checkout"
    source.mkdir()
    monkeypatch.chdir(source)
    monkeypatch.setattr(assessment, "ROOT", source)
    monkeypatch.setattr(assessment, "inventory", lambda *a: copy.deepcopy(catalog))
    monkeypatch.setattr(runner, "source", lambda: fx.state["inputs"]["source"])
    original = runner.save(output / "campaign.json", fx.state)
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "test.whl").write_bytes(b"wheel")
    policy = tmp_path / "authority" / "policy.json"
    runner.save(policy, fx.policy.model_dump())
    common = ["--output", str(output), "--dist", str(dist)]
    scope = [*common, "--profile", "native", "--gate", "terminal"]
    trust = ["--policy", str(policy)]
    assert assessment.cli(["contract", *scope]) == 0
    assert json.loads(capsys.readouterr().out) == fx.contract
    runner.save(fx.packet / "evidence.json", signed(fx.keys["lab"], **fx.body))
    assert assessment.cli(["receive", *scope, "--packet", str(fx.packet)]) == 0
    receipt = capsys.readouterr().out.strip()
    assert assessment.cli(["verify", *scope, *trust, "--receipt", receipt]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "BLOCKED"
    review = tmp_path / "decision.json"
    runner.save(review, fx.review(receipt).model_dump())
    assert assessment.cli(["review", *scope, *trust, "--decision", str(review)]) == 0
    head = json.loads(capsys.readouterr().out)["head"]
    fx.policy.heads[fx.scope] = head
    runner.save(policy, fx.policy.model_dump())
    assert assessment.cli(["assess", *common, *trust]) == 1
    report = json.loads(next((output / "assessments").glob("*.json")).read_bytes())
    assert report["profiles"]["native"]["gates"]["terminal"]["state"] == "PASS"
    assert digest((output / "campaign.json").read_bytes()) == original
