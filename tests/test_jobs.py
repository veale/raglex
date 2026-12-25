"""Durable, cross-process background jobs (§8) and the alerts that watch them.

The registry is a table, not a process-memory dict, for three reasons this file pins:
history survives a restart, a job started by one process is visible to another (the
scheduler's nightly harvest in the API's panel), and cancellation crosses that boundary. The
drain-stall alert is the safeguard that would have caught the poisoned-skip-list bug in a
day instead of seventeen days.
"""

from __future__ import annotations

import tempfile

from raglex.config import Config
from raglex.facade import Facade
from raglex.jobs import JobManager, _scan_conflict, _source_conflict
from raglex.ops import AlertThresholds, check_alerts


def _facade() -> Facade:
    import os

    os.environ["RAGLEX_DATA_DIR"] = tempfile.mkdtemp()
    return Facade(Config.from_env())


def _finished_job(f: Facade, kind: str, result: dict) -> str:
    """Seed a completed job row directly — the shape the manager's worker leaves behind."""
    import uuid

    jid = uuid.uuid4().hex[:8]
    with f._open() as (cat, _rs, _ts):
        cat.create_job(jid, kind, kind, {})
        cat.finish_job(jid, "done", result)
    return jid


def test_job_row_is_visible_across_managers():
    # Two managers = two "processes" over one DB. What one records, the other sees — this
    # is exactly how the scheduler's nightly harvest shows up in the API's jobs panel.
    f = _facade()
    _finished_job(f, "harvest-all", {"harvested": 3})
    api_view = JobManager(f, origin="api").list()
    assert len(api_view) == 1 and api_view[0]["kind"] == "harvest-all"
    assert api_view[0]["result"] == {"harvested": 3}


def test_orphan_reaping_only_touches_own_origin():
    f = _facade()
    with f._open() as (cat, _rs, _ts):
        cat.create_job("api1", "harvest-all", "x", {}, origin="api")
        cat.create_job("sch1", "auto-drain", "x", {}, origin="scheduler")
    # the API restarts: its own leftover 'running' row is interrupted, the scheduler's isn't
    assert JobManager(f, origin="api").reap_orphans() == 1
    with f._open() as (cat, _rs, _ts):
        assert cat.get_job("api1")["status"] == "interrupted"
        assert cat.get_job("sch1")["status"] == "running"


def test_web_process_reaps_api_and_mcp_jobs_but_not_scheduler_jobs():
    from raglex.web.app import _reap_inprocess_jobs

    f = _facade()
    with f._open() as (cat, _rs, _ts):
        cat.create_job("api1", "non-resumable", "x", {}, origin="api")
        cat.create_job("mcp1", "non-resumable", "x", {}, origin="mcp")
        cat.create_job("sch1", "non-resumable", "x", {}, origin="scheduler")
    assert _reap_inprocess_jobs(f) == 2
    with f._open() as (cat, _rs, _ts):
        assert cat.get_job("api1")["status"] == "interrupted"
        assert cat.get_job("mcp1")["status"] == "interrupted"
        assert cat.get_job("sch1")["status"] == "running"


def test_cancel_crosses_the_process_boundary():
    f = _facade()
    with f._open() as (cat, _rs, _ts):
        cat.create_job("j1", "harvest-all", "x", {}, origin="scheduler")
    # the API cancels a job the scheduler is running; the worker polls the flag off the row
    JobManager(f, origin="api").cancel("j1")
    with f._open() as (cat, _rs, _ts):
        assert cat.job_cancelled("j1") is True


def test_restart_rebuilds_from_stored_params(monkeypatch):
    f = _facade()
    with f._open() as (cat, _rs, _ts):
        cat.create_job("old", "harvest-all", "harvest all", {"limit": 7}, origin="api")
        cat.finish_job("old", "error", {"error": "socket died"})
    started: dict = {}
    mgr = JobManager(f, origin="api")

    def fake_start(kind, label, params, **resume):
        started.update(kind=kind, params=params, resume=resume)
        return {"job_id": "new"}
    monkeypatch.setattr(mgr, "start", fake_start)

    res = mgr.restart("old")
    assert res["restarted_from"] == "old"
    assert started["kind"] == "harvest-all" and started["params"] == {"limit": 7}
    assert started["resume"]["resumed_from"] == "old"
    assert started["resume"]["root_job_id"] == "old"


