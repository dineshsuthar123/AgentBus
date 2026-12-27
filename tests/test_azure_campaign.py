"""Offline campaign accounting and custody. No live credentials or data-plane calls."""

import json
import platform
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest

from scripts.qualification import azure_campaign as campaign
from scripts.qualification.azure_budget import (
    MANIFEST,
    MAX_NANO_USD,
    PIN,
    Budget,
    digest,
    encode,
    persist,
    reviewed,
)
from scripts.qualification.azure_preflight import proposal
from scripts.qualification.live import check_fit


def load(path):
    return json.loads(path.read_bytes())


@pytest.fixture()
def inputs(tmp_path, monkeypatch):
    root = tmp_path / "owner"
    root.mkdir()
    marker = root / "custody.json"
    persist(marker, {"roots": {platform.system(): str(root.resolve())}})
    monkeypatch.setenv(campaign.CLAIMS, str(root))
    hosts = {"Windows": "1" * 64, "Linux": "2" * 64}
    hosts[platform.system()] = digest(platform.node().encode())
    route = proposal().model_dump(mode="json")["routes"]["default"]
    route["response_model"] = "documented-wire-id"
    roles = {role: route for role in proposal().routes}
    now = datetime.now(UTC)
    expires = (now + timedelta(minutes=20)).isoformat()
    mapping = {
        "endpoint_sha256": "3" * 64,
        "observed_at": now.isoformat(),
        "version_upgrade_option": "NoAutoUpgrade",
        "routes": roles,
    }
    sheet = {"unit": "fixture, not live prices"}
    terms = {
        "valid_until": expires,
        "deployment_record_sha256": digest(encode(mapping)),
        "input_bound": "utf8-wire-bytes-plus-framing",
        "framing_tokens": 3900,
    }
    records = {
        "deployment_record": mapping,
        "request": {
            "campaign_id": "test-fixture",
            "hosts": hosts,
            "api_mode": "responses",
            "source_sha": "a" * 40,
            "wheel_sha256": "b" * 64,
            "expires": expires,
            "ceiling_nano_usd": MAX_NANO_USD,
            "custody_sha256": digest(marker.read_bytes()),
        },
        "arm": {
            "endpoint_sha256": mapping["endpoint_sha256"],
            "observed_at": mapping["observed_at"],
            "region": route["region"],
            "value": [
                {
                    "name": route["deployment"],
                    "sku": {"name": route["sku"]},
                    "properties": {
                        "model": {
                            "format": "OpenAI",
                            "name": route["model"],
                            "version": route["version"],
                        },
                        "versionUpgradeOption": "NoAutoUpgrade",
                        "provisioningState": "Succeeded",
                    },
                }
            ],
        },
        "price_sheet": sheet,
        "text_only_contract": {
            **terms,
            "price_sheet_sha256": digest(encode(sheet)),
            "billing": "text-token-only-no-additional-charges",
            "rates_nano_usd": {
                "input": 50,
                "cached_input": 100,
                "output": 500,
                "reasoning": 800,
            },
        },
        "framing_proof": {
            **terms,
            "api_mode": "responses",
            "deployments": {
                route["deployment"]: {
                    "response_model": route["response_model"],
                    "response_model_basis": "offline wire identity test",
                    "api_limits_basis": "offline API identity test",
                    "byte_bound_basis": "offline byte bound test",
                    "framing_basis": "offline framing test",
                }
            },
        },
    }
    source = tmp_path / "inputs"
    source.mkdir()
    for k, v in records.items():
        persist(source / (k + ".json"), v)
    return source


def authorize(tmp_path, inputs, monkeypatch):
    draft = tmp_path / "draft"
    result = campaign.prepare(draft, inputs)
    path = draft / f"docs-{platform.system()}-{sys.flags.utf8_mode}.json"
    monkeypatch.setenv(MANIFEST, str(path))
    monkeypatch.setenv(PIN, digest(path.read_bytes()))
    monkeypatch.setenv(campaign.CAMPAIGN_PIN, result["campaign_sha256"])
    monkeypatch.setenv(campaign.CONSENT, result["campaign_sha256"])
    return draft, reviewed("docs")


