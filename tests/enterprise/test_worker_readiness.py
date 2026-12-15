"""The Helm worker init must honor the service schema and recovery checks."""

import logging
import os
import runpy
import subprocess
import sys
from pathlib import Path
from unittest.mock import call, patch

import psycopg
import pytest

from agentbus.enterprise.recovery_gate import RecoveryBlocked

CHART = Path(__file__).resolve().parents[2] / "deploy/helm/syndra-enterprise"
CHECK = CHART / "files/worker_readiness.py"
DSN = "postgresql://syndra_enterprise_service:never-print-this@database/syndra"


def run_check(monkeypatch, capsys, *, startup=None, check=None):
    monkeypatch.setenv("SYNDRA_ENTERPRISE_DSN", DSN)
    previous_level = logging.root.manager.disable
    with (
        patch("agentbus.enterprise.db.Database", autospec=True) as database,
        patch("time.sleep") as sleep,
        patch("threading.Timer") as timer,
        pytest.raises(SystemExit) as exit_status,
    ):
        db = database.return_value
        db.open.side_effect = startup
        db.check.side_effect = check
        try:
            runpy.run_path(str(CHECK), run_name="__main__")
        finally:
            logging.disable(previous_level)
    timer.assert_called_once_with(150, os._exit, args=(1,))
    assert timer.return_value.daemon is True
    timer.return_value.start.assert_called_once_with()
    out, err = capsys.readouterr()
    assert not out
    assert err == (
        "Worker database readiness check failed.\n" if exit_status.value.code else ""
    )
    assert database.call_args_list == [call(DSN, max_size=1)] * database.call_count
    assert sleep.call_args_list == [call(2)] * (database.call_count - 1)
    return exit_status.value.code, db.method_calls


def test_worker_waits_for_connection_tables_and_migration_digests(monkeypatch, capsys):
    status, calls = run_check(
        monkeypatch,
        capsys,
        startup=[psycopg.OperationalError(DSN), None, None, None],
        check=[psycopg.errors.UndefinedTable(DSN), RuntimeError(DSN), None],
    )
    assert status == 0
    assert (
        calls
        == [call.open(), call.close()] + [call.open(), call.check(), call.close()] * 3
    )


@pytest.mark.parametrize("error", [RuntimeError(DSN), RecoveryBlocked(DSN)])
def test_worker_never_starts_with_unready_or_quarantined_db(monkeypatch, capsys, error):
    status, calls = run_check(monkeypatch, capsys, check=error)
    assert status == 1
    assert calls == [call.open(), call.check(), call.close()] * 60


def test_invalid_dsn_does_not_leak_or_approve_startup(monkeypatch, capsys):
    status, calls = run_check(monkeypatch, capsys, startup=ValueError(DSN))
    assert status == 1
    assert calls == [call.open(), call.close()]


def test_watchdog_terminates_a_stalled_probe():
    # Exercise the real forced exit in a child process with an accelerated clock.
    child = """
import os, runpy, sys, threading, time
from unittest.mock import patch

timer = threading.Timer
os.environ["SYNDRA_ENTERPRISE_DSN"] = "synthetic"
with patch("agentbus.enterprise.db.Database") as db:
    def stalled():
        print("checking", flush=True)
        time.sleep(30)
    db.return_value.check.side_effect = stalled
    threading.Timer = lambda seconds, *a, **kw: timer(seconds / 300, *a, **kw)
    runpy.run_path(sys.argv[1], run_name="__main__")
"""
    result = subprocess.run(
        [sys.executable, "-c", child, str(CHECK)],
        cwd=CHART.parents[2],
        check=False,
        capture_output=True,
        timeout=20,
    )
    assert result.returncode == 1
    assert result.stdout.strip() == b"checking"
    assert not result.stderr


def test_all_worker_pools_use_restricted_init():
    chart = (CHART / "templates/worker.yaml").read_text(encoding="utf-8")
    assert chart.count('include "syndra.workerDeployment"') == 2
    deployment = chart.split('define "syndra.workerDeployment"', 1)[1]
    init = deployment.split("initContainers:", 1)[1].split("containers:", 1)[0]
    assert (
        'required "Missing worker schema check" (.root.Files.Get "files/worker_readiness.py")'
        in init
    )
    assert 'include "syndra.containerSecurity"' in init
    assert 'include "syndra.workerDatabaseEnv"' in init
    assert deployment.count('include "syndra.workerDatabaseEnv"') == 2
    assert ".Values.api.existingSecret" in chart and ".Values.api.dsnKey" in chart
    assert "ADMIN_DSN" not in chart and "Values.migration" not in chart
