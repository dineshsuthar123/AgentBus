"""Verify a pinned enterprise GitHub Actions build and run the installed-wheel check."""
from __future__ import annotations

import argparse
import hashlib
from itertools import product
import json
import os
import re
import subprocess
import sys
import time
from tempfile import TemporaryDirectory
import venv
from pathlib import Path

from .enterprise_invoice_artifact import download_and_verify_invoice

REPOSITORY = "dineshsuthar123/AgentBus"
ENTERPRISE_BRANCH = "feature/syndra-enterprise-20261120"
ALLOWED_BRANCHES = ("main", ENTERPRISE_BRANCH)
WORKFLOW = ".github/workflows/ci.yml"
ENTERPRISE_WORKFLOW = ".github/workflows/enterprise-preview.yml"
REPOSITORY_ID = 1295666253
PROVENANCE_JOB = "enterprise-artifact-provenance"
ENTERPRISE_PUSH_GUARD = (
    "github.event_name == 'push' && "
    "github.repository_id == '1295666253' && "
    f"(github.ref == 'refs/heads/main' || github.ref == 'refs/heads/{ENTERPRISE_BRANCH}')"
)
MATRIX_FIELD = re.compile(r"\$\{\{\s*matrix\.([A-Za-z0-9_-]+)\s*\}\}")
ROOT = Path(__file__).resolve().parents[1]


def github(*arguments: str) -> str:
    for attempt in range(3):
        result = subprocess.run(
            ("gh", *arguments), capture_output=True, text=True, encoding="utf-8", timeout=180,
        )
        if result.returncode == 0:
            return result.stdout
        transient = re.search(r"HTTP 50[234]|connection reset|handshake timeout", result.stderr, re.IGNORECASE)
        if not transient or attempt == 2:
            raise RuntimeError(f"GitHub {arguments[0]} failed: {result.stderr.strip()[-500:]}")
        time.sleep(2 * (attempt + 1))
    raise AssertionError("Unreachable GitHub retry state")


def branch_ref(branch: str) -> str:
    if branch not in ALLOWED_BRANCHES:
        raise ValueError(f"Unsupported delivery branch: {branch!r}")
    return f"refs/heads/{branch}"


def expected_jobs(workflow: dict, *, event: str = "push") -> set[str]:
    if event not in ("push", "pull_request"):
        raise ValueError(f"Unsupported workflow event: {event!r}")
    names: set[str] = set()
    for job_id, job in workflow["jobs"].items():
        if "if" in job:
            condition = job["if"]
            if (job_id != PROVENANCE_JOB or not isinstance(condition, str)
                    or " ".join(condition.split()) != ENTERPRISE_PUSH_GUARD):
                raise ValueError(f"Unsupported job condition in the required inventory: {job_id}")
            if event == "pull_request":
                continue
        name = job.get("name", job_id)
        matrix = job.get("strategy", {}).get("matrix")
        rows = [{}]
        if matrix:
            axes = {key: values for key, values in matrix.items() if key != "include"}
            if not all(isinstance(values, list) and values for values in axes.values()):
                raise ValueError(f"Unsupported matrix axes in {job_id}")
            if axes and "include" in matrix:
                raise ValueError(f"Mixed matrix axes and includes require a reviewed expansion in {job_id}")
            rows = matrix["include"] if "include" in matrix else [
                dict(zip(axes, values, strict=True)) for values in product(*axes.values())
            ]
            if not isinstance(rows, list) or not rows:
                raise ValueError(f"Empty matrix in {job_id}")
        for row in rows:
            try:
                expanded = MATRIX_FIELD.sub(lambda match: str(row[match[1]]), name)
            except (KeyError, TypeError) as error:
                raise ValueError(f"Unresolved matrix job name in {job_id}") from error
            if "${{" in expanded or expanded in names:
                raise ValueError(f"Unsupported or duplicate required job name: {expanded}")
            names.add(expanded)
    if not names:
        raise ValueError("Required workflow has no jobs")
    return names


def git(*arguments: str) -> str:
    return subprocess.run(
        ("git", *arguments), cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=True, timeout=30,
    ).stdout.strip()


def require_exact_checkout(revision: str) -> None:
    if git("rev-parse", "HEAD") != revision:
        raise ValueError("Check out the exact candidate commit before running installed acceptance")
    if re.search(r"^[a-zS] ", git("ls-files", "-v"), re.MULTILINE) or git(
        "-c", "core.fsmonitor=false", "status", "--porcelain=v1", "--untracked-files=no", "--ignore-submodules=none",
    ):
        raise ValueError("Exact-source verification requires a clean index and tracked worktree")


def workflow_inventory(revision: str, path: str, *, event: str = "push") -> set[str]:
    import yaml

    return expected_jobs(yaml.safe_load(git("show", f"{revision}:{path}")), event=event)


def run_metadata(run_id: str) -> dict:
    return json.loads(github("api", f"repos/{REPOSITORY}/actions/runs/{run_id}"))


