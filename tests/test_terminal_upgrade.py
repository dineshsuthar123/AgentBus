from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing

import pytest

from agentbus.execution.schema import MIGRATIONS
from agentbus.execution.state_store import StateStore, StateStoreError
from scripts import terminal_upgrade as upgrade


def test_offline_probe_rejects_newer_and_corrupt_storage(tmp_path):
    assert upgrade.invalid_schemas(tmp_path) == [
        "state-newer",
        "state-invalid",
        "index-newer",
        "index-invalid",
    ]


def test_failed_upgrade_keeps_original_schema_and_backup(tmp_path, monkeypatch):
    manager = upgrade.coordinator(tmp_path / "safe")
    StateStore(manager.state_path)
    with closing(sqlite3.connect(manager.state_path)) as db, db:
        db.execute("DROP TABLE control_submissions")
        db.execute("UPDATE schema_metadata SET value='7' WHERE key='schema_version'")
    monkeypatch.setitem(MIGRATIONS, 7, ("invalid sql",))
    with pytest.raises(StateStoreError, match="migration 7 -> 8 failed"):
        manager.apply()
    assert manager.status().targets[0].current_version == 7
    assert (
        json.loads(manager.journal_path.read_text(encoding="utf-8"))["status"]
        == "failed"
    )
    backups = list((manager.state_path.parent / "migration-backups").glob("*.sqlite3"))
    assert len(backups) == 1
    with closing(sqlite3.connect(backups[0])) as db:
        assert db.execute(
            "SELECT value FROM schema_metadata WHERE key='schema_version'"
        ).fetchone() == ("7",)
        assert db.execute("PRAGMA quick_check").fetchone() == ("ok",)


def test_probe_rejects_matching_package_version_with_wrong_digest(monkeypatch):
    from types import SimpleNamespace

    import agentbus
    import syndra

    fake = SimpleNamespace(
        read_text=lambda _: json.dumps(
            {"archive_info": {"hashes": {"sha256": "a" * 64}}}
        )
    )
    monkeypatch.setattr(upgrade.metadata, "distribution", lambda _: fake)
    monkeypatch.setattr(agentbus, "__file__", str(upgrade.Path(sys.prefix) / "fake"))
    monkeypatch.setattr(syndra, "__file__", str(upgrade.Path(sys.prefix) / "fake"))
    with pytest.raises(RuntimeError, match="intended wheel"):
        upgrade.inspect_origin("b" * 64)


def test_refuse_probe_outside_disposable_installation(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(RuntimeError, match="disposable home"):
        upgrade.probe("upgrade", "a" * 64)
    assert not list(tmp_path.iterdir())
