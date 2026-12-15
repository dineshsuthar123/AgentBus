"""Serial, fail-closed maintainer campaign over existing acceptance commands."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path

from agentbus.security.redaction import redact_diagnostic_text, safe_child_environment

from .evidence import require, selected_cases, validate
from .inventory import ROOT, inventory

MANIFEST = Path(__file__).with_name("campaign.json")
CAMPAIGN = json.loads(MANIFEST.read_bytes())
GATES = CAMPAIGN["gates"]
PAID = {"azure", "azure-padding"}
LAB = {
    "identity",
    "mediation",
    "patroni",
    "kubernetes",
    "cells",
    "enterprise-preflight",
    "enterprise-short",
    "enterprise-sustained",
}


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def encoded(data):
    return (json.dumps(data, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{uuid.uuid4().hex}.tmp")
    raw = encoded(data)
    with tmp.open("xb") as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    tmp.replace(path)
    return sha256(raw)


def git(*args):
    return subprocess.check_output(
        ("git", *args), cwd=ROOT, timeout=60, stderr=subprocess.PIPE
    )


def source():
    revision = git("rev-parse", "HEAD").decode("ascii").strip()
    changes = git("diff", "--no-ext-diff", "--binary", "HEAD")
    extra = git("ls-files", "--others", "--exclude-standard", "-z")
    digest = hashlib.sha256(changes)
    for name in extra.split(b"\0"):
        if name:
            file = ROOT / name.decode("utf-8")
            require(
                file.is_file() and not file.is_symlink(), "Untracked non-file input"
            )
            digest.update(name + b"\0" + hashlib.sha256(file.read_bytes()).digest())
    return {
        "sha": revision,
        "tree": git("rev-parse", "HEAD^{tree}").decode("ascii").strip(),
        "clean": not (changes or extra),
        "changes_sha256": digest.hexdigest(),
    }


def snapshot(args):
    deps = sorted([d.name, d.version] for d in metadata.distributions())
    try:
        origin = metadata.distribution("syndra").read_text("direct_url.json")
    except metadata.PackageNotFoundError:
        origin = None
    info = json.loads(origin) if origin else {}
    node = shutil.which("node")
    artifacts = {}
    if args.dist:
        require(args.dist.is_dir(), "Distribution directory missing")
        artifacts = {
            p.name: sha256(p.read_bytes())
            for p in args.dist.iterdir()
            if p.name.endswith((".whl", ".tar.gz", ".vsix"))
        }
    public_config = {
        k: os.environ.get(k)
        for k in (
            "LANG",
            "LC_ALL",
            "PYTHONUTF8",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
            "TERM",
            "TERM_PROGRAM",
            "TERM_PROGRAM_VERSION",
            "SYNDRA_ENTERPRISE_LOAD_PROJECT",
            "SYNDRA_ENTERPRISE_LOAD_SLOW_STREAM",
            "AZURE_OPENAI_DEFAULT_DEPLOYMENT",
            "AZURE_OPENAI_ENDPOINT",
            "SYNDRA_AZURE_REVIEWED_SHA256",
            "AZURE_OPENAI_API_MODE",
            "AZURE_OPENAI_CODER_DEPLOYMENT",
            "AZURE_OPENAI_PLANNER_DEPLOYMENT",
            "AZURE_OPENAI_REVIEWER_DEPLOYMENT",
            "AZURE_OPENAI_SUMMARIZER_DEPLOYMENT",
        )
    }
    config = {
        "manifest": sha256(MANIFEST.read_bytes()),
        "env": public_config,
        "service": args.service,
        "studio": args.studio,
        "topology": args.topology,
        "dist": str(args.dist),
    }
    return {
        "source": source(),
        "config_sha256": sha256(encoded(config)),
        "topology": args.topology,
        "artifacts": artifacts,
        "os": platform.platform(),
        "machine": platform.machine(),
        "cpu_count": os.cpu_count(),
        "python": sys.version,
        "python_origin": redact_diagnostic_text(sys.executable),
        "python_sha256": sha256(Path(sys.executable).read_bytes()),
        "utf8_mode": sys.flags.utf8_mode,
        "node": subprocess.check_output([node, "--version"], timeout=10)
        .decode()
        .strip()
        if node
        else None,
        "terminal": [
            public_config[key] or "unknown"
            for key in ("TERM", "TERM_PROGRAM", "TERM_PROGRAM_VERSION")
        ],
        "dependencies": deps,
        "execution": "source checkout",
        "installed_syndra": {
            "direct_url_sha256": sha256(origin.encode()) if origin else None,
            "commit": info.get("vcs_info", {}).get("commit_id"),
            "editable": info.get("dir_info", {}).get("editable"),
            "archive": info.get("archive_info", {}).get("hashes", {}),
        },
    }


def evidence_files(target):
    paths = sorted(
        p
        for p in target.rglob("*")
        if p.is_file() and p not in (target / "result.json", target / "started.json")
    )
    return {p.relative_to(target).as_posix(): sha256(p.read_bytes()) for p in paths}


def reusable(folder, record, identity, gate):
    if record.get("state") != "PASS" or gate in LAB | PAID | {"provenance"}:
        return False
    try:
        path = folder / gate / str(uuid.UUID(record["attempt"])) / "result.json"
        raw = path.read_bytes()
        data = json.loads(raw)
        return (
            record["sha256"] == sha256(raw)
            and data["identity"] == identity
            and data["gate"] == gate
            and data["attempt"] == record["attempt"]
            and data["state"] == "PASS"
            and data["returncode"] == 0
            and bool(data["facts"])
            and data["evidence"] == evidence_files(path.parent)
        )
    except (KeyError, TypeError, OSError, ValueError):
        return False


def unavailable(name, args, inputs):
    gate = GATES[name]
    if not gate["command"] or (name in LAB and not args.lab):
        return gate["requires"]
    if name in PAID and (not inputs["source"]["clean"] or not inputs["artifacts"]):
        return gate["requires"]
    if name in PAID:
        from .live import missing

        if not args.authorize_azure or missing():
            return gate["requires"] + ". Missing " + ", ".join(missing())
        from .azure_budget import Ledger, reviewed
        from .live import check_fit, configuration

        try:
            budget = reviewed(
                "padding" if name == "azure-padding" else "release-azure-calculator"
            )
            try:
                check_fit(budget)
            except ValueError as exc:
                return str(exc)
            config = configuration(budget)
            Ledger(args.output, config.azure_openai_endpoint, budget)
            require(
                budget.source_sha == inputs["source"]["sha"]
                and budget.wheel_sha256 in inputs["artifacts"].values(),
                "Different candidate",
            )
        except (ValueError, OSError, KeyError):
            return "Missing or mismatched reviewed budget, source, deployment, host or pricing evidence"
    if name in {"distribution", "wheel"} and not inputs["artifacts"]:
        return gate["requires"]
    if name in {"cells", "mediation"} and not all(
        re.fullmatch(r"(?:[a-zA-Z0-9._:/-]+@)?sha256:[0-9a-f]{64}", image or "")
        for image in (args.service, args.studio)
    ):
        return gate["requires"]
    if name == "kubernetes" and not (shutil.which("helm") and os.getenv("KUBECONFIG")):
        return gate["requires"]
    if name == "provenance" and (
        not inputs["source"]["clean"] or not shutil.which("gh")
    ):
        return gate["requires"]
    if name in LAB and not shutil.which("docker"):
        return gate["requires"]
    return None


def reserve_azure(folder, identity):
    # An interrupted reservation stays consumed, including if a previous process
    # stopped immediately before or after sending the request.
    with (folder / "azure-reservation.json").open("xb") as handle:
        handle.write(
            encoded({"identity": identity, "at": datetime.now(UTC).isoformat()})
        )
        handle.flush()
        os.fsync(handle.fileno())


def execute(name, folder, args, inputs, identity):
    spec = GATES[name]
    attempt = str(uuid.uuid4())
    target = folder / name / attempt
    target.mkdir(parents=True)
    fields = {
        "out": str(target),
        "utf8": str(sys.flags.utf8_mode),
        "sha": inputs["source"]["sha"],
        "dist": str(args.dist),
        "service": args.service,
        "studio": args.studio,
        "helm": shutil.which("helm"),
    }
    cmd = [sys.executable, *(token.format(**fields) for token in spec["command"])]
    facts = {
        "gate": name,
        "identity": identity,
        "attempt": attempt,
        "state": "FAIL",
        "started": datetime.now(UTC).isoformat(),
        "command": ["python", *spec["command"]],
        "reason": "Interrupted before validation",
        "returncode": None,
        "warnings": [],
    }
    save(target / "started.json", facts)
    start = time.monotonic()
    env = (
        dict(os.environ)
        if name in PAID | {"identity", "provenance"}
        else safe_child_environment()
    )
    if name == "kubernetes":
        env["KUBECONFIG"] = os.environ["KUBECONFIG"]
    for key in (
        "PYTHONPATH",
        "PYTHONOPTIMIZE",
        "PYTEST_ADDOPTS",
        "PYTEST_PLUGINS",
        "PYTHONHOME",
    ):
        env.pop(key, None)
    env["PYTHONIOENCODING"] = "utf-8"
    if name in {"restore", "regressions"}:
        env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    try:
        expected_cases = None
        if name in PAID:
            reserve_azure(folder, identity)
        if name in {"regressions", "restore", "patroni"}:
            paths = [
                arg for arg in cmd if arg.startswith("tests/") and arg.endswith(".py")
            ]
            if name == "patroni":
                paths = [
                    "tests/enterprise/test_patroni_dispatch.py",
                    "tests/enterprise/test_patroni_recovery_binding.py",
                ]
            collection = subprocess.check_output(
                [sys.executable, "-m", "pytest", "--collect-only", "-q", *paths],
                cwd=ROOT,
                env=env,
                timeout=90,
                stderr=subprocess.PIPE,
            )
            expected_cases = selected_cases(collection.decode("utf-8"), paths)
        result = subprocess.run(
            cmd,
            shell=False,
            cwd=ROOT,
            env=env,
            check=False,
            capture_output=True,
            timeout=spec["timeout_seconds"],
            stdin=subprocess.DEVNULL,
        )
        facts["returncode"] = result.returncode
        stdout = result.stdout.decode("utf-8")
        warnings = [
            line[:300]
            for line in result.stderr.decode("utf-8", "replace").splitlines()
            if "warning" in line.lower()
        ]
        facts["warnings"] = [
            {
                "warning": redact_diagnostic_text(w),
                "effect": "Requires review before promotion",
            }
            for w in warnings
            if name not in PAID | {"identity"}
        ]
        if result.returncode:
            facts["reason"] = f"Process exit {result.returncode}"
            if name.startswith("enterprise-") and result.returncode == 2:
                report = json.loads((target / "enterprise/report.json").read_bytes())
                if (
                    report.get("status") == "BLOCKED"
                    and report.get("candidate") == fields["sha"]
                    and report.get("stage") == name.removeprefix("enterprise-")
                ):
                    facts.update(
                        state="BLOCKED",
                        reason="Local Enterprise preflight failed. Inspect report.json.",
                    )
            if name not in LAB | PAID | {"provenance"}:
                facts["excerpt"] = redact_diagnostic_text(
                    (stdout + result.stderr.decode("utf-8", "replace"))[-1800:]
                )
        else:
            facts["facts"] = validate(
                name, stdout, target, fields["sha"], expected_cases=expected_cases
            )
            if name in PAID:
                require(
                    facts["facts"]["wheel_sha256"] in inputs["artifacts"].values(),
                    "Wrong installed wheel",
                )
            require(snapshot(args) == inputs, "Inputs changed while executing")
            facts["evidence"] = evidence_files(target)
            facts.update(state="PASS", reason=None)
    except subprocess.TimeoutExpired:
        facts["reason"] = "Timeout, inspect owned fixtures for cleanup before retry"
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        SyntaxError,
        subprocess.SubprocessError,
    ) as exc:
        facts["reason"] = type(exc).__name__ + " while checking " + name
        if (
            type(exc) is ValueError
            and len(exc.args) == 1
            and name not in PAID | {"identity"}
        ):
            facts["reason"] += " " + str(
                redact_diagnostic_text(str(exc), max_chars=300)
            )
    facts["seconds"] = round(time.monotonic() - start, 3)
    return {
        "attempt": attempt,
        "state": facts["state"],
        "reason": facts["reason"],
        "sha256": save(target / "result.json", facts),
    }


def run(args, inputs):
    folder = args.output
    index = folder / "campaign.json"
    identity = sha256(encoded(inputs))
    if args.resume:
        state = json.loads(index.read_bytes())
        require(
            state["identity"] == identity and state["inputs"] == inputs,
            "Inputs changed, start a new campaign",
        )
    else:
        require(
            not folder.exists() or not any(folder.iterdir()),
            "Use a fresh output directory or --resume",
        )
        state = {"identity": identity, "inputs": inputs, "history": {}, "gates": {}}
    records = state["gates"]
    selected = set(args.gate)
    require(len(selected & PAID) <= 1, "One paid case per authorized campaign")
    for name in GATES:
        previous = records.get(name, {})
        if previous.get("state") == "FAIL" and name not in selected:
            continue
        if reusable(folder, previous, identity, name):
            continue
        reason = unavailable(name, args, inputs)
        records[name] = {"state": "BLOCKED" if reason else "NOT_RUN", "reason": reason}
        if name in PAID and (
            state["history"].get(name) or (folder / "azure-reservation.json").exists()
        ):
            records[name] = {
                "state": "BLOCKED",
                "reason": "Review prior billable attempt, no automated retries",
            }
    save(index, state)
    for name in GATES:
        if name in selected and records[name]["state"] == "NOT_RUN":
            require(
                snapshot(args) == inputs, "Source or environment changed before gate"
            )
            history = state["history"].setdefault(name, [])
            history.append(
                {"state": "FAIL", "reason": "Interrupted, inspect started.json"}
            )
            records[name] = history[-1]
            save(index, state)
            history[-1] = records[name] = execute(name, folder, args, inputs, identity)
            save(index, state)
        if name in selected:
            print(
                name,
                records[name]["state"],
                records[name].get("reason") or "",
                flush=True,
            )
    results = {k: v["state"] for k, v in records.items()}
    save(folder / "capabilities.json", inventory(inputs["source"], results, GATES))
    return int(any(results[name] != "PASS" for name in selected))


def main():
    if sys.argv[1:2] == ["evidence"]:
        from .assessment import cli

        return cli(sys.argv[2:])
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="For external review and readiness run python -m scripts.qualification evidence --help",
    )
    parser.add_argument("operation", choices=["inventory", "run"])
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--gate", action="append", choices=GATES)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument(
        "--lab",
        action="store_true",
        help="Use only pre-provisioned disposable local fixtures",
    )
    parser.add_argument("--authorize-azure", action="store_true")
    parser.add_argument("--topology", default="local single host")
    parser.add_argument("--dist", type=Path)
    parser.add_argument("--service", help="Pinned lab service image")
    parser.add_argument("--studio", help="Pinned lab Studio image")
    args = parser.parse_args()
    if Path.cwd().resolve() != ROOT or not __debug__:
        parser.error("Run at repository root with assertions enabled")
    args.output = args.output.resolve()
    if args.dist:
        args.dist = args.dist.resolve()
    if args.operation == "inventory":
        states = {k: "NOT_RUN" if g["command"] else "BLOCKED" for k, g in GATES.items()}
        save(args.output, inventory(source(), states, GATES))
        return 0
    if not args.gate:
        parser.error("Select at least one gate explicitly")
    try:
        return run(args, snapshot(args))
    except (ValueError, KeyError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
