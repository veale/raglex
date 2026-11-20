"""Sequential job queue: at the concurrency cap jobs queue and promote FIFO as slots free;
'add to queue' forces queuing; 'pause scheduled' holds scheduler-origin starts only; a
queued job can be cancelled before it runs."""

from __future__ import annotations

import threading
import time

from raglex import jobs as jobs_mod
from raglex.config import Config
from raglex.facade import Facade
from raglex.jobs import JobManager


def _config(tmp_path) -> Config:
    return Config(
        data_dir=tmp_path, catalogue_path=tmp_path / "cat.sqlite",
        raw_dir=tmp_path / "raw", text_dir=tmp_path / "text",
        settings_path=tmp_path / "settings.json", embed_provider="local-hashing",
        embed_model=None,
    )


def _wait(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


def test_overflow_queues_and_promotes_fifo(tmp_path, monkeypatch):
    monkeypatch.setenv("RAGLEX_MAX_CONCURRENT_JOBS", "1")
    gate = threading.Event()
    started: list[int] = []

    def runner(f, p, cb, cancel):
        started.append(p["n"])
        gate.wait(5)
        return {"n": p["n"]}

    monkeypatch.setitem(jobs_mod.RUNNERS, "test-job", runner)
    jm = JobManager(Facade(_config(tmp_path)))

    r1 = jm.start("test-job", "a", {"n": 1})
    r2 = jm.start("test-job", "b", {"n": 2})
    r3 = jm.start("test-job", "c", {"n": 3})
    assert "queued" not in r1 and r2.get("queued") and r3.get("queued")
    assert _wait(lambda: started == [1])                 # only one runs at the cap
    with jm.facade._open() as (cat, _rs, _ts):
        assert len(cat.running_jobs()) == 1 and len(cat.queued_jobs()) == 2

    gate.set()                                            # release → cascade-promote 2 then 3
    assert _wait(lambda: sorted(started) == [1, 2, 3])
    with jm.facade._open() as (cat, _rs, _ts):
        assert len(cat.queued_jobs()) == 0


def test_add_to_queue_forces_queue_even_with_a_free_slot(tmp_path, monkeypatch):
    monkeypatch.setenv("RAGLEX_MAX_CONCURRENT_JOBS", "6")
    gate = threading.Event()
    monkeypatch.setitem(jobs_mod.RUNNERS, "test-job", lambda f, p, cb, cancel: gate.wait(5))
    jm = JobManager(Facade(_config(tmp_path)))

    r = jm.start("test-job", "a", {"n": 1}, queue=True)   # explicit "add to queue"
    assert r.get("queued")
    with jm.facade._open() as (cat, _rs, _ts):
        assert len(cat.queued_jobs()) == 1 and len(cat.running_jobs()) == 0
    gate.set()


def test_cancel_a_queued_job(tmp_path, monkeypatch):
    monkeypatch.setenv("RAGLEX_MAX_CONCURRENT_JOBS", "1")
    gate = threading.Event()
    monkeypatch.setitem(jobs_mod.RUNNERS, "test-job", lambda f, p, cb, cancel: gate.wait(5))
    jm = JobManager(Facade(_config(tmp_path)))

    jm.start("test-job", "a", {"n": 1})                   # runs (blocked on gate)
    r2 = jm.start("test-job", "b", {"n": 2})              # queued
    res = jm.cancel(r2["job_id"])
    assert res.get("was_queued") and res.get("cancelled")
    with jm.facade._open() as (cat, _rs, _ts):
        assert len(cat.queued_jobs()) == 0
        assert cat.get_job(r2["job_id"])["status"] == "cancelled"
    gate.set()


def test_pause_holds_scheduler_origin_only(tmp_path, monkeypatch):
    monkeypatch.setenv("RAGLEX_SCHEDULER_PAUSED", "1")
    monkeypatch.setitem(jobs_mod.RUNNERS, "test-job", lambda f, p, cb, cancel: {})
    facade = Facade(_config(tmp_path))

    sched = JobManager(facade, origin="scheduler")
    assert sched.start("test-job", "recurring", {}).get("paused") is True
    with facade._open() as (cat, _rs, _ts):
        assert len(cat.running_jobs()) == 0 and len(cat.queued_jobs()) == 0

    api = JobManager(facade, origin="api")               # manual work still runs
    assert "paused" not in api.start("test-job", "manual", {})


def test_max_concurrent_is_configurable(tmp_path, monkeypatch):
    monkeypatch.setenv("RAGLEX_MAX_CONCURRENT_JOBS", "3")
    jm = JobManager(Facade(_config(tmp_path)))
    assert jm._max_concurrent() == 3
    monkeypatch.setenv("RAGLEX_MAX_CONCURRENT_JOBS", "not-a-number")
    assert jm._max_concurrent() == jobs_mod.MAX_CONCURRENT_JOBS   # falls back to the default


def test_static_exports_skip_the_queue(tmp_path, monkeypatch):
    """Someone is waiting at the browser for the file: a full queue must not hold it up."""
    monkeypatch.setenv("RAGLEX_MAX_CONCURRENT_JOBS", "1")
    gate = threading.Event()

    def runner(f, p, cb, cancel):
        gate.wait(5)
        return {}

    monkeypatch.setitem(jobs_mod.RUNNERS, "test-job", runner)
    monkeypatch.setitem(jobs_mod.RUNNERS, "static-export", runner)
    monkeypatch.setitem(jobs_mod.RUNNERS, "static-bundle", runner)
    jm = JobManager(Facade(_config(tmp_path)))

    jm.start("test-job", "a long import", {"n": 1})            # fills the only slot
    waiting = jm.start("test-job", "another", {"n": 2})         # ordinary work waits
    assert waiting.get("queued")
    assert "queued" not in jm.start("static-export", "one edition", {"stable_id": "x"})
    assert "queued" not in jm.start("static-bundle", "the whole set", {"zip": True})
    with jm.facade._open() as (cat, _rs, _ts):
        kinds = sorted(j["kind"] for j in cat.running_jobs())
    assert kinds == ["static-bundle", "static-export", "test-job"]
    jm.cancel(waiting["job_id"])   # don't let it promote into this test's teardown
    gate.set()


def test_a_consolidation_import_never_waits_behind_the_queue(tmp_path, monkeypatch):
    """It is triggered by a reader OPENING an EU act whose dated versions are absent, and
    it decides which text that page shows. Queued behind a multi-hour harvest it arrives
    long after the reader has gone, and the act keeps serving un-consolidated text."""
    monkeypatch.setenv("RAGLEX_MAX_CONCURRENT_JOBS", "1")
    gate = threading.Event()

    def runner(f, p, cb, cancel):
        gate.wait(5)
        return {}

    monkeypatch.setitem(jobs_mod.RUNNERS, "test-job", runner)
    monkeypatch.setitem(jobs_mod.RUNNERS, "sync-eu-consolidations", runner)
    jm = JobManager(Facade(_config(tmp_path)))

    assert "queued" not in jm.start("test-job", "a long harvest", {"n": 1})
    assert jm.start("test-job", "another", {"n": 2}).get("queued")   # cap reached
    # …but the consolidation import runs anyway
    r = jm.start("sync-eu-consolidations", "consolidations for 32002L0021",
                 {"stable_id": "32002L0021"})
    assert "queued" not in r, r
    gate.set()


def test_two_imports_of_the_same_act_still_dedup(tmp_path, monkeypatch):
    """Exempt from QUEUEING, not from dedup: a second reader opening the same act joins
    the first import rather than starting a duplicate Cellar walk."""
    gate = threading.Event()

    def runner(f, p, cb, cancel):
        gate.wait(5)
        return {}

    monkeypatch.setitem(jobs_mod.RUNNERS, "sync-eu-consolidations", runner)
    jm = JobManager(Facade(_config(tmp_path)))

    first = jm.start("sync-eu-consolidations", "a", {"stable_id": "32002L0021"})
    second = jm.start("sync-eu-consolidations", "a", {"stable_id": "32002L0021"})
    assert second.get("already_running") and second["job_id"] == first["job_id"]
    # a DIFFERENT act is its own job
    other = jm.start("sync-eu-consolidations", "b", {"stable_id": "32016R0679"})
    assert other["job_id"] != first["job_id"]
    gate.set()


def test_an_exempt_job_does_not_eat_a_queue_slot(tmp_path, monkeypatch):
    """Queue-exempt kinds run BESIDE the queue, not in it. Counting them against the cap
    inverted the exemption: reader-triggered consolidation imports pinned the box at
    capacity and every queued harvest waited behind work that was never meant to take a
    slot."""
    monkeypatch.setenv("RAGLEX_MAX_CONCURRENT_JOBS", "2")
    gate = threading.Event()

    def runner(f, p, cb, cancel):
        gate.wait(5)
        return {}

    monkeypatch.setitem(jobs_mod.RUNNERS, "test-job", runner)
    monkeypatch.setitem(jobs_mod.RUNNERS, "sync-eu-consolidations", runner)
    jm = JobManager(Facade(_config(tmp_path)))

    # two readers open two different EU acts — both exempt, both running, cap untouched
    jm.start("sync-eu-consolidations", "a", {"stable_id": "32002L0021"})
    jm.start("sync-eu-consolidations", "b", {"stable_id": "32016R0679"})
    # …so BOTH real slots are still free
    assert "queued" not in jm.start("test-job", "one", {"n": 1})
    assert "queued" not in jm.start("test-job", "two", {"n": 2})
    assert jm.start("test-job", "three", {"n": 3}).get("queued")   # now genuinely full

    state = jm.queue_state()
    assert state["slots_used"] == 2 and state["over_cap"] == 2 and state["queued"] == 1
    gate.set()


def test_a_queued_job_promotes_into_a_slot_an_exempt_job_is_not_holding(tmp_path, monkeypatch):
    monkeypatch.setenv("RAGLEX_MAX_CONCURRENT_JOBS", "1")
    gate = threading.Event()
    started: list[int] = []

    def runner(f, p, cb, cancel):
        started.append(p.get("n", 0))
        gate.wait(5)
        return {}

    monkeypatch.setitem(jobs_mod.RUNNERS, "test-job", runner)
    monkeypatch.setitem(jobs_mod.RUNNERS, "sync-eu-consolidations", runner)
    jm = JobManager(Facade(_config(tmp_path)))

    jm.start("sync-eu-consolidations", "reader-triggered", {"stable_id": "32016R0679"})
    queued = jm.start("test-job", "waiting", {"n": 7}, queue=True)
    assert queued.get("queued")
    assert jm.promote_queued() == [queued["job_id"]]   # the exempt job blocks nothing
    assert _wait(lambda: 7 in started)
    gate.set()


def test_a_dedup_hit_says_whether_it_is_running_or_merely_queued(tmp_path, monkeypatch):
    """The scheduler reported every hit as "still running", which described a job that had
    not started as one that would not finish — and sent me looking in the wrong place."""
    monkeypatch.setenv("RAGLEX_MAX_CONCURRENT_JOBS", "1")
    gate = threading.Event()

    def runner(f, p, cb, cancel):
        gate.wait(5)
        return {}

    monkeypatch.setitem(jobs_mod.RUNNERS, "run-watch", runner)
    jm = JobManager(Facade(_config(tmp_path)))

    first = jm.start("run-watch", "watch 84", {"watch_id": 84})
    assert jm.start("run-watch", "watch 84", {"watch_id": 84})["state"] == "running"
    # a DIFFERENT watch has to queue behind it, and a repeat of that one says so
    second = jm.start("run-watch", "watch 79", {"watch_id": 79})
    assert second.get("queued")
    assert jm.start("run-watch", "watch 79", {"watch_id": 79})["state"] == "queued"
    assert first["job_id"] != second["job_id"]
    gate.set()


def test_the_jobs_dock_poll_advances_the_queue(tmp_path, monkeypatch):
    """The dock is the panel you actually watch while work runs, and it polls list().
    Promotion was hooked only onto the queue-status endpoint, which just the Maintain
    page polls — so on every other screen a freed slot sat empty until the scheduler's
    900s tick, showing "Waiting for a slot" with slots free and nothing blocking."""
    monkeypatch.setenv("RAGLEX_MAX_CONCURRENT_JOBS", "2")
    gate = threading.Event()
    started: list[int] = []

    def runner(f, p, cb, cancel):
        started.append(p.get("n", 0))
        gate.wait(5)
        return {}

    monkeypatch.setitem(jobs_mod.RUNNERS, "test-job", runner)
    jm = JobManager(Facade(_config(tmp_path)))

    a = jm.start("test-job", "a", {"n": 1}, queue=True)
    b = jm.start("test-job", "b", {"n": 2}, queue=True)
    assert a.get("queued") and b.get("queued")
    with jm.facade._open() as (cat, _rs, _ts):
        assert len(cat.running_jobs()) == 0

    jm.list()                                     # the dock's read
    assert _wait(lambda: sorted(started) == [1, 2])
    gate.set()


def test_reading_the_jobs_list_can_be_asked_not_to_promote(tmp_path, monkeypatch):
    """A caller that only wants to look — a test, an export — should be able to."""
    monkeypatch.setenv("RAGLEX_MAX_CONCURRENT_JOBS", "2")
    monkeypatch.setitem(jobs_mod.RUNNERS, "test-job", lambda f, p, cb, cancel: {})
    jm = JobManager(Facade(_config(tmp_path)))
    jm.start("test-job", "a", {"n": 1}, queue=True)
    jm.list(promote=False)
    with jm.facade._open() as (cat, _rs, _ts):
        assert len(cat.queued_jobs()) == 1 and len(cat.running_jobs()) == 0


def test_reader_consolidation_checks_have_a_separate_bounded_capacity(tmp_path, monkeypatch):
    gate = threading.Event()
    def runner(f, p, cb, cancel):
        gate.wait(5)
        return {}
    monkeypatch.setitem(jobs_mod.RUNNERS, 'sync-eu-consolidations', runner)
    jm = JobManager(Facade(_config(tmp_path)))
    try:
        a = jm.start('sync-eu-consolidations', 'first', {'stable_id': '32016R0679'})
        b = jm.start('sync-eu-consolidations', 'second', {'stable_id': '32022R2065'})
        c = jm.start('sync-eu-consolidations', 'third', {'stable_id': '32024R1689'})
        assert not a.get('queued') and not b.get('queued')
        assert c.get('queued')
        assert jm.promote_queued() == []
        duplicate = jm.start('sync-eu-consolidations', 'third again', {'stable_id': '32024R1689'})
        assert duplicate['job_id'] == c['job_id']
        assert duplicate['state'] == 'queued'
        jm.cancel(c['job_id'])
    finally:
        gate.set()