def test_no_export_no_prices_no_authority(tmp_path):
    draft = tmp_path / "plan"
    result = campaign.prepare(draft)
    assert result["status"] == "BLOCKED"
    assert result["total_nano_usd"] is None
    assert len(result["cells"]) == 24
    assert all(
        c["status"] == "NOT_RUN" and c["approved_nano_usd"] == 0
        for c in result["cells"]
    )
    assert not list(draft.glob("*-Windows-*.json"))


def test_24_disjoint_slots_one_shared_deployment(tmp_path, inputs):
    draft = tmp_path / "draft"
    result = campaign.prepare(draft, inputs)
    assert result["status"] == "DRAFT" and not result["authorized"]
    manifest = load(draft / "campaign.json")
    cells = manifest["cells"]
    assert len(cells) == len({c["approval_id"] for c in cells}) == 24
    assert manifest["sends"] == 184
    assert manifest["max_input_tokens"] == 8269824
    assert manifest["max_output_tokens"] == 704512
    assert manifest["total_nano_usd"] == 8269824 * 100 + 704512 * 800 <= MAX_NANO_USD
    for c in cells:
        path = draft / f"{c['case']}-{c['system']}-{c['utf8_mode']}.json"
        assert digest(path.read_bytes()) == c["budget_sha256"]
        budget = Budget.model_validate_json(path.read_bytes())
        check_fit(budget)
        assert (
            budget.authorized_nano_usd
            == budget.nano_usd * budget.request_limit
            == c["allocation_nano_usd"]
        )
        assert budget.routes["coder"].response_model == "documented-wire-id"


@pytest.mark.parametrize("rate", [4000, 100000])
def test_ceiling_holds_for_whole_campaign(tmp_path, inputs, rate):
    path = inputs / "text_only_contract.json"
    data = load(path)
    data["rates_nano_usd"]["input"] = rate
    path.write_bytes(encode(data))
    draft = tmp_path / "draft"
    result = campaign.prepare(draft, inputs)
    assert result["total_nano_usd"] > MAX_NANO_USD and result["status"] == "BLOCKED"
    assert not list(draft.glob("*-Linux-*.json"))


@pytest.mark.parametrize(
    "case",
    [
        "auto",
        "version",
        "region",
        "price",
        "wire",
        "framing",
        "stale",
        "cap",
        "host",
        "api",
    ],
)
def test_reject_unsubstantiated_export(inputs, case):
    raw = campaign.inputs(inputs)
    export = {k: json.loads(v) for k, v in raw.items()}
    arm = export["arm"]
    props = arm["value"][0]["properties"]
    proof = next(iter(export["framing_proof"]["deployments"].values()))
    if case == "auto":
        props["versionUpgradeOption"] = "OnceNewDefaultVersionAvailable"
    elif case == "version":
        props["model"]["version"] = "drift"
    elif case == "region":
        arm["region"] = "changed"
    elif case == "price":
        export["price_sheet"] = {"other": "subscription"}
    elif case == "wire":
        proof["response_model"] = "arbitrary"
    elif case == "framing":
        del proof["framing_basis"]
    elif case == "stale":
        arm["observed_at"] = "2000-01-01T00:00:00Z"
    elif case == "cap":
        export["request"]["ceiling_nano_usd"] = MAX_NANO_USD + 1
    elif case == "host":
        export["request"]["hosts"]["Linux"] = export["request"]["hosts"]["Windows"]
    else:
        export["request"]["api_mode"] = "chat_completions"
    with pytest.raises(ValueError):
        campaign.plan({k: encode(v) for k, v in export.items()})


