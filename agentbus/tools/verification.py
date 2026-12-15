"""Bounded native test summaries, shared by fresh and replayed verification."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

SummaryFormat = Literal["pytest", "unittest", "surefire", "node", "cargo"]


# Accept only a complete pytest terminal summary. Never retain a line of
# subprocess text or interpret diagnostic text as an authorization to pass.
_PYTEST_COUNT = re.compile(
    r"([0-9]{1,8}) (passed|failed|skipped|xfailed|xpassed|errors?|warnings?|deselected)"
)


def _pytest_counts(stdout: str) -> dict[str, int]:
    last = stdout.rstrip().rsplit("\n", 1)[-1].strip("= ")
    if len(last) > 512:
        return {}
    counts, _, duration = last.partition(" in ")
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?s(?: \([0-9:]+\))?", duration):
        return {}
    parsed = {}
    for item in counts.split(", "):
        match = _PYTEST_COUNT.fullmatch(item)
        if not match or match[2] in parsed:
            return {}
        parsed[match[2]] = int(match[1])
    return parsed


def _unittest_counts(stderr: str) -> dict[str, int]:
    # unittest.TextTestRunner writes its summary to stderr.
    lines = stderr.rstrip().splitlines()[-3:]
    if len(lines) != 3 or lines[1]:
        return {}
    total = re.fullmatch(r"Ran ([0-9]{1,8}) tests? in [0-9]+(?:\.[0-9]+)?s", lines[0])
    result = re.fullmatch(r"OK(?: \((.{1,120})\))?", lines[2])
    if not total or not result:
        return {}
    counts = {}
    if result[1]:
        for item in result[1].split(", "):
            match = re.fullmatch(r"(skipped|expected failures)=([0-9]{1,8})", item)
            if not match:
                return {}
            key = "skipped" if match[1] == "skipped" else "xfailed"
            if key in counts:
                return {}
            counts[key] = int(match[2])
    passed = int(total[1]) - sum(counts.values())
    return {"passed": passed, **counts} if passed >= 0 else {}


def _node_counts(lines: list[str]) -> dict[str, int]:
    # Node test runner emits a TAP or spec footer, depending on terminal mode.
    counts = {}
    for line in lines[-10:]:
        match = re.fullmatch(r"(?:#|\u2139) (tests|pass|fail|cancelled|skipped|todo) ([0-9]{1,8})", line)
        if match:
            if match[1] in counts:
                return {}
            counts[match[1]] = int(match[2])
    if len(counts) != 6 or counts["tests"] * 2 != sum(counts.values()):
        return {}
    return {"passed": counts["pass"], "failed": counts["fail"] + counts["cancelled"],
            "skipped": counts["skipped"] + counts["todo"]}


def summarize_execution(
    stdout: str, stderr: str, *, truncated: bool = False,
) -> tuple[SummaryFormat | None, dict[str, int]]:
    if truncated:
        return None, {}
    if counts := _pytest_counts(stdout):
        return "pytest", counts
    if counts := _unittest_counts(stderr):
        return "unittest", counts
    lines = stdout.rstrip().splitlines()
    if counts := _node_counts(lines):
        return "node", counts
    # Maven prints per-class totals before the final aggregate. Never count
    # BUILD SUCCESS alone as proof that Surefire actually ran tests.
    # Each module contributes one aggregate. Per-class lines include a
    # duration/class suffix. A later skipped module cannot erase an earlier
    # pass and a later pass cannot erase an earlier failure.
    modules = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0}
    found_module = False
    for line in lines:
        row = re.fullmatch(
            r"(?:\[(?:INFO|WARNING|ERROR)\] )?Tests run: ([0-9]{1,8}), Failures: ([0-9]{1,8}), "
            r"Errors: ([0-9]{1,8}), Skipped: ([0-9]{1,8})", line.strip(),
        )
        if row:
            total, failures, errors, skipped = map(int, row.groups())
            passed = total - failures - errors - skipped
            if passed < 0:
                return None, {}
            found_module = True
            for field, value in zip(modules, (passed, failures, errors, skipped)):
                modules[field] += value
                if modules[field] > 99_999_999:
                    return None, {}
    if found_module:
        return "surefire", modules
    totals = {"passed": 0, "failed": 0, "skipped": 0}
    seen = False
    for line in lines:
        if not line.startswith("test result:"):
            continue
        row = re.fullmatch(
            r"test result: ok\. ([0-9]{1,8}) passed; ([0-9]{1,8}) failed; "
            r"([0-9]{1,8}) ignored; [0-9]+ measured; [0-9]+ filtered out; finished in [0-9.]+s",
            line,
        )
        if not row:
            return None, {}
        seen = True
        for key, value in zip(totals, row.groups()):
            totals[key] += int(value)
            if totals[key] > 99_999_999:
                return None, {}
    return ("cargo", totals) if seen else (None, {})


def classify_execution(
    command: list[str], summary_format: SummaryFormat | None, counts: dict[str, int],
) -> str:
    """Require positive test evidence in the command's own output format."""
    executable = Path(command[0]).stem.lower()
    args = command[1:]
    if executable in {"python", "python3"}:
        if args[:1] == ["-B"]:
            args = args[1:]
        if args[:1] != ["-m"] or len(args) < 2 or args[1] not in {"pytest", "unittest"}:
            return "unavailable"
        executable, args = args[1], args[2:]
    expected = {"pytest": "pytest", "unittest": "unittest", "npm": "node", "node": "node",
                "mvn": "surefire", "cargo": "cargo"}.get(executable)
    if not expected or summary_format != expected or not counts:
        return "unavailable"
    if executable in {"mvn", "npm", "cargo"} and "test" not in args:
        return "unavailable"
    if executable == "node" and "--test" not in args:
        return "unavailable"
    if any(arg.startswith(("-DskipTests", "-Dmaven.test.skip")) for arg in args):
        return "unavailable"
    if {"--collect-only", "--collectonly", "--co", "--list", "--no-run", "--dry-run"} & set(args):
        return "unavailable"
    if any(counts.get(name) for name in ("failed", "error", "errors")):
        return "failed"
    if counts.get("passed", 0) > 0:
        return "passed"
    if counts.get("skipped") or counts.get("xfailed"):
        return "skipped"
    return "unavailable"