def require_run_origin(run_id: str, metadata: dict, revision: str, path: str, branch: str) -> None:
    if (
        str(metadata["id"]), metadata["path"], metadata["head_sha"], metadata["head_branch"], metadata["event"],
        metadata["repository"]["id"], metadata["head_repository"]["id"],
    ) != (run_id, path, revision, branch, "push", REPOSITORY_ID, REPOSITORY_ID):
        raise ValueError(f"Run {run_id} lacks the expected repository, workflow or exact source binding")


def validate_job_inventory(jobs: list[dict], expected: set[str], *, skipped: frozenset[str] = frozenset()) -> None:
    declared = expected | skipped
    observed = {job["name"] for job in jobs}
    duplicates = len(observed) != len(jobs)
    unsuccessful = sorted(
        job["name"] for job in jobs if (job["status"], job["conclusion"]) != (
            "completed", "skipped" if job["name"] in skipped else "success",
        )
    )
    if duplicates or observed != declared or unsuccessful:
        raise ValueError(
            f"Run differs from required jobs. Missing: {sorted(declared - observed)}. "
            f"Unexpected: {sorted(observed - declared)}. Unsuccessful: {unsuccessful}. Duplicate names: {duplicates}."
        )


def validate_run(run_id: str, revision: str, path: str, expected: set[str], *, branch: str) -> dict:
    metadata = run_metadata(run_id)
    require_run_origin(run_id, metadata, revision, path, branch)
    run = json.loads(github("run", "view", run_id, "--repo", REPOSITORY, "--json",
                           "databaseId,headSha,headBranch,event,status,conclusion,jobs,url"))
    if (str(run["databaseId"]), run["headSha"], run["headBranch"], run["event"], run["status"], run["conclusion"]) != (
        run_id, revision, branch, "push", "completed", "success"
    ):
        raise ValueError(f"Run {run_id} did not complete successfully for the exact source")
    jobs = run["jobs"]
    validate_job_inventory(jobs, expected)
    return {"id": run_id, "workflow": path, "url": run["url"], "conclusion": run["conclusion"],
            "attempt": metadata["run_attempt"],
            "jobs": {job["name"]: {"id": job["databaseId"], "url": job["url"], "conclusion": job["conclusion"]}
                     for job in jobs}}


def resolve_runs(revision: str, ids: dict[str, str], wait_seconds: int, *, branch: str) -> dict[str, str]:
    deadline = time.monotonic() + wait_seconds
    since_report = 0.0
    while True:
        if len(ids) < 2:
            discovered = json.loads(github(
                "run", "list", "--repo", REPOSITORY, "--branch", branch, "--event", "push",
                "--commit", revision, "--limit", "30", "--json", "databaseId",
            ))
            for candidate in discovered:
                run_id = str(candidate["databaseId"])
                metadata = run_metadata(run_id)
                path = metadata["path"]
                if path in (WORKFLOW, ENTERPRISE_WORKFLOW):
                    require_run_origin(run_id, metadata, revision, path, branch)
                    ids.setdefault(path, run_id)
        states = {path: run_metadata(run_id) for path, run_id in ids.items()}
        for path, run in states.items():
            require_run_origin(ids[path], run, revision, path, branch)
            if run["status"] == "completed" and run["conclusion"] != "success":
                raise ValueError(f"Exact-head {path} failed: {run['html_url']}")
        now = time.monotonic()
        if len(states) == 2 and all(run["status"] == "completed" for run in states.values()):
            return ids
        if now >= deadline:
            raise ValueError("Both exact-head workflows must finish before delivery succeeds")
        if now >= since_report:
            print({path: run["status"] for path, run in states.items()}, flush=True)
            since_report = now + 300
        time.sleep(min(30, deadline - now))