def test_harvest_restart_restores_discovery_cursor(monkeypatch):
    f = _facade()
    with f._open() as (cat, _rs, _ts):
        cat.create_job(
            "nl-old", "harvest-source", "NL backfill",
            {"source": "nl-rechtspraak", "backfill": True, "options": {}},
            origin="api", checkpoint={
                "phase": "discover", "source": "nl-rechtspraak",
                "resume_offset": 930_001,
            },
        )
        cat.finish_job("nl-old", "interrupted", {})
    started: dict = {}
    mgr = JobManager(f, origin="api")

    def fake_start(kind, label, params, **resume):
        started.update(kind=kind, params=params, resume=resume)
        return {"job_id": "nl-new"}

    monkeypatch.setattr(mgr, "start", fake_start)
    mgr.restart("nl-old")
    assert started["params"]["options"]["start_offset"] == 930_001
    assert started["params"]["resume_unfinished"] is True


def test_harvest_restart_always_finishes_stored_extraction_backlog(monkeypatch):
    """Even a source without an offset cursor can finish storage before a deploy and be
    interrupted during extraction. Its resumed discovery may yield zero at the completed
    backfill frontier, so the durable never-extracted backlog must be selected explicitly."""
    f = _facade()
    with f._open() as (cat, _rs, _ts):
        cat.create_job(
            "cma-old", "harvest-source", "CMA backfill",
            {"source": "uk-cma-guidance", "backfill": True, "max_pages": None},
            origin="api", checkpoint={"phase": "extract", "done": 43},
        )
        cat.finish_job("cma-old", "interrupted", {})
    started = {}
    mgr = JobManager(f, origin="api")
    monkeypatch.setattr(
        mgr, "start",
        lambda kind, label, params, **resume: (
            started.update(params=params) or {"job_id": "cma-new"}),
    )
    mgr.restart("cma-old")
    assert started["params"]["resume_unfinished"] is True


def test_uk_materials_restart_restores_parent_and_postprocess_cursors(monkeypatch):
    f = _facade()
    with f._open() as (cat, _rs, _ts):
        cat.create_job(
            "ukmat-old", "backfill-uk-materials", "UK materials", {}, origin="api",
            checkpoint={"phase": "notes", "after_stable_id": "uksi/2019/999"},
        )
        cat.finish_job("ukmat-old", "interrupted", {})
    started = {}
    mgr = JobManager(f, origin="api")
    monkeypatch.setattr(
        mgr, "start",
        lambda kind, label, params, **resume:
            started.update(kind=kind, params=params) or {"job_id": "ukmat-new"},
    )
    mgr.restart("ukmat-old")
    assert started["kind"] == "backfill-uk-materials"
    assert started["params"]["start_phase"] == "notes"
    assert started["params"]["after_stable_id"] == "uksi/2019/999"


def test_eu_annex_repair_restart_uses_stable_id_checkpoint(monkeypatch):
    f = _facade()
    with f._open() as (cat, _rs, _ts):
        cat.create_job(
            "annex-old", "repair-eu-annexes", "repair EU annexes",
            {"limit": 100000}, origin="api",
            checkpoint={
                "phase": "repair",
                "source": "eu-legislation",
                "after_stable_id": "32005L0029",
            },
        )
        cat.finish_job("annex-old", "interrupted", {})
    started: dict = {}
    mgr = JobManager(f, origin="api")
    monkeypatch.setattr(
        mgr, "start",
        lambda kind, label, params, **resume:
            started.update(kind=kind, params=params) or {"job_id": "annex-new"},
    )
    mgr.restart("annex-old")
    assert started["kind"] == "repair-eu-annexes"
    assert started["params"]["after_stable_id"] == "32005L0029"


