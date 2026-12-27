"""Prepare private Azure drafts without credentials or provider access."""

from __future__ import annotations

import argparse
import json
import os
import platform
from datetime import UTC, datetime, timedelta
from itertools import product
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, ValidationError

from .azure_budget import (
    MANIFEST,
    MAX_NANO_USD,
    PIN,
    Budget,
    Contract,
    Deployments,
    Digest,
    Name,
    Positive,
    PriceContract,
    digest,
    encode,
    persist,
)
from .evidence import require
from .live_cases import CASES, contract

CAMPAIGN_PIN = "SYNDRA_AZURE_CAMPAIGN_SHA256"
CONSENT = "SYNDRA_AZURE_PRIVATE_SOURCE_SHA256"
CLAIMS = "SYNDRA_AZURE_CLAIMS"
HOSTS = ("Windows", "Linux")
LIMITS = (
    "request_limit",
    "logical_tokens",
    "wire_bytes",
    "generation_tokens",
    "framing_tokens",
)
Basis = Annotated[str, Field(min_length=16, max_length=8192)]


class Request(Contract):
    campaign_id: str = Field(pattern="^[a-z0-9][a-z0-9-]{7,31}$")
    custody_sha256: Digest
    source_sha: str = Field(pattern="^[0-9a-f]{40}$")
    wheel_sha256: Digest
    hosts: dict[Literal["Windows", "Linux"], Digest]
    api_mode: Literal["responses", "chat_completions"]
    expires: datetime
    ceiling_nano_usd: int = Field(gt=0, le=MAX_NANO_USD)


class Support(Contract):
    """Reviewed deployment-specific evidence, independent of pricing."""

    response_model: Name
    response_model_basis: Basis
    api_limits_basis: Basis
    byte_bound_basis: Basis
    framing_basis: Basis


class Proof(Contract):
    deployment_record_sha256: Digest
    api_mode: Literal["responses", "chat_completions"]
    input_bound: Literal["utf8-wire-bytes-plus-framing"]
    framing_tokens: Positive
    valid_until: datetime
    deployments: dict[Name, Support]


INPUTS = {
    "request": Request,
    "deployment_record": Deployments,
    "text_only_contract": PriceContract,
    "framing_proof": Proof,
    "arm": None,
    "price_sheet": None,
}


def read(path):
    require(
        not path.is_symlink()
        and path.is_file()
        and 0 < path.stat().st_size <= 1_048_576,
        "Missing or invalid " + path.name,
    )
    return path.read_bytes()


def validate(raw):
    """Cross-check reviewed mapping against the independent ARM projection."""
    request = Request.model_validate_json(raw["request"])
    mapping = Deployments.model_validate_json(raw["deployment_record"])
    terms = PriceContract.model_validate_json(raw["text_only_contract"])
    proof = Proof.model_validate_json(raw["framing_proof"])
    arm = json.loads(raw["arm"])
    sheet = json.loads(raw["price_sheet"])
    now = datetime.now(UTC)
    require(
        request.expires.tzinfo
        and request.expires > now
        and set(request.hosts) == set(HOSTS)
        and len(set(request.hosts.values())) == 2
        and "0" * 64
        not in (request.wheel_sha256, request.custody_sha256, *request.hosts.values())
        and request.source_sha != "0" * 40,
        "Supply distinct Windows and hosted Linux identities, delivered source, wheel, custody and future expiry",
    )
    require(
        terms.deployment_record_sha256
        == proof.deployment_record_sha256
        == digest(raw["deployment_record"])
        and terms.price_sheet_sha256 == digest(raw["price_sheet"])
        and isinstance(sheet, dict)
        and sheet
        and terms.valid_until.tzinfo
        and terms.valid_until >= request.expires
        and proof.valid_until.tzinfo
        and proof.valid_until >= request.expires
        and proof.api_mode == request.api_mode
        and proof.framing_tokens == terms.framing_tokens,
        "Missing or mismatched pricing, API or framing substantiation",
    )
    try:
        observed_at = datetime.fromisoformat(arm["observed_at"])
    except ValueError:
        raise ValueError("Invalid ARM observation timestamp") from None
    items = {row["name"]: row for row in arm["value"]}
    require(
        len(items) == len(arm["value"])
        and set(items)
        == set(proof.deployments)
        == {r.deployment for r in mapping.routes.values()}
        and arm["endpoint_sha256"] == mapping.endpoint_sha256
        and mapping.observed_at.tzinfo
        and observed_at == mapping.observed_at
        and now - timedelta(hours=1) <= mapping.observed_at <= now,
        "Incomplete, stale or mismatched ARM export",
    )
    for route in mapping.routes.values():
        item = items[route.deployment]
        props = item["properties"]
        model = props["model"]
        require(
            model["format"] == "OpenAI"
            and model["name"] == route.model
            and model["version"] == route.version
            and item["sku"]["name"] == route.sku
            and arm["region"] == route.region
            and props["versionUpgradeOption"] == "NoAutoUpgrade"
            and props["provisioningState"] == "Succeeded"
            and proof.deployments[route.deployment].response_model
            == route.response_model,
            "ARM deployment differs, is mutable or lacks exact wire model evidence",
        )
    return request, mapping, terms


