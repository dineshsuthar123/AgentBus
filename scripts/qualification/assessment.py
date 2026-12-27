"""Append-only external gate intake and independent profile assessment."""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import TypeAdapter, ValidationError

from .evidence import require
from .external import (
    CASES,
    Digest,
    Evidence,
    Policy,
    Review,
    Wire,
    append,
    canonical,
    contract,
    decode,
    digest,
    identity,
    instant,
    read,
    receive,
    regular,
    safe_label,
    signed_bytes,
    validate_packet,
)
from .inventory import NATIVE, ROOT, SERVER, decision, inventory


def verify(signed: Wire, signer_id: str, role: str, scope: str, policy: Policy):
    safe_label(signer_id)
    signer = policy.signers.get(signer_id)
    if signer is None or signer.role != role or scope not in signer.scopes:
        raise ValueError("Untrusted identity or scope")
    key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(signer.ed25519))
    try:
        key.verify(
            bytes.fromhex(signed.model_dump()["signature"]), signed_bytes(signed)
        )
    except InvalidSignature:
        raise ValueError("Invalid signature") from None


def load_receipt(store: Path, sha: str, expected: dict, *, historic: bool):
    TypeAdapter(Digest).validate_python(sha)
    path = store / "receipts" / (sha + ".json")
    regular(path.parent, directory=True)
    content = decode(read(path, 2_000_000))
    evidence = Evidence.model_validate(content["evidence"])
    require(identity(evidence) == sha, "Evidence digest mismatch")
    if historic and expected["gate"] == "assurance":
        # Earlier reviews of the same campaign remain readable after a rerun.
        expected = {
            **expected,
            "automated_sha256": evidence.contract["automated_sha256"],
        }
    cells = validate_packet(evidence, content["attachments"], expected)
    return evidence, cells


def current(evidence, cells, scope, policy, now):
    return (
        not policy.signers[evidence.producer].revoked
        and now - timedelta(days=policy.max_age_days) <= instant(evidence.started)
        and {cell: obs.configuration_sha256 for cell, obs in cells.items()}
        == policy.configurations.get(scope)
        and evidence.ci == policy.ci.get(scope)
    )


