"""Exercise supported process footers with disposable, locally authored projects."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from agentbus.tools.verification import classify_execution, summarize_execution


def write(root: Path, name: str, body: str) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


def project(root: Path, runner: str, case: str) -> list[str]:
    states = {
        "zero": [],
        "skip": ["skip"],
        "fail": ["fail"],
        "mixed": ["pass", "skip"],
    }[case]
    if runner == "node":
        for i, state in enumerate(states):
            write(
                root,
                f"test-{i}.mjs",
                "import test from 'node:test';\n"
                + ("test.skip" if state == "skip" else "test")
                + "('fixture',()=>{"
                + ("throw Error('intentional')" if state == "fail" else "")
                + "});\n",
            )
        return ["node", "--test", "--test-reporter=tap"]
    members = ["part" + str(i) for i in range(max(1, len(states)))]
    if runner == "cargo":
        write(
            root,
            "Cargo.toml",
            f'[workspace]\nresolver="2"\nmembers={json.dumps(members)}\n',
        )
        for i, name in enumerate(members):
            write(
                root,
                f"{name}/Cargo.toml",
                f'[package]\nname="{name}"\nversion="0.0.1"\nedition="2021"\n',
            )
            body = ""
            if states:
                body = (
                    "#[test]\n"
                    + ("#[ignore]\n" if states[i] == "skip" else "")
                    + "fn fixture(){"
                    + ('panic!("intentional")' if states[i] == "fail" else "")
                    + "}"
                )
            write(root, f"{name}/src/lib.rs", body)
        return ["cargo", "test", "--workspace", "--offline"]
    pom = "<project><modelVersion>4.0.0</modelVersion><groupId>fixture</groupId><version>1</version>"
    write(
        root,
        "pom.xml",
        pom
        + "<artifactId>fixture</artifactId><packaging>pom</packaging><modules>"
        + "".join(f"<module>{m}</module>" for m in members)
        + "</modules></project>",
    )
    for i, name in enumerate(members):
        write(
            root,
            f"{name}/pom.xml",
            pom
            + f"<artifactId>{name}</artifactId>"
            + "<properties><maven.compiler.release>11</maven.compiler.release></properties>"
            "<dependencies><dependency><groupId>junit</groupId><artifactId>junit</artifactId><version>4.13.2</version><scope>test</scope></dependency></dependencies>"
            "<build><plugins><plugin><artifactId>maven-compiler-plugin</artifactId><version>3.14.1</version></plugin>"
            "<plugin><artifactId>maven-surefire-plugin</artifactId><version>3.5.4</version></plugin></plugins></build></project>",
        )
        if states:
            write(
                root,
                f"{name}/src/test/java/FixtureTest.java",
                "public class FixtureTest { @org.junit.Test "
                + ("@org.junit.Ignore " if states[i] == "skip" else "")
                + "public void check(){"
                + ("org.junit.Assert.fail();" if states[i] == "fail" else "")
                + "} }",
            )
    return ["mvn", "-B", "-ntp", "test"]


def measure(runner: str, case: str) -> dict:
    with tempfile.TemporaryDirectory() as directory:
        command = project(Path(directory), runner, case)
        program = shutil.which(command[0])
        if not program:
            raise RuntimeError(f"missing {runner}")
        process = subprocess.run(
            [program, *command[1:]],
            cwd=directory,
            capture_output=True,
            timeout=120,
            stdin=subprocess.DEVNULL,
            check=False,
            env={**os.environ, "NO_COLOR": "1", "CARGO_TERM_COLOR": "never"},
        )
    stdout, stderr = [
        s.decode("utf-8", "replace") for s in (process.stdout, process.stderr)
    ]
    fmt, counts = summarize_execution(stdout, stderr)
    status = (
        "failed" if process.returncode else classify_execution(command, fmt, counts)
    )
    expected = {
        "mixed": "passed",
        "zero": "unavailable",
        "skip": "skipped",
        "fail": "failed",
    }[case]
    valid = status == expected and summarize_execution(
        stdout, stderr, truncated=True
    ) == (None, {})
    if case == "mixed":
        valid = valid and counts.get("passed") == counts.get("skipped") == 1
    if case == "fail":
        valid = (
            valid
            and bool(process.returncode)
            and (
                {
                    "node": "intentional",
                    "mvn": "FixtureTest.check",
                    "cargo": "intentional",
                }[runner]
                in stdout + stderr
            )
        )
    return {
        "runner": runner,
        "case": case,
        "command": command,
        "exit": process.returncode,
        "observed": status,
        "expected": expected,
        "counts": counts,
        "stdout_sha256": hashlib.sha256(process.stdout).hexdigest(),
        "stderr_sha256": hashlib.sha256(process.stderr).hexdigest(),
        "verified": valid,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    results = []
    with args.output.open("x", encoding="utf8") as out:
        for runner in ("node", "cargo", "mvn"):
            for case in ("zero", "skip", "fail", "mixed"):
                row = measure(runner, case)
                results.append(row)
                print(
                    runner,
                    case,
                    row["exit"],
                    row["observed"],
                    row["counts"],
                    row["verified"],
                    flush=True,
                )
                out.seek(0)
                json.dump(results, out, indent=2)
                out.truncate()
                out.flush()
    return int(not all(r["verified"] for r in results))


if __name__ == "__main__":
    raise SystemExit(main())