def plan(raw):
    """Regenerate the complete matrix for both preparation and authorization."""
    config = validate(raw) if raw else None
    rows, budgets = [], {}
    for name, system, mode in product(sorted(CASES), HOSTS, (0, 1)):
        case = contract(name)
        limits = {key: case[key] for key in LIMITS}
        cell = {"case": name, "system": system, "utf8_mode": mode}
        key = f"{name}-{system}-{mode}"
        row = dict(
            **cell,
            **limits,
            attempts=1,
            seconds=case["seconds"],
            case_contract_sha256=digest(encode(case)),
            allocation_nano_usd=None,
        )
        if config:
            req, mapping, terms = config
            require(
                terms.framing_tokens <= limits["framing_tokens"],
                "Framing exceeds the reviewed bound",
            )
            # Stable slot across fresh exports, host replacements and candidate changes.
            slot = digest(encode([req.campaign_id, key]))
            per_send = terms.rates_nano_usd.upper_nano_usd(
                limits["wire_bytes"] + limits["framing_tokens"],
                limits["generation_tokens"],
            )
            allocation = per_send * limits["request_limit"]
            row.update(
                approval_id=slot,
                per_send_nano_usd=per_send,
                allocation_nano_usd=allocation,
            )
            if allocation > req.ceiling_nano_usd:
                rows.append(row)
                continue
            budget = Budget(
                version="syndra.azure-budget.v2",
                **cell,
                **limits,
                approval_id=slot,
                host_sha256=req.hosts[system],
                source_sha=req.source_sha,
                wheel_sha256=req.wheel_sha256,
                endpoint_sha256=mapping.endpoint_sha256,
                api_mode=req.api_mode,
                routes=mapping.routes,
                rates_nano_usd=terms.rates_nano_usd,
                authorized_nano_usd=allocation,
                expires=req.expires,
                deployment_record_sha256=terms.deployment_record_sha256,
                text_only_contract_sha256=digest(raw["text_only_contract"]),
            )
            data = budget.model_dump(mode="json")
            budgets[key] = data
            row["budget_sha256"] = digest(encode(data))
        rows.append(row)
    total = sum(x["allocation_nano_usd"] for x in rows) if raw else None
    ceiling = config[0].ceiling_nano_usd if config else MAX_NANO_USD
    manifest = {
        "version": "syndra.azure-campaign.v1",
        "cells": rows,
        "sends": sum(x["request_limit"] for x in rows),
        "max_input_tokens": sum(
            (r["framing_tokens"] + r["wire_bytes"]) * r["request_limit"] for r in rows
        ),
        "max_output_tokens": sum(
            r["generation_tokens"] * r["request_limit"] for r in rows
        ),
        "total_nano_usd": total,
        "ceiling_nano_usd": ceiling,
        "records": {k: digest(v) for k, v in raw.items()},
    }
    return manifest, budgets


def costs(manifest):
    def money(amount):
        return "unknown" if amount is None else f"{amount / 1e9:.9f}"

    rows = [
        "| Case | Host | UTF-8 | Attempts | Sends | Tokens/send upper bound | USD maximum |",
        "|---|---|---|---|---|---|---|",
    ]
    for row in manifest["cells"]:
        tokens = sum(
            row[k] for k in ("wire_bytes", "generation_tokens", "framing_tokens")
        )
        host = "Hosted Linux" if row["system"] == "Linux" else "Windows"
        rows.append(
            f"| {row['case']} | {host} | {row['utf8_mode']} | 1 | {row['request_limit']} | {tokens} | {money(row['allocation_nano_usd'])} |"
        )
    rows.append(
        f"| Total | | | {len(manifest['cells'])} | {manifest['sends']} | | {money(manifest['total_nano_usd'])} |"
    )
    rows.append(
        f"\nCampaign ceiling USD {money(manifest['ceiling_nano_usd'])}. Preparation grants no spending authority."
    )
    return "\n".join(rows) + "\n"


def inputs(source):
    return {k: read(source / (k + ".json")) for k in INPUTS}


