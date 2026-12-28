"""Deterministic scheduling boundaries independent of PostgreSQL wall time."""

from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("psycopg_pool")

from agentbus.enterprise.durability import CommitUnconfirmed, DurabilityUnavailable
from agentbus.enterprise.recovery_gate import RecoveryBlocked
from agentbus.enterprise.runtime import worker


@pytest.fixture
def loop(monkeypatch):
    stop, wake = Event(), Event()
    runtime = Mock()
    actions = Mock()
    actions.reconcile_due.return_value = False
    work = Mock(return_value=False)
    clock = SimpleNamespace(now=0.0, reads=0)

    def monotonic():
        clock.reads += 1
        assert clock.reads < 100, "worker spun without progress"
        return clock.now

    def advance(seconds):
        assert seconds > 0
        clock.now += seconds

    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=monotonic))
    monkeypatch.setattr(worker, "work_once", work)
    monkeypatch.setattr(stop, "wait", Mock(side_effect=advance))
    monkeypatch.setattr(wake, "wait", Mock(side_effect=advance))

    def run():
        worker._run_worker(("alpha", "beta"), runtime, actions, "worker", "default", stop, wake)

    return SimpleNamespace(run=run, stop=stop, wake=wake, clock=clock, work=work,
                           register=runtime.register_worker, reconcile=actions.reconcile_due)


@pytest.mark.parametrize("phase", ["register", "reconcile", "work"])
def test_lock_timeout_defers_only_affected_tenant(loop, phase, caplog):
    attempts, progress = [], []

    def contend():
        attempts.append(loop.clock.now)
        if len(attempts) <= 2:
            raise psycopg.errors.LockNotAvailable("private record")

    if phase == "register":
        loop.register.side_effect = lambda tenant, *_: contend() if tenant == "alpha" else None
    elif phase == "reconcile":
        loop.reconcile.side_effect = lambda tenant: contend() if tenant == "alpha" else False

    def work(runtime, tenant, worker_id, **kwargs):
        if tenant == "beta":
            progress.append(loop.clock.now)
        else:
            if phase == "work":
                contend()
            assert len(attempts) == 3
            loop.stop.set()
        return False

    loop.work.side_effect = work
    loop.run()
    assert attempts == [0, 2, 4]
    assert progress == [0, 0.5, 1, 1.5, 2, 2.5, 3, 3.5]
    assert loop.reconcile.call_args_list.count(call("beta")) == len(progress)
    assert loop.register.call_args_list.count(call("beta", "worker", "default")) == 1
    assert "private record" not in caplog.text
    loop.stop.wait.assert_not_called()


@pytest.mark.parametrize("error", [
    psycopg.OperationalError, psycopg.errors.QueryCanceled, DurabilityUnavailable,
    CommitUnconfirmed, RecoveryBlocked,
])
def test_global_failure_blocks_the_sweep_until_backoff_and_recovery(loop, error):
    visits = []

    def reconcile(tenant):
        visits.append((tenant, loop.clock.now))
        if len(visits) == 1:
            raise error("unavailable")
        if tenant == "beta":
            loop.stop.set()
        return False

    loop.reconcile.side_effect = reconcile
    loop.run()
    assert visits == [("alpha", 0), ("alpha", 2), ("beta", 2)]
    loop.stop.wait.assert_called_once_with(2)
    assert [args.args[1] for args in loop.work.call_args_list] == ["alpha", "beta"]


def test_all_cooling_waits_for_first_deadline_despite_notifications(loop):
    visits = []

    def register(tenant, *_):
        visits.append((tenant, loop.clock.now))
        if len(visits) == 3:
            loop.stop.set()
            return
        loop.clock.now += 0.25
        loop.wake.set()
        raise psycopg.errors.LockNotAvailable()

    loop.register.side_effect = register
    loop.run()
    assert visits == [("alpha", 0), ("beta", 0.25), ("alpha", 2.25)]
    loop.stop.wait.assert_called_once_with(1.75)
    loop.wake.wait.assert_not_called()


def test_shutdown_interrupts_all_tenant_cooldown(loop):
    loop.register.side_effect = psycopg.errors.LockNotAvailable()
    loop.stop.wait.side_effect = lambda seconds: loop.stop.set()
    loop.run()
    loop.stop.wait.assert_called_once_with(2)
    assert loop.register.call_count == 2
    loop.work.assert_not_called()


def test_healthy_tenant_can_wake_while_another_is_cooling(loop):
    loop.register.side_effect = [psycopg.errors.LockNotAvailable(), None]
    loop.wake.wait.side_effect = lambda seconds: loop.wake.set()

    def work(runtime, tenant, worker_id, **kwargs):
        assert tenant == "beta"
        if loop.work.call_count == 2:
            loop.stop.set()
            return True
        return False

    loop.work.side_effect = work
    loop.run()
    loop.wake.wait.assert_called_once_with(0.5)
    assert loop.work.call_count == 2
    assert not loop.wake.is_set()
    loop.stop.wait.assert_not_called()