def test_checkpoint_is_distinct_from_display_progress():
    f = _facade()
    with f._open() as (cat, _rs, _ts):
        cat.create_job("scan", "rescan-citations", "scan", {}, root_job_id="scan",
                       resume_policy="checkpoint")
        cat.heartbeat_job("scan", {"stage": "scan", "done": 2}, [],
                          checkpoint={"completed": 1, "last_id": "doc/1"})
        row = JobManager(f).get("scan")
    assert row["progress"]["done"] == 2
    assert row["resume"]["checkpoint"] == {"completed": 1, "last_id": "doc/1"}


def test_document_search_restart_restores_both_source_and_document_cursor(monkeypatch):
    f = _facade()
    with f._open() as (cat, _, __):
        cat.create_job('search-old', 'build-document-search', 'build', {},
                       checkpoint={'source': 'uk-caselaw', 'after_stable_id': 'uksc/2024/7'})
        cat.finish_job('search-old', 'interrupted', {})
    started = {}
    manager = JobManager(f)
    def fake_start(kind, label, params, **kwargs):
        started.update(params)
        return {'job_id': 'search-new'}
    monkeypatch.setattr(manager, 'start', fake_start)
    manager.restart('search-old')
    assert started['after_source'] == 'uk-caselaw'
    assert started['after_stable_id'] == 'uksc/2024/7'


def test_document_search_runner_accepts_manager_lineage():
    from raglex.jobs import RUNNERS
    result = RUNNERS['build-document-search'](_facade(), {'_resume_run_id': 'root'},
                                             lambda **event: None, lambda: False)
    assert 'requires PostgreSQL' in result['error']


def test_scan_run_marker_excludes_only_committed_documents(catalogue):
    from raglex.core.models import DocType, Record

    for sid in ("doc/a", "doc/b", "doc/c"):
        rec = Record(source="x", stable_id=sid, doc_type=DocType.JUDGMENT,
                     raw_bytes=sid.encode(), text="text")
        rec.ensure_payload_hash()
        catalogue.upsert_document(rec, text_path="dummy")
    catalogue.mark_extracted("doc/a", run_id="root-1")
    catalogue.mark_extracted("doc/b", run_id="another-run")
    assert set(catalogue.text_document_ids(exclude_extraction_run_id="root-1")) == {"doc/b", "doc/c"}


def test_running_restart_cancels_before_replacement(monkeypatch):
    f = _facade()
    with f._open() as (cat, _rs, _ts):
        cat.create_job("live", "rescan-citations", "scan", {}, origin="api")
    mgr = JobManager(f, origin="api")
    monkeypatch.setattr(mgr, "start", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("replacement must not overlap live worker")))
    result = mgr.restart("live")
    assert result["cancelling"] and result["restart_when_stopped"]
    with f._open() as (cat, _rs, _ts):
        assert cat.job_cancelled("live")


def test_startup_auto_resumes_only_declared_safe_kinds(monkeypatch):
    f = _facade()
    with f._open() as (cat, _rs, _ts):
        cat.create_job("scan", "rescan-citations", "scan", {}, origin="api")
        cat.create_job("fts", "build-fts", "fts", {}, origin="api")
        cat.create_job("rank", "rebuild-authority", "rank", {}, origin="api")
    resumed = []
    mgr = JobManager(f, origin="api")
    monkeypatch.setattr(mgr, "_resume_row", lambda row: resumed.append(row["job_id"]))
    assert mgr.reap_orphans(auto_resume=True) == 3
    assert resumed == ["scan", "fts"]