def prepare(output, source=None):
    raw = inputs(source) if source else {}
    manifest, budgets = plan(raw)
    output.mkdir(parents=True, exist_ok=False, mode=0o700)
    blockers = []
    if not raw:
        blockers.extend(
            [
                "Delivered main SHA and wheel digest, Windows and hosted Linux hashes, retained claims store",
                "Fresh locked ARM projection and matching role, API limit and response model records",
                "Independent byte/token and server framing proof per deployment",
                "Effective price export and reviewed all-tier text-only ceilings",
            ]
        )
    elif manifest["total_nano_usd"] > manifest["ceiling_nano_usd"]:
        blockers.append(
            "Full allocation exceeds the campaign ceiling. No budgets issued"
        )
    else:
        for name, content in raw.items():
            (output / (name + ".json")).write_bytes(content)
        for key, data in budgets.items():
            persist(output / (key + ".json"), data)
    persist(output / "campaign.json", manifest)
    persist(output / "contracts.json", {name: contract(name) for name in sorted(CASES)})
    (output / "costs.md").write_text(costs(manifest), encoding="utf-8")
    persist(
        output / "schemas.json",
        {k: v.model_json_schema() for k, v in INPUTS.items() if v},
    )
    summary = {
        "status": "BLOCKED" if blockers else "DRAFT",
        "unresolved": blockers
        + ["Independent campaign and cell approval, private-source consent"],
        "campaign_sha256": digest(encode(manifest)),
        "approved_nano_usd": 0,
        "uncertain_nano_usd": 0,
        "consumed_nano_usd": 0,
        "cells": [
            dict(
                **{key: row[key] for key in ("case", "system", "utf8_mode")},
                status="NOT_RUN",
                quality="NOT_RUN",
                trace="NOT_RUN",
                replay="NOT_RUN",
                approved_nano_usd=0,
                consumed_nano_usd=0,
                uncertain_nano_usd=0,
            )
            for row in manifest["cells"]
        ],
        "paid_calls": 0,
        "authorized": False,
        "total_nano_usd": manifest["total_nano_usd"],
    }
    persist(output / "summary.json", summary)
    return summary


def custody(directory, req):
    path = Path(os.environ[CLAIMS])
    require(path.is_absolute(), "Use an absolute claims directory")
    path = path.resolve(strict=True)
    marker = read(path / "custody.json")
    require(
        not path.is_relative_to(directory.resolve())
        and not directory.resolve().is_relative_to(path)
        and digest(marker) == req.custody_sha256
        and json.loads(marker)["roots"][platform.system()] == str(path),
        "Use the independently retained campaign ledger",
    )
    return path


def claim(budget):
    """Consume a whole cell before dispatch. Interrupted attempts never refund."""
    budget.check_host(budget.case)
    folder = Path(os.environ[MANIFEST]).parent
    raw = inputs(folder)
    manifest, budgets = plan(raw)
    encoded = encode(manifest)
    pin = digest(encoded)
    key = f"{budget.case}-{budget.system}-{budget.utf8_mode}"
    require(
        manifest["total_nano_usd"] <= manifest["ceiling_nano_usd"],
        "Campaign ceiling exceeded",
    )
    expected = encode(budgets[key])
    require(
        read(folder / "campaign.json") == encoded
        and pin == os.environ[CAMPAIGN_PIN] == os.environ[CONSENT]
        and digest(expected) == os.environ[PIN]
        and budget == Budget.model_validate_json(expected),
        "Campaign, consent, allocation or cell differs from approval",
    )
    req = Request.model_validate_json(raw["request"])
    root = custody(folder, req)
    allocations = {
        r["approval_id"]: r["allocation_nano_usd"] for r in manifest["cells"]
    }
    index = root / ("allocation-" + req.campaign_id + ".json")
    try:
        persist(index, allocations)
    except FileExistsError:
        require(read(index) == encode(allocations), "Campaign allocations changed")
    row = next(r for r in manifest["cells"] if r["approval_id"] == budget.approval_id)
    receipt = {
        "campaign_sha256": pin,
        "approval_id": budget.approval_id,
        "allocated_nano_usd": budget.authorized_nano_usd,
        "case_contract_sha256": row["case_contract_sha256"],
    }
    persist(root / ("claim-" + budget.approval_id + ".json"), receipt)
    if os.name == "posix":
        descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    return receipt