def ledger(
    store: Path,
    expected: dict,
    policy: Policy,
    now: datetime,
    *,
    stage: str | Review | None = None,
) -> dict[str, Any]:
    """Recheck every signature and transition before a read or exclusive append."""
    scope = expected["profile"] + "/" + expected["gate"]
    require(policy.campaign_sha256 == expected["campaign_sha256"], "Wrong campaign")
    keys = {s.ed25519 for s in policy.signers.values()}
    require(len(keys) == len(policy.signers), "One key cannot identify two principals")
    folder = store / scope
    if folder.exists():
        regular(folder.parent, directory=True)
        regular(folder, directory=True)
    entries = sorted(folder.iterdir()) if folder.exists() else []
    previous = None
    receipt = None
    evidence = None
    cells: dict = {}
    review: Review | None = None
    last_review = None
    last_decision_time = None
    history = []
    for index in range(len(entries) + int(stage is not None)):
        path = folder / f"{index + 1:08}.json"
        adding = index == len(entries)
        if adding:
            event: dict[str, Any] = {"previous": previous}
            if isinstance(stage, Review):
                event["review"] = stage.model_dump()
            else:
                event["verify"] = stage
        else:
            require(entries[index] == path, "Missing or unexpected ledger entry")
            event = decode(read(path))
        require(event["previous"] == previous, "Broken history chain")
        if set(event) == {"verify", "previous"}:
            successor, observations = load_receipt(
                store, event["verify"], expected, historic=not adding
            )
            verify(successor, successor.producer, "producer", scope, policy)
            require(
                successor.supersedes == receipt
                and instant(successor.finished) <= now
                and (
                    not evidence
                    or instant(successor.finished) >= instant(evidence.finished)
                ),
                "Stale predecessor or invalid observation times",
            )
            if adding:
                require(
                    current(successor, observations, scope, policy, now),
                    "Revoked producer, stale, wrong configuration or CI identity",
                )
            receipt, evidence, cells = event["verify"], successor, observations
            review = None
            history.append(
                {
                    "evidence_sha256": receipt,
                    "producer": evidence.producer,
                    "observed": observed(cells),
                    "decisions": [],
                }
            )
        else:
            if set(event) != {"review", "previous"} or not evidence:
                raise ValueError("Decision without verified evidence")
            item = Review.model_validate(event["review"])
            require(item.reviewer != evidence.producer, "Self-approval is forbidden")
            verify(item, item.reviewer, "reviewer", scope, policy)
            decided, expires = instant(item.decided), instant(item.expires)
            require(
                item.evidence_sha256 == receipt
                and item.scope == scope
                and item.supersedes == last_review
                and instant(evidence.finished) <= decided <= now
                and decided < expires
                and (not last_decision_time or decided >= last_decision_time),
                "Wrong evidence, review scope, predecessor or dates",
            )
            if item.decision == "REVOKE":
                require(review and review.decision != "REVOKE", "No active decision")
            if item.decision == "ACCEPT":
                require(
                    observed(cells) == "PASS" and not review,
                    "No acceptance of failed, rejected or revoked evidence",
                )
            if adding:
                require(
                    not policy.signers[item.reviewer].revoked
                    and expires > now
                    and expires - decided <= timedelta(days=policy.max_age_days),
                    "Expired, overlong or revoked reviewer decision",
                )
                if item.decision == "ACCEPT":
                    require(
                        evidence.contract == expected
                        and current(evidence, cells, scope, policy, now),
                        "Stale evidence requires a new observation",
                    )
            review, last_review = item, identity(item)
            last_decision_time = decided
            history[-1]["decisions"].append(
                {
                    "sha256": last_review,
                    "decision": item.decision,
                    "reviewer": item.reviewer,
                }
            )
        if adding:
            append(path, canonical(event))
        previous = digest(canonical(event))
    state = "BLOCKED"
    reason = "Missing evidence"
    if evidence:
        reason = "Missing independent review"
        if observed(cells) == "FAIL" or (review and review.decision == "REJECT"):
            state, reason = "FAIL", "Failed observation or rejection"
        elif review:
            if review.decision == "REVOKE" or policy.signers[review.reviewer].revoked:
                reason = "Revoked decision or reviewer"
            elif not current(evidence, cells, scope, policy, now) or (
                now >= instant(review.expires) or evidence.contract != expected
            ):
                reason = "Stale or untrusted evidence"
            elif policy.heads.get(scope) != previous:
                reason = "Awaiting matching independent history checkpoint"
            elif review.decision == "ACCEPT":
                state, reason = "PASS", ""
    return {
        "state": state,
        "reason": reason,
        "head": previous,
        "history": history,
        "evidence_sha256": receipt,
        "last_review": last_review,
        "observations": {cell: obs.model_dump() for cell, obs in cells.items()},
    }


def observed(cells):
    return decision(
        outcome.status for cell in cells.values() for outcome in cell.outcomes.values()
    )


def automated(folder, state, name, spec, evidence_files):
    """Only the campaign runner can supply executable results."""
    if name in state.get("executions", {}):
        folder = folder / "executions" / name
        state = state["executions"][name]
    row = state["gates"].get(name, {})
    status = row.get("state")
    if status in ("FAIL", "NOT_RUN", "BLOCKED"):
        return {"state": status}
    history = state["history"].get(name)
    if status == "PASS" and history and history[-1] == row:
        path = folder / name / str(UUID(row["attempt"]))
        regular(path, directory=True)
        regular(path / "result.json")
        data = (path / "result.json").read_bytes()
        record = json.loads(data)
        started = json.loads(read(path / "started.json"))
        if (
            digest(data) == row["sha256"]
            and all(
                started[k] == record[k]
                for k in ("attempt", "identity", "gate", "command", "started")
            )
            and record["identity"] == state["identity"]
            and record["attempt"] == row["attempt"]
            and record["gate"] == name
            and record["command"] == ["python", *spec["command"]]
            and record["state"] == "PASS"
            and record["returncode"] == 0
            and record["facts"]
            and record["evidence"] == evidence_files(path)
        ):
            return {"state": "PASS", "sha256": row["sha256"]}
    return {"state": "BLOCKED", "reason": "Missing executable result"}