def test_reparse_of_one_source_never_runs_beside_itself():
    """Two reparse-source jobs over the same source must not overlap.

    They did: one was auto-resumed by reap_orphans at API startup while the other was
    promoted off the queue two seconds later, and both rewrote the text of all 100,027
    uk-legislation documents while re-anchoring the same citations against it — 1.79M
    offsets on one run against 123k on the other, for the same document set. The kind
    was in none of the three guards.
    """
    running = {"kind": "reparse-source", "params_json": '{"source": "uk-legislation"}'}
    assert _scan_conflict("reparse-source", {"source": "uk-legislation"}, running)
    # it writes citation offsets, so it conflicts with the other passes over that source
    assert _scan_conflict("reanchor-citations", {"source": "uk-legislation"}, running)
    # …but disjoint sources are independent work and still run in parallel
    assert not _scan_conflict("reparse-source", {"source": "fr-dila"}, running)


def test_two_harvests_of_one_source_never_run_together():
    """A resumed harvest and a fresh one of the same source are the same work.

    Dedup keys on the exact params, and a resumed harvest carries resume_unfinished plus a
    discovery cursor — so the two look like different jobs and both start. That happened
    three times in one day on uk-parl-committees, twice because a deploy interrupted a
    backfill which then auto-resumed alongside its replacement: both walked the same
    catalogue, asked the same API for the same pages, and competed for the one browser.
    """
    running = {"kind": "harvest-source",
               "params_json": '{"source": "uk-parl-committees", "backfill": true, '
                              '"resume_unfinished": true, "options": {"start_offset": 7300}}'}
    fresh = {"source": "uk-parl-committees", "backfill": True}
    assert _source_conflict("harvest-source", fresh, running)
    # a different source is unrelated work and still runs in parallel
    assert not _source_conflict("harvest-source", {"source": "uk-legislation"}, running)
    # and this guard is only about harvests — it must not block anything else
    assert not _source_conflict("reparse-source", fresh, running)


def test_rollup_chain_is_off_unless_asked_for():
    """The roll-ups are scheduled tasks (weekly, 04:00) and feed ranking, not
    correctness. Chaining a whole-graph PageRank walk off every corpus-growing job was
    most of what made a continuously-harvesting box sluggish, so it is opt-in."""
    f = _facade()
    JobManager(f, origin="api")._chain_postprocess("import-caselaw-zip", {"imported": 5})
    with f._open() as (cat, _rs, _ts):
        assert "rebuild-citation-counts" not in {j["kind"] for j in cat.queued_jobs()}
        assert "rebuild-authority" not in {j["kind"] for j in cat.queued_jobs()}


def test_uk_materials_completion_queues_visible_static_rebuild(monkeypatch):
    from raglex import static_bundle

    f = _facade()
    monkeypatch.setattr(static_bundle, "load_config", lambda _config: {"items": [{}]})
    JobManager(f, origin="api")._chain_postprocess(
        "backfill-uk-materials", {"stored": 5})
    with f._open() as (cat, _rs, _ts):
        static_jobs = [j for j in cat.queued_jobs() if j["kind"] == "static-bundle"]
    assert len(static_jobs) == 1
    assert "UK materials" in static_jobs[0]["label"]


def test_rollup_chain_deferred_until_the_import_batch_drains(monkeypatch):
    """With the chain switched on: importing 11 zips must rebuild the citation counts +
    PageRank ONCE at the end, not after each zip. While any other trigger-kind job is
    still queued/running, a finished import defers the rollups; only the last one (empty
    pipeline) fires them."""
    monkeypatch.setenv(
        "RAGLEX_SCHEDULE", '{"postprocess-rollups": {"enabled": true}}')
    f = _facade()
    mgr = JobManager(f, origin="api")
    # one more import still queued → finishing this one must NOT enqueue the rollups yet
    with f._open() as (cat, _rs, _ts):
        cat.create_job("imp2", "import-caselaw-zip", "zip 2", {"zip_path": "/b.zip"},
                       origin="api", status="queued")
    mgr._chain_postprocess("import-caselaw-zip", {"imported": 5})
    with f._open() as (cat, _rs, _ts):
        assert "rebuild-citation-counts" not in {j["kind"] for j in cat.queued_jobs()}
    # the batch drains → the rollup chain now fires (once)
    with f._open() as (cat, _rs, _ts):
        cat.cancel_queued_job("imp2")
    mgr._chain_postprocess("import-caselaw-zip", {"imported": 5})
    with f._open() as (cat, _rs, _ts):
        assert "rebuild-citation-counts" in {j["kind"] for j in cat.queued_jobs()}


