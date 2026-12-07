"""Verify a pinned enterprise GitHub Actions build and run the installed-wheel check."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import venv
from pathlib import Path

REPOSITORY = "dineshsuthar123/AgentBus"
BRANCH = "feature/syndra-enterprise-20261120"
REF = "refs/heads/" + BRANCH
WORKFLOW = ".github/workflows/ci.yml"
ROOT = Path(__file__).resolve().parents[1]


def github(*arguments: str) -> str:
    return subprocess.run(
        ("gh", *arguments), capture_output=True, text=True, encoding="utf-8", check=True, timeout=180,
    ).stdout


def exactly_one(directory: Path, pattern: str) -> Path:
    matches = tuple(directory.glob(pattern))
    if len(matches) != 1 or not matches[0].is_file():
        raise ValueError(f"Expected one {pattern} in the verified artifact inventory")
    return matches[0]


def check_manifest(root: Path, expected: set[str]) -> dict[str, str]:
    sums: dict[str, str] = {}
    for line in (root / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        digest, separator, name = line.partition("  ")
        if not separator or not re.fullmatch(r"[0-9a-f]{64}", digest) or name not in expected or name in sums:
            raise ValueError("Unexpected path, duplicate entry or malformed checksum in the artifact inventory")
        if (root / name).is_symlink() or hashlib.sha256((root / name).read_bytes()).hexdigest() != digest:
            raise ValueError(f"Downloaded artifact does not match its inventory entry: {name}")
        sums[name] = digest
    if sums.keys() != expected:
        raise ValueError("The artifact inventory does not contain all expected subjects")
    return sums


def verify(run_id: str, revision: str, root: Path) -> None:
    raw = github("run", "view", run_id, "--repo", REPOSITORY, "--json",
                 "databaseId,workflowName,headSha,headBranch,event,status,conclusion,jobs,url")
    run = json.loads(raw)
    if (str(run["databaseId"]), run["headSha"], run["headBranch"], run["event"], run["workflowName"], run["status"]) != (
        run_id, revision, BRANCH, "push", "CI", "completed"
    ):
        raise ValueError("The selected run does not match the completed exact-commit CI workflow")
    if run["conclusion"] != "success":
        raise ValueError("The exact CI push run did not pass")
    if not any(job["name"] == "Enterprise Artifact Provenance" and job["conclusion"] == "success" for job in run["jobs"]):
        raise ValueError("The exact run did not complete artifact provenance")
    root.mkdir(parents=True, exist_ok=False)
    for name, destination in (
        ("syndra-python-release-candidate", root / "python"),
        ("syndra-vsix-release-candidate", root / "editor"),
        ("syndra-enterprise-verification-" + revision, root),
    ):
        github("run", "download", run_id, "--repo", REPOSITORY, "--name", name, "--dir", str(destination))
    wheel = exactly_one(root / "python", "syndra-*.whl")
    sdist = exactly_one(root / "python", "syndra-*.tar.gz")
    subjects = {wheel.relative_to(root).as_posix(), sdist.relative_to(root).as_posix(),
                "editor/syndra-vscode.vsix", "python/python-build-inputs.txt", "editor/vsix-build-inputs.txt", "SOURCE"}
    for name in sorted(subjects | {"SHA256SUMS"}):
        github("attestation", "verify", str(root / name), "--repo", REPOSITORY,
               "--signer-workflow", REPOSITORY + "/" + WORKFLOW, "--source-digest", revision,
               "--source-ref", REF, "--deny-self-hosted-runners", "--format", "json")
    digests = check_manifest(root, subjects)
    source = dict(line.split("=", 1) for line in (root / "SOURCE").read_text(encoding="utf-8").splitlines())
    if source != {"repository": REPOSITORY, "ref": REF, "commit": revision,
                  "workflow": REPOSITORY + "/" + WORKFLOW + "@" + REF, "run": run_id}:
        raise ValueError("The attested source manifest does not match the requested workflow identity")
    environment = {name: value for name, value in os.environ.items() if not name.startswith(
        ("SYNDRA_", "AGENTBUS_", "OPENAI_", "AZURE_", "ANTHROPIC_", "GITHUB_", "GH_", "PIP_")
    )}
    environment["PIP_CONFIG_FILE"] = os.devnull
    smoke = root / "installed-wheel.json"
    subprocess.run((sys.executable, str(ROOT / "scripts/install_smoke.py"), str(wheel), "--output", str(smoke)),
                   cwd=ROOT, env=environment, stdout=subprocess.DEVNULL, check=True, timeout=360)
    installed = json.loads(smoke.read_text(encoding="utf-8"))
    if installed["status"] != "PASS":
        raise ValueError("The fresh wheel acceptance did not pass")
    with TemporaryDirectory(prefix="syndra-enterprise-installed-") as work:
        directory = Path(work)
        virtualenv = directory / "venv"
        venv.EnvBuilder(with_pip=True).create(virtualenv)
        runtime = virtualenv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        subprocess.run((str(runtime), "-I", "-m", "pip", "install", "--quiet", f"{wheel}[enterprise]"),
                       cwd=directory, env=environment, check=True, timeout=240)
        acceptance = subprocess.run(
            (str(runtime), "-I", str(ROOT / "scripts/enterprise_installed_smoke.py")),
            cwd=directory, env=environment, capture_output=True, text=True, check=True, timeout=180,
        )
        enterprise = json.loads(acceptance.stdout)
        if enterprise["status"] != "PASS":
            raise ValueError("The fresh enterprise deployment did not pass")
    report = {"repository": REPOSITORY, "commit": revision, "run_id": run_id, "workflow": WORKFLOW,
              "run_url": run["url"], "workflow_conclusion": run["conclusion"], "source_ref": REF,
              "verified_sha256": digests, "fresh_installed_wheel": installed, "enterprise_installed": enterprise}
    (root / "verified-delivery.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2, sort_keys=True))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", required=True, help="Database ID of the exact CI push run")
    parser.add_argument("--commit", required=True, help="Full pushed commit SHA")
    parser.add_argument("--output", type=Path, required=True, help="New directory for artifacts and verified results")
    args = parser.parse_args()
    if not re.fullmatch(r"[1-9][0-9]*", args.run) or not re.fullmatch(r"[0-9a-f]{40}", args.commit):
        parser.error("Provide an Actions run ID and a full lowercase commit SHA.")
    verify(args.run, args.commit, args.output.resolve())


if __name__ == "__main__":
    main()
