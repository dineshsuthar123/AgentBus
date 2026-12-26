"""Reproduce bootstrap removal after discovery without skipping service measurements."""

from __future__ import annotations

import json
import subprocess

import pytest

from scripts import enterprise_mixed_load as load

PROJECT = "syndra-enterprise-load-a1234567"
HA = [f"syndra-patroni-qualification-12345678abcd-{name}-1" for name in ("pg1", "pg2", "pg3", "etcd")]


def stats(name):
    return json.dumps({
        "Name": name, "CPUPerc": "2.01%", "MemUsage": "15MiB / 512MiB",
        "BlockIO": "0B / 0B", "NetIO": "0B / 0B", "PIDs": "2", "unrelated": "private",
    })


@pytest.fixture
def lab(monkeypatch):
    monkeypatch.setattr(load, "PROJECT", PROJECT)
    monkeypatch.setattr(load, "METRICS_DSN", "test")
    monkeypatch.setenv("SYNDRA_ENTERPRISE_LOAD_HA_STATS", " ".join(HA))
    sampler = load.ResourceSampler()
    live = {name: f"{i:064x}" for i, name in enumerate(sorted(sampler.required), 1)}

    def ps(*args, timeout=None):
        if args[0] == "run":
            assert args[:3] == ("run", "--rm", "--name")
            live[args[3]] = "f" * 64
            return "private"
        if "--all" in args:
            return "\n".join(live)
        assert "--no-trunc" in args
        return "\n".join(f"{k} {v}" for k, v in live.items())

    monkeypatch.setattr(load, "compose", ps)
    monkeypatch.setattr(load, "command", lambda *args: "\n".join(map(stats, args[5:])))
    return sampler, live


def test_renewal_removal_does_not_invalidate_service_stats(lab, monkeypatch):
    sampler, live = lab
    sampler.bootstrap("benchmark-alpha", ("migrate",))
    sampler.bootstrap("benchmark-beta", ("migrate",))
    gone, present = sampler.bootstraps
    command = load.command

    def collect(*args):
        if gone in args:
            assert args[5:] == (gone,)
            del live[gone]
            raise subprocess.CalledProcessError(1, args, stderr=b"private")
        return command(*args)

    monkeypatch.setattr(load, "command", collect)
    sample = sampler.sample()
    assert {r["Name"] for r in sample["containers"]} == sampler.required | set(HA)
    assert sample["bootstraps"][0] == {"name": gone, "status": "removed_before_read", "stats_exit": 1}
    assert sample["bootstraps"][1]["stats"]["Name"] == present
    assert sampler.bootstraps[gone]["exit"] == 0
    assert sampler.bootstraps[gone]["finished_epoch_s"] >= sampler.bootstraps[gone]["started_epoch_s"]
    assert "private" not in json.dumps([sample, sampler.bootstraps])


@pytest.mark.parametrize("failure", ["missing", "duplicate", "unexpected", "empty", "fields", "placeholder"])
def test_incomplete_service_snapshot_fails_closed(lab, monkeypatch, failure):
    sampler, _ = lab
    rows = [stats(n) for n in [*sampler.required, *HA]]
    broken = {
        "missing": rows[:-1], "duplicate": rows + rows[-1:], "unexpected": rows + [stats("other")],
        "empty": [], "fields": [*rows[:-1], "{}"], "placeholder": [s.replace("2.01%", "--") for s in rows],
    }
    monkeypatch.setattr(load, "command", lambda *args: "\n".join(broken[failure]))
    with pytest.raises(ValueError):
        sampler.sample()


@pytest.mark.parametrize("job", [False, True])
def test_stats_error_on_surviving_container_still_fails(lab, monkeypatch, job):
    sampler, _ = lab
    sampler.bootstrap("benchmark-alpha", ("migrate",))
    name = next(iter(sampler.bootstraps)) if job else HA[0]
    command = load.command

    def fail(*args):
        if name in args:
            raise subprocess.CalledProcessError(1, args)
        return command(*args)

    monkeypatch.setattr(load, "command", fail)
    with pytest.raises(subprocess.CalledProcessError):
        sampler.sample()


def test_only_stopped_worker_may_be_missing(lab):
    sampler, live = lab
    worker = PROJECT + "-worker-1"
    sampler.sample()
    identity = live.pop(worker)
    with pytest.raises(ValueError):
        sampler.sample()
    sampler.outage = identity
    assert sampler.sample()["planned_stop"] == worker
    sampler.outage = None
    live[worker] = "b" * 64
    with pytest.raises(ValueError, match="identity"):
        sampler.sample()


def test_inventory_required_from_first_sample(lab, monkeypatch):
    sampler, live = lab
    del live[PROJECT + "-telemetry-1"]
    with pytest.raises(ValueError):
        sampler.sample()
    monkeypatch.setenv("SYNDRA_ENTERPRISE_LOAD_HA_STATS", " ".join(HA[:-1]))
    with pytest.raises(ValueError):
        load.ResourceSampler()


def test_failed_bootstrap_records_exit_without_credential_output(lab, monkeypatch):
    sampler, _ = lab

    def fail(*args, **kwargs):
        raise subprocess.CalledProcessError(7, args, output=b"private")

    monkeypatch.setattr(load, "compose", fail)
    with pytest.raises(subprocess.CalledProcessError):
        sampler.bootstrap("benchmark-alpha", ("migrate",))
    record, = sampler.bootstraps.values()
    assert record["exit"] == 7 and record["finished_epoch_s"] >= record["started_epoch_s"]
    assert "private" not in json.dumps(record)