def test_no_net_work_skips_the_rollup_chain():
    f = _facade()
    mgr = JobManager(f, origin="api")
    mgr._chain_postprocess("import-caselaw-zip", {"imported": 0, "stored": 0})
    with f._open() as (cat, _rs, _ts):
        assert not [j for j in cat.queued_jobs() if j["kind"] == "rebuild-citation-counts"]


def test_job_status_exposes_resume_lineage_and_liveness():
    f = _facade()
    with f._open() as (cat, _rs, _ts):
        cat.create_job("try2", "rescan-citations", "scan", {"_resume_run_id": "root"},
                       root_job_id="root", resumed_from="try1",
                       resume_policy="checkpoint", attempt=2)
    row = JobManager(f).get("try2")
    assert row["resume"] == {
        "policy": "checkpoint", "root_job_id": "root", "resumed_from": "try1",
        "attempt": 2, "checkpoint": {},
    }
    assert row["process_alive"] is True


def test_job_status_distinguishes_live_quiet_worker_from_stopped_worker():
    from datetime import datetime, timedelta, timezone

    f = _facade()
    now = datetime.now(timezone.utc)
    old = (now - timedelta(minutes=10)).isoformat()
    live = now.isoformat()
    with f._open() as (cat, _rs, _ts):
        cat.create_job("quiet", "harvest-source", "quiet", {})
        cat.conn.execute(
            "UPDATE jobs SET heartbeat_at = ?, lease_heartbeat_at = ? WHERE job_id = ?",
            (old, live, "quiet"),
        )
        cat.create_job("stopped", "harvest-source", "stopped", {})
        cat.conn.execute(
            "UPDATE jobs SET heartbeat_at = ?, lease_heartbeat_at = ? WHERE job_id = ?",
            (old, old, "stopped"),
        )
        cat.conn.commit()
    quiet = JobManager(f).get("quiet")
    stopped = JobManager(f).get("stopped")
    assert quiet["waiting"] is True and quiet["stalled"] is False
    assert quiet["activity_state"] == "waiting" and quiet["process_alive"] is True
    assert stopped["stalled"] is True and stopped["waiting"] is False
    assert stopped["activity_state"] == "stopped" and stopped["process_alive"] is False


def test_harvest_restart_keeps_discovery_cursor_after_later_phases(monkeypatch):
    """The extract/resolve checkpoints carry the discovery offset forward, so an
    interruption AFTER discovery must still restore ``start_offset`` — otherwise the
    resumed job replays the whole upstream SRU walk from 0."""
    f = _facade()
    with f._open() as (cat, _rs, _ts):
        cat.create_job(
            "nl-old", "harvest-source", "NL backfill",
            {"source": "nl-rechtspraak", "backfill": True, "options": {}},
            origin="api", checkpoint={
                "phase": "resolve", "relation_id": 4_200_000, "through_id": 9_000_000,
                "source": "nl-rechtspraak", "resume_offset": 1_100_000,
            },
        )
        cat.finish_job("nl-old", "interrupted", {})
    started: dict = {}
    mgr = JobManager(f, origin="api")
    monkeypatch.setattr(mgr, "start",
                        lambda kind, label, params, **resume: started.update(params=params) or {"job_id": "n"})
    mgr.restart("nl-old")
    assert started["params"]["options"]["start_offset"] == 1_100_000
    # …and the committed relation cursor resumes the batched resolve mid-walk.
    assert started["params"]["postprocess_after_relation_id"] == 4_200_000