def artifact_inventory(run_id: str, revision: str, known: set[str], *, branch: str) -> dict[str, dict]:
    data = json.loads(github("api", f"repos/{REPOSITORY}/actions/runs/{run_id}/artifacts?per_page=100"))
    inventory = {}
    for artifact in data["artifacts"]:
        name = artifact["name"]
        if name not in known:
            continue
        workflow_run = artifact["workflow_run"]
        if (name in inventory or artifact["expired"] or workflow_run["head_sha"] != revision
                or str(workflow_run["id"]) != run_id
                or workflow_run["head_branch"] != branch
                or workflow_run["repository_id"] != REPOSITORY_ID or workflow_run["head_repository_id"] != REPOSITORY_ID
                or type(artifact["size_in_bytes"]) is not int or artifact["size_in_bytes"] < 1
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", artifact.get("digest", ""))):
            raise ValueError(f"Unexpected artifact source or digest for {name}")
        inventory[name] = {key: artifact[key] for key in ("id", "digest", "size_in_bytes", "archive_download_url")}
    if inventory.keys() != known:
        raise ValueError("The exact CI run lacks a required immutable artifact")
    return inventory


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


def verify_distribution(run_id: str, revision: str, root: Path, *, branch: str) -> tuple[Path, dict[str, str]]:
    ref = branch_ref(branch)
    wheel = exactly_one(root / "python", "syndra-*.whl")
    sdist = exactly_one(root / "python", "syndra-*.tar.gz")
    subjects = {wheel.relative_to(root).as_posix(), sdist.relative_to(root).as_posix(),
                "editor/syndra-vscode.vsix", "python/python-build-inputs.txt", "editor/vsix-build-inputs.txt", "SOURCE"}
    for name in sorted(subjects | {"SHA256SUMS"}):
        github("attestation", "verify", str(root / name), "--repo", REPOSITORY,
               "--signer-workflow", REPOSITORY + "/" + WORKFLOW, "--source-digest", revision,
               "--source-ref", ref, "--deny-self-hosted-runners", "--format", "json")
    digests = check_manifest(root, subjects)
    lines = (root / "SOURCE").read_text(encoding="utf-8").splitlines()
    if len(lines) != 5 or dict(line.split("=", 1) for line in lines) != {
        "repository": REPOSITORY, "ref": ref, "commit": revision,
        "workflow": REPOSITORY + "/" + WORKFLOW + "@" + ref, "run": run_id,
    }:
        raise ValueError("The attested source manifest does not match the requested workflow identity")
    return wheel, digests


def verify(run_id: str, revision: str, root: Path, *, branch: str, enterprise_run: str | None = None,
           wait_seconds: int = 0) -> None:
    ref = branch_ref(branch)
    require_exact_checkout(revision)
    supplied = {path: value for path, value in (
        (WORKFLOW, run_id), (ENTERPRISE_WORKFLOW, enterprise_run),
    ) if value}
    ids = resolve_runs(revision, supplied, wait_seconds, branch=branch)
    runs = {path: validate_run(ids[path], revision, path, workflow_inventory(revision, path), branch=branch)
            for path in (WORKFLOW, ENTERPRISE_WORKFLOW)}
    run_id = ids[WORKFLOW]
    run = runs[WORKFLOW]
    downloads = (
        ("syndra-python-release-candidate", root / "python"),
        ("syndra-vsix-release-candidate", root / "editor"),
        ("syndra-enterprise-verification-" + revision, root),
    )
    artifacts = artifact_inventory(run_id, revision, {name for name, _ in downloads}, branch=branch)
    invoice_artifact = f"enterprise-signed-invoice-{revision}"
    enterprise_artifacts = artifact_inventory(ids[ENTERPRISE_WORKFLOW], revision, {
        f"enterprise-preview-{revision}", f"enterprise-patroni-dispatch-{revision}",
        f"enterprise-supply-chain-{revision}", invoice_artifact,
    }, branch=branch)
    root.mkdir(parents=True, exist_ok=False)
    for name, destination in downloads:
        github("run", "download", run_id, "--repo", REPOSITORY, "--name", name, "--dir", str(destination))
    wheel, digests = verify_distribution(run_id, revision, root, branch=branch)
    require_exact_checkout(revision)
    signed_invoice = download_and_verify_invoice(REPOSITORY, enterprise_artifacts[invoice_artifact], revision,
                                                 root / "signed-invoice")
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
    require_exact_checkout(revision)
    report = {"repository": REPOSITORY, "commit": revision, "run_id": run_id, "workflow": WORKFLOW,
              "run_url": run["url"], "workflow_conclusion": run["conclusion"], "source_ref": ref,
              "tracked_checkout_checked": True,
              "verified_sha256": digests, "fresh_installed_wheel": installed, "enterprise_installed": enterprise,
              "required_workflows": runs, "workflow_artifacts": artifacts, "enterprise_artifacts": enterprise_artifacts,
              "downloaded_signed_invoice": signed_invoice,
              "evidence_note": "This verification was recorded after both required workflows finished on this commit."}
    (root / "verified-delivery.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2, sort_keys=True))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", default="", help="Database ID of the exact CI push run (auto-discovered when omitted)")
    parser.add_argument("--enterprise-run", help="Database ID of the exact Enterprise push run")
    parser.add_argument("--wait-seconds", type=int, default=0, help="Bounded wait for both exact-head workflows")
    parser.add_argument("--branch", required=True, choices=ALLOWED_BRANCHES, help="Branch that produced the push evidence")
    parser.add_argument("--commit", required=True, help="Full pushed commit SHA")
    parser.add_argument("--output", type=Path, required=True, help="New directory for artifacts and verified results")
    args = parser.parse_args()
    if (not 0 <= args.wait_seconds <= 5_400 or not re.fullmatch(r"[0-9a-f]{40}", args.commit)
            or any(value and not re.fullmatch(r"[1-9][0-9]*", value)
                   for value in (args.run, args.enterprise_run))):
        parser.error("Provide a full lowercase commit SHA, valid optional run IDs and a bounded wait.")
    verify(args.run, args.commit, args.output.resolve(), branch=args.branch, enterprise_run=args.enterprise_run,
           wait_seconds=args.wait_seconds)


if __name__ == "__main__":
    main()