def test_restored_directory_lost_response_and_concurrent_claims(
    tmp_path, inputs, monkeypatch
):
    draft, budget = authorize(tmp_path, inputs, monkeypatch)

    def attempt(_):
        try:
            return campaign.claim(budget)
        except (ValueError, OSError):
            return None

    with ThreadPoolExecutor(max_workers=3) as pool:
        assert sum(bool(row) for row in pool.map(attempt, range(5))) == 1
    restored = shutil.copytree(draft, tmp_path / "restored")
    path = restored / f"docs-{platform.system()}-{sys.flags.utf8_mode}.json"
    monkeypatch.setenv(MANIFEST, str(path))
    with pytest.raises(FileExistsError):
        campaign.claim(reviewed("docs"))
    receipt = tmp_path / "unresolved.json"
    campaign.report(restored, receipt)
    report = load(receipt)
    assert (
        report["uncertain_nano_usd"]
        == report["allocated_nano_usd"]
        == budget.authorized_nano_usd
    )
    moved = shutil.copytree(tmp_path / "owner", tmp_path / "other")
    monkeypatch.setenv(campaign.CLAIMS, str(moved))
    with pytest.raises(ValueError, match="retained"):
        campaign.claim(budget)


@pytest.mark.parametrize("field", [campaign.CAMPAIGN_PIN, campaign.CONSENT, PIN])
def test_independent_pins_required(tmp_path, inputs, monkeypatch, field):
    _draft, budget = authorize(tmp_path, inputs, monkeypatch)
    monkeypatch.setenv(field, "0" * 64)
    with pytest.raises(ValueError, match="consent"):
        campaign.claim(budget)
    assert not list((tmp_path / "owner").glob("claim-*.json"))


def test_unknown_and_known_sends_remain_charged(tmp_path, inputs, monkeypatch):
    draft, budget = authorize(tmp_path, inputs, monkeypatch)
    receipt = campaign.claim(budget)
    target = tmp_path / "live"
    target.mkdir()
    facts = {
        **receipt,
        "status": "FAIL",
        "requests": 2,
        "unreconciled": 1,
        "reserved_nano_usd": 2 * budget.nano_usd,
    }
    persist(target / "usage-1.json", {"sequence": 1, "input": 100, "output": 10})
    persist(
        target / "history.json",
        {"attempts": [{"error_category": "model_provider_error"}]},
    )
    persist(target / "outcome.json", facts)
    campaign.finish(budget, facts, target)
    summary = tmp_path / "report.json"
    campaign.report(draft, summary)
    report = load(summary)
    assert report["usage_upper_nano_usd"] == 100 * 100 + 10 * 800
    (attempt,) = [r for r in report["cells"] if r["status"] == "FAIL"]
    assert attempt["attempt_errors"] == ["model_provider_error"]
    assert report["uncertain_nano_usd"] == budget.nano_usd
    assert report["allocated_nano_usd"] == budget.authorized_nano_usd
    with pytest.raises(FileExistsError):
        campaign.claim(budget)


def test_approved_hash_cannot_hide_a_missing_cell(tmp_path, inputs, monkeypatch):
    draft, budget = authorize(tmp_path, inputs, monkeypatch)
    file = draft / "campaign.json"
    manifest = load(file)
    manifest["cells"].pop()
    file.write_bytes(encode(manifest))
    for pin in (campaign.CAMPAIGN_PIN, campaign.CONSENT):
        monkeypatch.setenv(pin, digest(file.read_bytes()))
    with pytest.raises(ValueError, match="Campaign"):
        campaign.claim(budget)
    assert not list((tmp_path / "owner").glob("claim-*.json"))


def test_refresh_and_new_wheel_keep_consumed_slot(tmp_path, inputs, monkeypatch):
    _, first = authorize(tmp_path, inputs, monkeypatch)
    campaign.claim(first)
    file = inputs / "request.json"
    changed = load(file)
    changed.update(source_sha="d" * 40, wheel_sha256="e" * 64)
    file.write_bytes(encode(changed))
    _, second = authorize(tmp_path / "refresh", inputs, monkeypatch)
    assert first.approval_id == second.approval_id
    with pytest.raises(FileExistsError):
        campaign.claim(second)
    terms = inputs / "text_only_contract.json"
    price = load(terms)
    price["rates_nano_usd"]["cached_input"] -= 1
    terms.write_bytes(encode(price))
    _, repriced = authorize(tmp_path / "repriced", inputs, monkeypatch)
    with pytest.raises(ValueError, match="allocations changed"):
        campaign.claim(repriced)