def test_resolve_sweep_restart_resumes_from_its_cursor(monkeypatch):
    f = _facade()
    mgr = JobManager(f, origin="api")
    started: dict = {}
    monkeypatch.setattr(mgr, "start",
                        lambda kind, label, params, **resume: started.update(kind=kind, params=params) or {"job_id": "n"})
    with f._open() as (cat, _rs, _ts):
        cat.create_job("rs1", "resolve-sweep", "nightly citation resolution", {},
                       origin="scheduler",
                       checkpoint={"phase": "resolve", "relation_id": 120_000})
        cat.finish_job("rs1", "interrupted", {})
    mgr.restart("rs1")
    assert started == {"kind": "resolve-sweep", "params": {"after_relation_id": 120_000}}


def test_finish_bulk_postprocess_restart_maps_phase_cursors(monkeypatch):
    f = _facade()
    mgr = JobManager(f, origin="api")
    started: dict = {}
    monkeypatch.setattr(mgr, "start",
                        lambda kind, label, params, **resume: started.update(kind=kind, params=params) or {"job_id": "n"})
    # interrupted mid-resolve → continue the relation-range walk from the cursor
    with f._open() as (cat, _rs, _ts):
        cat.create_job("pp1", "finish-bulk-postprocess", "finish fr-dila",
                       {"source": "fr-dila"}, origin="api",
                       checkpoint={"phase": "resolve", "relation_id": 250_000})
        cat.finish_job("pp1", "interrupted", {})
    mgr.restart("pp1")
    assert started["params"]["after_relation_id"] == 250_000
    # interrupted mid-tag → resolution is done; never redo it, continue tagging
    with f._open() as (cat, _rs, _ts):
        cat.create_job("pp2", "finish-bulk-postprocess", "finish fr-dila",
                       {"source": "fr-dila"}, origin="api",
                       checkpoint={"phase": "tag", "completed": 12_000, "last_id": "x"})
        cat.finish_job("pp2", "interrupted", {})
    mgr.restart("pp2")
    assert started["params"]["resolve"] is False
    assert started["params"]["tag_start"] == 12_000


def test_worker_flushes_final_progress_before_finishing():
    """The throttled heartbeat can be a second of events stale; the terminal write must
    carry the LAST progress or a completed phase displays frozen forever (the French
    import's 1,737,199/1,737,278)."""
    f = _facade()
    mgr = JobManager(f, origin="api")
    from raglex import jobs as jobs_mod

    def runner(facade, params, cb, cancel):
        for i in range(1, 4):
            cb(stage="extracting citations", done=i, total=3, item=f"doc/{i}")
        return {"ok": True}

    with f._open() as (cat, _rs, _ts):
        cat.create_job("flush2", "_test-final-flush", "flush", {})
    jobs_mod.RUNNERS["_test-final-flush"] = runner
    try:
        mgr._worker("flush2", "_test-final-flush", {})
    finally:
        del jobs_mod.RUNNERS["_test-final-flush"]
    row = mgr.get("flush2")
    assert row["status"] == "done"
    # subset: the worker also stamps stage_started_at/stage_done0 for stage-relative ETA
    assert {k: row["progress"].get(k) for k in ("stage", "done", "total", "item")} == {
        "stage": "extracting citations", "done": 3, "total": 3, "item": "doc/3"}


def test_finish_bulk_postprocess_resolves_and_tags_without_extraction():
    """The recovery job: pending edges whose targets exist flip to resolved in bounded
    ranges, tags apply, and no discovery/extraction runs (documents keep their stamps)."""
    from raglex.core.models import DocType, Record, RelationshipType, TypedRelation

    f = _facade()
    with f._open() as (cat, _rs, ts):
        for sid, cites in (("fr/a", "fr/b"), ("fr/b", None)):
            rels = []
            if cites:
                rels = [TypedRelation(relationship_type=RelationshipType.MENTIONS,
                                      raw_citation_string=cites, dst_id=None)]
            rec = Record(source="fr-dila", stable_id=sid, doc_type=DocType.JUDGMENT,
                         title=sid, text="corps du jugement", relations=rels)
            rec.ensure_payload_hash()
            text_path = str(ts.put(rec.payload_hash, rec.text))
            cat.upsert_document(rec, raw_path=None, text_path=text_path)
        # persist the candidate the resolver keys on (extraction normally does this)
        cat.conn.execute(
            "UPDATE relations SET candidate_id = 'fr/b', resolution_status = 'pending'")
        cat.conn.commit()

    events: list[dict] = []
    out = f.finish_bulk_postprocess(source="fr-dila",
                                    on_progress=lambda **p: events.append(p))
    assert out["resolved_edges"] == 1
    stages = {e.get("stage") for e in events}
    assert "resolving harvested citations" in stages
    with f._open() as (cat, _rs, _ts):
        row = cat.conn.execute(
            "SELECT dst_id, resolution_status FROM relations").fetchone()
        assert row["resolution_status"] == "resolved" and row["dst_id"] == "fr/b"
        # no extraction ran: the stamp is untouched
        assert cat.get_document("fr/a")["last_extracted_at"] is None


