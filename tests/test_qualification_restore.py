from scripts.qualification.recovery import drill


def test_offline_approval_snapshot_and_trace_restore(tmp_path):
    result = drill(tmp_path)
    assert result["run"] == "succeeded"
    assert result["attempts"] == result["invocations"] == 1
    assert result["trace_objects_verified"] > 0
