import pytest

from scripts.qualification.assessment import assessment_exit
from scripts.terminal_traffic import verdicts


def test_traffic_is_strict_at_deadline():
    report = {
        "count": 1,
        "consumer": [(1, 0, 0.3)],
        "ordered": True,
        "acknowledged_during_stall": True,
        "status": "cancelled",
        "changes_truncated": False,
        "pages": [(0.3, 0.2, 1, False, "running")],
        "retained": 1,
        "memory_growth": 5,
        "refresh_ms": [100],
    }
    observed = verdicts(report)
    assert {k for k, v in observed.items() if not v} == {
        "whole_page_under_200ms",
        "refresh_p95_under_100ms",
    }
    assert report["slow_pages"] == [{"index": 0, "elapsed_ms": 200}]


def test_selected_native_does_not_change_other_decisions():
    result = {
        "profiles": {
            "native": {"state": "PASS"},
            "saas": {"state": "BLOCKED"},
            "self-hosted": {"state": "FAIL"},
        }
    }
    assert assessment_exit(result) == 1
    assert assessment_exit(result, "native") == 0
    assert assessment_exit(result, "saas") == 1
    assert assessment_exit(result, "self-hosted") == 1
    with pytest.raises(KeyError):
        assessment_exit(result, "other")
