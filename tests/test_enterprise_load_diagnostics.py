from __future__ import annotations

import json
from copy import deepcopy

import pytest

from scripts.enterprise_ha_load import summarise_timings
from scripts.enterprise_load_diagnostics import (
    category,
    checkpoint_starts,
    reconcile_offers,
)


def test_counts_and_durations_in_distinct_units():
    item = {
        "lane": "execution", "id": "0" * 32, "status": 429, "admission_ms": 3.1,
        "occupancy_on_admission": {"execution": 6}, "phases": {},
    }
    result = summarise_timings("", "syndra-load " + json.dumps(item), {})
    assert result["schema_version"] == 2
    duration, occupancy = result["segments"]
    assert duration["percentiles_ms"]["p99"] == 3 and "percentiles_count" not in duration
    assert occupancy["percentiles_count"]["p99"] == 6 and "percentiles_ms" not in occupancy
    assert occupancy["outcome"] == "refused"


def test_checkpoint_receipts_strictly_inside_measurement_only():
    log = "\n".join([
        f"pg1 | 1970-01-01T00:00:0{i}.000000000Z LOG: checkpoint starting: time" for i in range(5)
    ] + ["1970-01-01T00:00:02Z checkpoint starting: immediate"])
    result = checkpoint_starts(log, {"start_epoch_s": 1, "end_epoch_s": 4})
    assert result["inside"] == 2
    assert [r["at_s"] for r in result["starts"]] == [-1, 0, 1, 2, 3]


def test_per_offer_exclusive_accounting_detects_missing_duplicate_and_changed_records():
    values = [
        ("ok", 4630, False), ("ok", 4631, False), ("tenant_admission", 9, False),
        ("client_schedule_late", 0, False), ("http_503", 40, False), ("journey_timeout", 25000, True),
    ]
    totals = [category(*item, 4630) for item in values]
    assert totals == [
        "timely_correct", "late_correct", "explicit_refusal", "driver_miss", "other_failure", "unresolved_effect",
    ]
    segments = [{
        "tenant": "a", "operation": "counter_approve_and_verify",
        "accounting": {"offered": 6, **dict.fromkeys(totals, 1)},
        "outcomes": {"ok": 2, **dict.fromkeys([value[0] for value in values[2:]], 1)},
    }]
    offers = [[index * 500_000, "a", "counter_approve_and_verify", *item, 0] for index, item in enumerate(values)]
    seconds = reconcile_offers(offers[::-1], segments, 4630, 3, 2)
    assert seconds[0] == {"second": 0, "timely_correct": 1, "late_correct": 1}
    changed = deepcopy(offers)
    changed[0][4] += 1
    for bad in (changed, offers[1:], offers[1:] + [offers[-1]]):
        with pytest.raises(ValueError):
            reconcile_offers(bad, segments, 4630, 3, 2)