def finish(budget, facts, target):
    """Retain a first outcome, including failures. Prices are upper bounds, never invoices."""
    folder = Path(os.environ[MANIFEST]).parent
    root = custody(folder, Request.model_validate_json(read(folder / "request.json")))
    slot = budget.approval_id
    receipt = json.loads(read(root / ("claim-" + slot + ".json")))
    require(all(facts[key] == value for key, value in receipt.items()), "Claim differs")
    rates = budget.rates_nano_usd
    known = 0
    uncertain = 0
    for number in range(1, facts["requests"] + 1):
        path = target / f"usage-{number}.json"
        if not path.exists():
            uncertain += budget.nano_usd
            continue
        row = json.loads(read(path))
        require(
            row["sequence"] == number
            and 0 <= row["input"] <= budget.input_tokens
            and 0 <= row["output"] <= budget.generation_tokens,
            "Invalid usage",
        )
        known += rates.upper_nano_usd(row["input"], row["output"])
    require(
        known + uncertain <= facts["reserved_nano_usd"] <= budget.authorized_nano_usd
        and uncertain == facts["unreconciled"] * budget.nano_usd,
        "Usage differs from ledger",
    )
    history = target / "history.json"
    categories = []
    if history.is_file():
        attempts = json.loads(read(history))["attempts"]
        categories = [a["error_category"] for a in attempts if a.get("error_category")]
    detail = {
        k: facts[k]
        for k in (
            "status",
            "quality",
            "outcome",
            "failure",
            "verifier",
            "reviewer",
            "expected_rejection",
            "capture_error",
            "trace",
            "replay",
            "requests",
            "completed",
            "unreconciled",
            "reserved_nano_usd",
            "wire_reported_tokens",
            "source_sha",
            "wheel_sha256",
            "budget_sha256",
        )
        if k in facts
    }
    persist(
        root / ("outcome-" + slot + ".json"),
        dict(
            **receipt,
            **detail,
            attempt_errors=categories,
            usage_upper_nano_usd=known,
            uncertain_nano_usd=uncertain,
            outcome_sha256=digest(read(target / "outcome.json")),
        ),
    )


def report(directory, output):
    """Read back retained results without requiring an unexpired dispatch window."""
    raw = read(directory / "campaign.json")
    require(digest(raw) == os.environ[CAMPAIGN_PIN], "Campaign not pinned")
    manifest = json.loads(raw)
    request = read(directory / "request.json")
    require(digest(request) == manifest["records"]["request"], "Request differs")
    root = custody(directory, Request.model_validate_json(request))
    rows = []
    for row in manifest["cells"]:
        slot = row["approval_id"]
        claimed = root / ("claim-" + slot + ".json")
        outcome = root / ("outcome-" + slot + ".json")
        detail = {
            "status": "NOT_RUN",
            "allocated_nano_usd": 0,
            "usage_upper_nano_usd": 0,
            "uncertain_nano_usd": 0,
        }
        if claimed.exists():
            allocation = row["allocation_nano_usd"]
            detail.update(
                status="INCONCLUSIVE",
                allocated_nano_usd=allocation,
                uncertain_nano_usd=allocation,
            )
            if outcome.exists():
                try:
                    receipt = json.loads(read(outcome))
                except (OSError, ValueError):
                    pass  # A torn write keeps the entire allocation uncertain.
                else:
                    require(
                        receipt["approval_id"] == slot
                        and receipt["allocated_nano_usd"] == allocation
                        and all(
                            receipt[k] == v
                            for k, v in json.loads(read(claimed)).items()
                        )
                        and 0 <= receipt["usage_upper_nano_usd"]
                        and 0 <= receipt["uncertain_nano_usd"]
                        and receipt["usage_upper_nano_usd"]
                        + receipt["uncertain_nano_usd"]
                        <= receipt["reserved_nano_usd"]
                        <= allocation,
                        "Outcome differs from campaign",
                    )
                    detail = receipt
                    if receipt["campaign_sha256"] != digest(raw):
                        detail["prior_campaign_only"] = True
        rows.append(
            dict(
                case=row["case"],
                system=row["system"],
                utf8_mode=row["utf8_mode"],
                **detail,
            )
        )
    totals = {
        k: sum(r[k] for r in rows)
        for k in ("allocated_nano_usd", "usage_upper_nano_usd", "uncertain_nano_usd")
    }
    persist(output, dict(campaign_sha256=digest(raw), cells=rows, **totals))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="New directory, or a new JSON file for --report-ledger",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--inputs", type=Path, help="Private approved export directory")
    mode.add_argument("--report-ledger", type=Path, help="Pinned campaign directory")
    args = parser.parse_args()
    try:
        if args.report_ledger:
            report(args.report_ledger, args.output)
        else:
            summary = prepare(args.output, args.inputs)
            print(
                json.dumps({k: v for k, v in summary.items() if k != "cells"}, indent=2)
            )
    except ValidationError as exc:
        # Do not print private record contents, aliases or unexpected input values.
        parser.error(f"Invalid {exc.title}. Check required fields against schemas.json")
    except (KeyError, TypeError, OSError, UnicodeError):
        parser.error("Check private record fields, directory paths, ledger and pins")
    except ValueError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
