"""The Helm database init must honor the service schema and recovery checks."""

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
CHECK = CHART / "files/database_readiness.py"
DSN = "postgresql://syndra_enterprise_service:never-print-this@database/syndra"


def run_check(monkeypatch, capsys, *, component="worker", startup=None, check=None):
    monkeypatch.setenv("SYNDRA_ENTERPRISE_DSN", DSN)
    monkeypatch.setattr(sys, "argv", [str(CHECK), component])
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
        "Enterprise database readiness check failed.\n"
        if exit_status.value.code
        else ""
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


@pytest.mark.parametrize("component", ["worker", "siem"])
@pytest.mark.parametrize("error", [RuntimeError(DSN), RecoveryBlocked(DSN)])
def test_worker_never_starts_with_unready_or_quarantined_db(
    monkeypatch, capsys, component, error
):
    status, calls = run_check(monkeypatch, capsys, component=component, check=error)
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
    sys.argv = [sys.argv[1], "worker"]
    runpy.run_path(sys.argv[0], run_name="__main__")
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


def test_api_waits_for_schema_but_preserves_operator_recovery(monkeypatch, capsys):
    status, calls = run_check(
        monkeypatch,
        capsys,
        component="api",
        check=[psycopg.errors.UndefinedTable(DSN), RuntimeError(DSN), None],
    )
    assert status == 0
    assert calls == [call.open(), call.check(allow_quarantine=True), call.close()] * 3


def test_unrecognized_mode_cannot_request_quarantine_access(monkeypatch, capsys):
    status, calls = run_check(monkeypatch, capsys, component="API")
    assert status == 1
    assert not calls


def test_all_database_clients_use_restricted_init():
    helpers = (CHART / "templates/_helpers.tpl").read_text(encoding="utf-8")
    init = helpers.split('define "syndra.schemaInit"', 1)[1].split("{{- end -}}", 1)[0]
    assert (
        'required "Missing database schema check" (.root.Files.Get "files/database_readiness.py")'
        in init
    )
    assert 'include "syndra.containerSecurity"' in init
    assert 'include "syndra.databaseEnv"' in init
    assert "envFrom:" not in init and "volumeMounts:" not in init
    env = helpers.split('define "syndra.databaseEnv"', 1)[1].split("{{- end -}}", 1)[0]
    assert ".Values.api.existingSecret" in env and ".Values.api.dsnKey" in env
    assert "ADMIN_DSN" not in env and "Values.migration" not in env
    for component in ("worker", "siem", "api"):
        chart = (CHART / f"templates/{component}.yaml").read_text(encoding="utf-8")
        if component == "worker":
            assert chart.count('include "syndra.workerDeployment"') == 2
        deployment = chart.split("initContainers:", 1)[1].split("containers:", 1)[0]
        assert 'include "syndra.schemaInit"' in deployment
        assert f'"component" "{component}"' in deployment
