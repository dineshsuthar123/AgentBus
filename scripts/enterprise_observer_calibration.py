"""Separate non-qualifying cost comparison for the synchronous load driver and worker observers."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from scripts.enterprise_ha_load_summary import summarise
from scripts.qualification_enterprise import build, cmd, isolated, plan, preflight


def protocol():
    settings = plan("short")
    healthy = settings["trials"][0]
    if healthy["name"] != "healthy-fixed":
        raise ValueError("Unexpected healthy calibration profile")
    return {
        **settings,
        "experiment": "observer-calibration-v1",
        "trials": [
            {**healthy, "name": f"observer-{index}", "observer": enabled}
            for index, enabled in enumerate((False, True, True, False), 1)
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=False)
    inputs = preflight(args.candidate)
    tags = build(args.candidate, out, inputs)
    (out / "inputs.json").write_text(json.dumps(inputs, indent=2), encoding="utf-8")
    plan_path = out / "plan.json"
    settings = protocol()
    plan_path.write_text(json.dumps(settings, indent=2), encoding="utf-8")
    destination = out / "synchronous"
    with isolated() as env:
        cmd(
            sys.executable, "-m", "scripts.enterprise_ha_load", "--plan", str(plan_path),
            "--application", args.candidate, "--service-image", tags["service"], "--peer-image", tags["service"],
            "--studio-image", tags["studio"], "--output", str(destination), env=env, timeout=1200,
        )
    summary = summarise(destination)
    if (not summary["complete"] or summary["plan"] != settings or cmd("docker", "ps", "-q")
            or cmd("git", "rev-parse", "HEAD") != args.candidate or cmd("git", "status", "--porcelain")):
        raise ValueError("Calibration incomplete or candidate changed")
    rows = []
    for item in summary["trials"]:
        trial = item["trial"]
        raw = json.loads((destination / (trial["name"] + ".json")).read_bytes())
        diagnostics = raw["diagnostics"]
        if (raw["service_commit"] != args.candidate or raw["service_image"] != inputs["service"]["id"]
                or bool(raw["timing"]["claims"]) != trial["observer"]
                or bool(diagnostics["database_wait_samples"]) != trial["observer"]
                or diagnostics["enabled"] != trial["observer"] or item["sampling_errors"]
                or [row["fixture"] for row in diagnostics["renewal_calibration"]]
                != ["bootstrap", "api", "api", "bootstrap"]):
            raise ValueError("Unexpected calibration evidence")
        rows.append({
            "name": trial["name"], "observer": trial["observer"], "renewals": diagnostics["renewal_calibration"],
            "accounting": item["accounting"], "success": item["success_latency"], "refusal": item["refusal_latency"],
            "drain_seconds": item["measurement"]["drain_seconds"], "delay_ms": item["schedule_delay_percentiles_ms"],
            "report_sha256": item["status"]["report_sha256"],
        })
    result = {
        "scope": "Diagnostic comparison only. The API and ingress observers remain active throughout.",
        "candidate": args.candidate, "trials": rows,
    }
    (out / "comparison.json").write_text(json.dumps(result, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