def assess(folder, state, policy, now, gates, catalog, evidence_files):
    """Recompute each profile independently. Never update campaign.json."""
    reports = {}
    for profile in (*NATIVE, *SERVER):
        results = {}
        for name, spec in gates.items():
            applicable = profile in spec["profiles"]
            if not applicable:
                results[name] = {
                    "applicable": False,
                    "state": "NOT_RUN",
                    "reason": f"campaign.json limits {name} to {', '.join(spec['profiles'])}",
                }
                continue
            try:
                if spec["command"]:
                    result = automated(folder, state, name, spec, evidence_files)
                else:
                    expected = contract(profile, name, state, catalog["capabilities"])
                    result = ledger(folder / "external", expected, policy, now)
            except (
                KeyError,
                TypeError,
                AttributeError,
                OSError,
                ValueError,
                IndexError,
                RecursionError,
            ) as exc:
                result = {
                    "state": "BLOCKED",
                    "reason": f"Invalid gate history ({type(exc).__name__})",
                }
            results[name] = {"applicable": True, **result}
        reports[profile] = {
            "state": decision(r["state"] for r in results.values() if r["applicable"]),
            "gates": results,
        }
    for row in catalog["capabilities"]:
        for profile in row["profiles"]:
            assurance = reports[profile]["gates"]["assurance"]
            outcomes = (
                assurance.get("observations", {})
                .get("independent-assessment", {})
                .get("outcomes", {})
            )
            executed = {
                case: outcomes[case]
                for case in row["requirements"]
                if case in outcomes and outcomes[case]["executions"]
            }
            accepted = decision(
                [
                    # A different operation's failure blocks approval. Only
                    # this operation's observed assertion can mark it failed.
                    "PASS" if assurance["state"] == "PASS" else "BLOCKED",
                    *(
                        executed.get(case, {}).get("status", "NOT_RUN")
                        for case in row["requirements"]
                    ),
                ]
            )
            row["acceptance"][profile] = {
                "state": accepted,
                "executed_cases": executed,
                "evidence_sha256": assurance.get("evidence_sha256"),
            }
            row["result"][profile] = reports[profile]["state"]
            row["missing"][profile] = [
                g
                for g, r in reports[profile]["gates"].items()
                if r["applicable"] and r["state"] != "PASS"
            ]
    return {
        "version": "syndra-assessment-v1",
        "at": now.isoformat(),
        "campaign_sha256": state["identity"],
        "policy_sha256": identity(policy),
        "profiles": reports,
        "assertions": catalog["assertions"],
        "capabilities": catalog["capabilities"],
    }


def candidate(folder, dist, runner):
    """Recompute candidate and artifact identity from trusted local inputs."""
    state = json.loads((folder / "campaign.json").read_bytes())
    inputs = state["inputs"]
    source = runner.source()
    require(
        state["identity"] == digest(runner.encoded(inputs))
        and source["clean"]
        and inputs["source"] == source
        and inputs["artifacts"]
        and any(p.endswith(".whl") for p in inputs["artifacts"]),
        "Requires clean exact campaign revision and wheel",
    )
    actual = {}
    for file in dist.iterdir():
        if file.name.endswith((".whl", ".tar.gz", ".vsix")):
            regular(file)
            actual[file.name] = digest(file.read_bytes())
    require(actual == inputs["artifacts"], "Changed distribution artifacts")
    # Paid cases have independent reservations. Lab and delivery gates cannot
    # be reused by run --resume. Keep those campaigns as distinct executions
    # under fixed names and bind all of their inputs and histories to assurance.
    executions = folder / "executions"
    require("executions" not in state, "Unexpected embedded campaigns")
    if executions.exists():
        regular(executions, directory=True)
        state["executions"] = {}
        for extra in executions.iterdir():
            regular(extra, directory=True)
            name = extra.name
            require(
                name in runner.GATES and runner.GATES[name]["command"],
                "Unexpected execution directory",
            )
            path = extra / "campaign.json"
            regular(path)
            other = json.loads(path.read_bytes())
            require(
                other["identity"] == digest(runner.encoded(other["inputs"]))
                and other["inputs"]["source"] == source
                and other["inputs"]["artifacts"] == actual
                and set(other["history"]) <= {name}
                and not state["history"].get(name),
                "Duplicate or mismatched execution",
            )
            state["executions"][name] = other
    return state