# -- the alert that would have caught the seventeen-day silence --------------

def test_drain_stall_alert_fires_when_every_reference_is_cooling_off():
    f = _facade()
    t = AlertThresholds(drain_window=3)
    for _ in range(3):
        _finished_job(f, "harvest-all", {"attempted": 0, "harvested": 0, "skipped_recent_fail": 5000})
    with f._open() as (cat, _rs, _ts):
        alerts = check_alerts(cat, t)
    codes = {a.code for a in alerts}
    assert "drain_all_cooling_off" in codes


def test_no_drain_alert_while_it_is_still_harvesting():
    f = _facade()
    t = AlertThresholds(drain_window=3)
    _finished_job(f, "harvest-all", {"attempted": 10, "harvested": 4})
    for _ in range(2):
        _finished_job(f, "harvest-all", {"attempted": 10, "harvested": 0})
    with f._open() as (cat, _rs, _ts):
        alerts = check_alerts(cat, t)
    assert not any(a.code.startswith("drain_") for a in alerts)


def test_drain_alert_waits_for_enough_history():
    f = _facade()
    t = AlertThresholds(drain_window=5)
    for _ in range(2):  # fewer runs than the window → not enough to judge
        _finished_job(f, "harvest-all", {"attempted": 0, "skipped_recent_fail": 100})
    with f._open() as (cat, _rs, _ts):
        assert not any(a.code.startswith("drain_") for a in check_alerts(cat, t))


def test_eta_is_stage_relative():
    """A job that spent hours in earlier phases must not show a days-long ETA for a
    small phase that just began: rate divides the counter progress made WITHIN the
    stage by the stage's own elapsed time."""
    from datetime import datetime, timedelta, timezone

    f = _facade()
    started = (datetime.now(timezone.utc) - timedelta(hours=6)).isoformat()
    stage_started = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()
    with f._open() as (cat, _rs, _ts):
        cat.create_job("eta1", "rescan-citations", "scan", {})
        cat.conn.execute("UPDATE jobs SET started_at = ? WHERE job_id = 'eta1'", (started,))
        cat.conn.commit()
        cat.heartbeat_job("eta1", {
            "stage": "resolving harvested citations", "done": 101, "total": 400,
            # resumed counter: 100 were done before this stage/attempt began
            "stage_started_at": stage_started, "stage_done0": 100,
        }, [])
    row = JobManager(f).get("eta1")
    # 1 item in ~10s → ~0.1/s → ~2,990s for the remaining 299 — not days
    assert row["eta_s"] is not None and row["eta_s"] < 3600 * 2


