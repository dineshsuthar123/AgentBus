from __future__ import annotations

from copy import deepcopy

from scripts.qualification_enterprise import evaluate, plan


def test_profile_uses_frozen_rates_and_deadlines():
    assert [trial["name"] for trial in plan("short")["trials"]] == [
        "healthy-fixed",
        "slow-stream-fixed",
        "closed-fixed",
    ]
    (sustained,) = plan("sustained")["trials"]
    assert (sustained["seconds"], sustained["interrupt_at"], sustained["delay_ms"]) == (
        600,
        60,
        300,
    )
    assert plan("short")["engineering_objectives"] == {
        "healthy_timely_fraction": 0.99,
        "closed_successful_rate": 37.3,
        "closed_success_p99_ms": 4630,
        "journey_deadline_ms": 4630,
    }


def test_inconclusive_or_missing_control_never_passes(tmp_path):
    raw = tmp_path / "fixture.json"
    raw.write_bytes(b"{}")
    controls = ["revoke", "revoke_preissued", "cancel", "lockdown"]
    row = {
        "accounting": {
            "unresolved_effect": 0,
            "driver_miss": 0,
            "other_failure": 0,
            "timely_correct": 875,
        },
        "resources": {"final_ready_jobs": 0},
        "success_latency": {"samples": 875},
        "segments": [{"tenant": "fixture"}],
        "sampling_errors": [],
        "engineering_objective": {"met": True},
        "control_observations": {
            key: {
                "authorization": {"state": "denied"},
                "effect": {"state": "no_dispatch_or_effect"},
            }
            for key in controls
        },
        "control_timings": {
            key: {"observed_committed_audit_event": {"sequence": 1}} for key in controls
        },
        "journey_accounting": {},
        "successful_journeys_per_second": 25,
        "timely_fraction": 1,
        "timely_correct_per_planned_second": 25,
        "refusal_latency": {},
        "network_events": [],
    }
    trial = plan("short")["trials"][0]
    assert evaluate(row, trial, raw)["status"] == "PASS"
    for key in controls:
        changed = deepcopy(row)
        changed["control_observations"][key]["authorization"]["state"] = (
            "inconclusive_capacity"
        )
        assert evaluate(changed, trial, raw)["status"] == "FAIL"
        del changed["control_observations"][key]
        assert evaluate(changed, trial, raw)["status"] == "FAIL"
    for key in ("unresolved_effect", "driver_miss", "other_failure"):
        changed = deepcopy(row)
        changed["accounting"][key] = 1
        assert evaluate(changed, trial, raw)["status"] == "FAIL"
