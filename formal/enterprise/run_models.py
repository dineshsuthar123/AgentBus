"""Run the pinned TLC against the enterprise design models and negative controls."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
RELEASE = "v1.7.4"
JAR_SHA256 = "936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88"
MODELS = {
    "Authority": {
        "cached-allow": "OnlyFreshAuthority",
        "offline-allow": "OnlyFreshAuthority",
        "ignore-lockdown-epoch": "OnlyFreshAuthority",
    },
    "ApprovalPermit": {
        "weaken-binding": "ExactBinding",
        "reuse": "SingleUse",
        "stale-reviews": "RequiredReviews",
        "ignore-expiry": "OnlyLivePermit",
    },
    "BudgetReservation": {
        "split-check": "HardCeilings",
        "refund-unknown": "UncertaintyKeepsHold",
    },
    "WorkerLease": {
        "ignore-fence": "OnlyCurrentLeaseWrites",
        "ignore-expiry": "OnlyCurrentLeaseWrites",
    },
    "ExternalEffect": {
        "replay": "NoRedispatch",
        "empty-is-negative": "NegativeHasEvidence",
    },
    "RestoreOwnership": {
        "dual-owner": "OnlyCurrentOwnerCanGrant",
        "ignore-acknowledgment": "KnownCommitBeforeSend",
        "stale-target": "RecipientRejectsOldGeneration",
        "ignore-review": "RestoreDoesNotReviveRights",
    },
    "AuditCheckpoint": {
        "out-of-transaction": "MandatoryAuditComplete",
        "ignore-entries": "CheckpointComplete",
        "ignore-tenant": "CheckpointComplete",
        "accept-rollback": "CheckpointExtendsPredecessor",
        "ignore-hold": "LegalHoldBlocksPrune",
    },
}
COUNTS = re.compile(
    r"^([\d,]+) states generated, ([\d,]+) distinct states found, "
    r"([\d,]+) states left on queue\.$",
    re.MULTILINE,
)
COUNTEREXAMPLE = re.compile(
    r"^State 1: .*?(?=^[\d,]+ states generated,|^Progress\(|^The depth|\Z)",
    re.MULTILINE | re.DOTALL,
)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def run_case(
    jar: Path, name: str, fault: str, source: bytes, config: bytes, expected: str | None,
) -> tuple[str, dict[str, object]]:
    with TemporaryDirectory(prefix="syndra-tlc-") as workspace:
        work = Path(workspace)
        (work / f"{name}.tla").write_bytes(source)
        (work / f"{name}.cfg").write_bytes(config)
        completed = subprocess.run(
            [
                "java", "-XX:+UseParallelGC", "-Xmx768m",
                "-Duser.language=en", "-Duser.country=US", "-Dfile.encoding=UTF-8",
                "-jar", str(jar), "-workers", "1", "-fp", "0", name,
            ],
            cwd=work,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )
    output = completed.stdout + completed.stderr
    version = re.search(r"^TLC2 Version .+$", output, re.MULTILINE)
    counters = COUNTS.findall(output)
    violations = re.findall(r"^Error: Invariant (\w+) is violated\.$", output, re.MULTILINE)
    traces = COUNTEREXAMPLE.findall(output)
    if expected is None:
        passed = (
            completed.returncode == 0
            and "Model checking completed. No error has been found." in output
            and not violations
            and counters
            and int(counters[-1][2].replace(",", "")) == 0
        )
    else:
        passed = completed.returncode == 12 and violations == [expected] and bool(traces)
    if not passed or version is None or not counters:
        raise RuntimeError(
            f"{name} with {fault} failed qualification (exit {completed.returncode}).\n{output}"
        )
    generated, distinct, queued = (int(value.replace(",", "")) for value in counters[-1])
    case = {
        "model": name,
        "fault": fault,
        "source_sha256": digest(source),
        "configuration_sha256": digest(config),
        "exit_code": completed.returncode,
        "states_generated": generated,
        "distinct_states": distinct,
        "states_left_on_queue": queued,
        "invariant_violated": expected,
        "counterexample": traces[0].rstrip().splitlines() if expected else [],
    }
    return version[0], case


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jar", required=True, type=Path, help="TLA+ release v1.7.4 tla2tools.jar")
    parser.add_argument("--output", required=True, type=Path, help="Write the JSON qualification report here")
    parser.add_argument("--model", action="append", choices=tuple(MODELS), help="Run only the selected model(s)")
    args = parser.parse_args()
    jar = args.jar.resolve(strict=True)
    if digest(jar.read_bytes()) != JAR_SHA256:
        parser.error(f"The TLC artifact does not match the pinned {RELEASE} SHA-256.")
    engine_versions = set()
    results = []
    selected = tuple(dict.fromkeys(args.model or MODELS))
    for name in selected:
        faults = MODELS[name]
        source = (HERE / f"{name}.tla").read_bytes().replace(b"\r\n", b"\n")
        base_config = (HERE / f"{name}.cfg").read_bytes().replace(b"\r\n", b"\n")
        if base_config.count(b'Fault = "none"') != 1:
            raise ValueError(f"{name}.cfg requires one base Fault assignment")
        for fault, expected in {"none": None, **faults}.items():
            config = base_config.replace(b'Fault = "none"', f'Fault = "{fault}"'.encode("ascii"))
            engine, result = run_case(jar, name, fault, source, config, expected)
            engine_versions.add(engine)
            results.append(result)
            print(f"{name} [{fault}] {result['distinct_states']} distinct states", flush=True)
    if len(engine_versions) != 1:
        raise RuntimeError("The model checks used different TLC builds")
    report = {
        "schema_version": 1,
        "release": RELEASE,
        "jar_sha256": JAR_SHA256,
        "engine": next(iter(engine_versions)),
        "checked_models": len(selected),
        "negative_controls": sum(len(MODELS[name]) for name in selected),
        "canonical_line_endings": "LF",
        "cases": results,
    }
    args.output.write_text(json.dumps(report, sort_keys=True, indent=2) + "\n", encoding="utf-8", newline="")


if __name__ == "__main__":
    main()