def assessment_exit(report, profile=None):
    """Select only the exit condition. The recorded assessment always covers all profiles."""
    results = report["profiles"]
    if profile is not None:
        return int(results[profile]["state"] != "PASS")
    return int(not results or any(r["state"] != "PASS" for r in results.values()))


def cli(argv):
    from . import __main__ as runner

    parser = argparse.ArgumentParser(
        prog="python -m scripts.qualification evidence", description=__doc__
    )
    commands = parser.add_subparsers(dest="op", required=True)
    commands.add_parser("schema")
    for command in ("contract", "receive", "verify", "review", "assess"):
        sub = commands.add_parser(command)
        sub.add_argument(
            "--output", type=Path, required=True, help="Existing campaign folder"
        )
        sub.add_argument("--dist", type=Path, required=True)
        if command == "assess":
            sub.add_argument("--profile", choices=(*NATIVE, *SERVER))
        else:
            sub.add_argument("--profile", choices=(*NATIVE, *SERVER), required=True)
            sub.add_argument("--gate", choices=CASES, required=True)
        if command in {"verify", "review", "assess"}:
            sub.add_argument("--policy", type=Path, required=True)
        if command == "receive":
            sub.add_argument("--packet", type=Path, required=True)
        if command == "verify":
            sub.add_argument("--receipt", required=True)
        if command == "review":
            sub.add_argument("--decision", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.op == "schema":
        from .external import Observation

        for model in (Evidence, Observation, Review, Policy):
            print(canonical(model.model_json_schema()).decode())
        return 0
    if Path.cwd().resolve() != ROOT or not __debug__:
        parser.error("Run at repository root with assertions enabled")
    now = datetime.now(UTC)
    try:
        folder = args.output.resolve(strict=True)
        store = folder / "external"
        if store.exists():
            regular(store, directory=True)
        state = candidate(folder, args.dist, runner)
        catalog = (
            inventory(state["inputs"]["source"], {}, runner.GATES)
            if args.op == "assess" or args.gate == "assurance"
            else {"capabilities": []}
        )
        if args.op != "assess":
            spec = runner.GATES[args.gate]
            require(
                args.profile in spec["profiles"] and not spec["command"],
                "Unsupported external scope",
            )
            expected = contract(args.profile, args.gate, state, catalog["capabilities"])
            if args.op == "contract":
                print(canonical(expected).decode())
                return 0
            if args.op == "receive":
                packet = args.packet.resolve(strict=True)
                require(
                    not store.is_relative_to(packet)
                    and not packet.is_relative_to(folder),
                    "Use a separate incoming directory",
                )
                print(receive(args.packet, store, expected))
                return 0
        policy_path = args.policy.resolve(strict=True)
        require(
            not policy_path.is_relative_to(folder)
            and not policy_path.is_relative_to(ROOT)
            and not policy_path.is_relative_to(args.dist.resolve())
            and (
                args.op != "review"
                or policy_path.parent != args.decision.resolve().parent
            ),
            "Trust must be configured separately",
        )
        policy = Policy.model_validate(decode(read(args.policy)))
        require(policy.campaign_sha256 == state["identity"], "Wrong campaign trust")
        if args.op == "assess":
            report = assess(
                folder, state, policy, now, runner.GATES, catalog, runner.evidence_files
            )
            output = canonical(report)
            target = folder / "assessments" / (digest(output) + ".json")
            append(target, output)
            print(target.relative_to(folder))
            for name, profile in report["profiles"].items():
                print(name, profile["state"])
            return assessment_exit(report, args.profile)
        stage = (
            args.receipt
            if args.op == "verify"
            else Review.model_validate(decode(read(args.decision)))
        )
        result = ledger(store, expected, policy, now, stage=stage)
        print(
            canonical({k: v for k, v in result.items() if k != "observations"}).decode()
        )
        return 0
    except (
        ValidationError,
        KeyError,
        TypeError,
        AttributeError,
        OSError,
        IndexError,
        RecursionError,
    ) as exc:
        parser.error(f"Evidence rejected ({type(exc).__name__})")
    except ValueError as exc:
        parser.error(str(exc) if type(exc) is ValueError else "Invalid data")
    return 2