def test_a_wedged_worker_is_reaped_even_though_its_process_is_alive():
    """The lease says "alive" while the worker is stuck; only progress says otherwise.

    reap_stalled_jobs catches a dead process by its lease going cold, and cannot catch
    this: the lease is refreshed by a pulse thread that keeps pulsing perfectly while the
    worker thread sits in a call that never returns. A committee harvest stopped on one
    document for fifteen minutes that way, twice, and every signal read "worker alive".
    """
    from raglex.jobs import _now_iso_offset

    f = _facade()
    with f._open() as (cat, _r, _t):
        cat.create_job("wedged", "harvest-source", "stuck", {}, origin="api")
        cat.create_job("busy", "harvest-source", "working", {}, origin="api")
        stale, fresh = _now_iso_offset(-3600), _now_iso_offset(0)
        # both processes alive; only "wedged" has stopped making progress
        cat.conn.execute(
            "UPDATE jobs SET status='running', heartbeat_at=?, lease_heartbeat_at=? "
            "WHERE job_id='wedged'", (stale, fresh))
        cat.conn.execute(
            "UPDATE jobs SET status='running', heartbeat_at=?, lease_heartbeat_at=? "
            "WHERE job_id='busy'", (fresh, fresh))
        cat.conn.commit()
        reaped = [r["job_id"] for r in cat.reap_wedged_jobs(_now_iso_offset(-1800))]
        assert reaped == ["wedged"]
        rows = {r["job_id"]: r["status"] for r in cat.conn.execute(
            "SELECT job_id, status FROM jobs").fetchall()}
    assert rows["wedged"] == "interrupted"   # frees the slot, and can be resumed
    assert rows["busy"] == "running"         # a job doing work is left alone


def test_returned_source_errors_are_not_successful_jobs(monkeypatch):
    from raglex import jobs as module
    f = _facade();mgr=JobManager(f, origin='api');mgr.yield_s=0
    for index, result in enumerate([{'error':'unexpected start_offset'}, {'errors':2,'stored':10},
                                     {'harvest':{'errors':1}}, {'not_found':2,'stored':10},
                                     {'retry_later':2,'harvested':10}]):
        jid=f'returned-error-{index}'
        with f._open() as (cat,_,_):cat.create_job(jid,'_test-returned-error','test',{})
        monkeypatch.setitem(module.RUNNERS,'_test-returned-error',lambda *a,r=result:r)
        mgr._worker(jid,'_test-returned-error',{})
        job=mgr.get(jid)
        assert job['status']==('done' if index==3 else 'error')
        assert job['result']==result


def test_pruning_preserves_latest_backfill_stop_and_queued_work():
    f = _facade()
    with f._open() as (cat, _, __):
        cat.create_job("backfill", "build-document-search", "build", {},
                       checkpoint={"source": "uk-caselaw", "after_stable_id": "example"})
        cat.finish_job("backfill", "error", {"error": "Source changed behind cursor"})
        cat.create_job("queued", "build-fts", "queued", {}, status="queued")
        for i in range(3):
            job_id = f"watch-{i}"
            cat.create_job(job_id, "run-watch", "watch", {})
            cat.finish_job(job_id, "done", {})
        cat.prune_jobs(keep=1)
        assert cat.get_job("backfill")["status"] == "error"
        assert "uk-caselaw" in cat.get_job("backfill")["checkpoint_json"]
        assert cat.get_job("queued")["status"] == "queued"
        assert cat.get_job("watch-0") is None


def test_resume_cap_is_actionable_after_scheduler_restart(monkeypatch, caplog):
    from raglex import jobs
    f = _facade()
    monkeypatch.setattr(jobs, "MAX_RESUME_ATTEMPTS", 1)
    mgr = JobManager(f, origin="scheduler")
    with f._open() as (cat, _, __):
        cat.create_job("capped", "harvest-source", "test", {}, origin="scheduler")
    assert mgr.reap_orphans(auto_resume=True) == 1
    row = mgr.get("capped")
    assert row["needs_attention"] and row["resume"]["blocked"]
    assert "hit resume cap" in caplog.text


def test_pruning_preserves_weekly_cadence():
    f = _facade()
    with f._open() as (cat, _, __):
        for jid, kind in (("first", "rebuild-authority"), ("latest", "rebuild-authority"),
                          ("counts", "rebuild-citation-counts"), ("last", "run-watch")):
            cat.create_job(jid, kind, kind, {})
            cat.finish_job(jid, "done", {})
        cat.prune_jobs(keep=1)
        assert cat.get_job("latest") and cat.get_job("counts")
        assert not cat.get_job("first")
