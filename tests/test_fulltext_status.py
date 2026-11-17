from contextlib import contextmanager
import json

from raglex.config import Config
from raglex.facade import Facade
from raglex.storage import Catalogue
from raglex.fulltext.status import measure, progress, snapshot


def facade(tmp_path):
    return Facade(Config(data_dir=tmp_path, catalogue_path=tmp_path / "cat.sqlite",
                         raw_dir=tmp_path / "raw", text_dir=tmp_path / "text",
                         settings_path=tmp_path / "settings.json", embed_provider="local-hashing", embed_model=None))


def test_progress_keeps_newest_source_attempt_and_does_not_scan_corpus(tmp_path):
    f = facade(tmp_path)
    with f._open() as (cat, _, __):
        for jid, source, state, date, n in [("old", "fr-dila", "error", "2026-01-01", 5),
                                            ("new", "fr-dila", "running", "2026-02-01", 10),
                                            ("pending", "eu-cellar", "queued", "2026-02-01", 0)]:
            cat.conn.execute("INSERT INTO jobs(job_id,kind,label,params_json,status,started_at,progress_json) VALUES (?,?,?,?,?,?,?)",
                             (jid,"build-fts",source,json.dumps({"sources":[source]}),state,date,json.dumps({"done":n,"stage":"indexing"})))
        cat.conn.commit()
    result = progress(f)
    assert result["running"] == 1 and result["queued"] == 1 and result["error"] == 0
    assert result["current"][0]["examined"] == 10
    assert result["current"][0]["total"] is None


def test_measurement_cancellation_and_persisted_snapshot(tmp_path):
    f = facade(tmp_path)
    events = []
    assert measure(f, {}, lambda **e: events.append(e), lambda: True)["cancelled"]
    assert events[0]["stage"] == "measuring full-text coverage"
    result = measure(f, {}, lambda **e: events.append(e), lambda: False)
    assert result["rows"] == [] and result["measured_at"]
    with f._open() as (cat, _, __):
        cat.conn.execute("INSERT INTO jobs(job_id,kind,label,status,started_at,finished_at,result_json) VALUES (?,?,?,?,?,?,?)",
                         ("snapshot","measure-fts-coverage","measurement","done","2026-01-01","2026-01-02",json.dumps(result)))
        cat.conn.commit()
        assert snapshot(cat) == result


def test_universal_scope_passes_no_source_gate_to_builder(tmp_path, monkeypatch):
    f = facade(tmp_path)
    monkeypatch.setattr(f,"_freetext_selected",lambda:["*"])
    from raglex.fulltext import index
    calls = []
    monkeypatch.setattr(index,"build",lambda *args, **kwargs: calls.append(kwargs) or {"complete": True})
    assert f.build_freetext_index()["complete"]
    assert calls[0]["sources"] is None


def test_build_and_measure_jobs_cannot_duplicate_while_pending():
    from raglex.jobs import JobManager
    manager = object.__new__(JobManager)
    pool = [{"kind":"build-fts","job_id":"one","status":"queued", "params_json":'{"sources":["fr-dila"]}'}]
    assert manager._dedup_hit("build-fts", {"sources":["fr-dila"]}, pool)["job_id"] == "one"
    assert manager._dedup_hit("build-fts", {"sources":["eu-cellar"]}, pool) is None


def test_distinct_source_builds_wait_without_being_deduplicated():
    from raglex.jobs import JobManager
    manager = object.__new__(JobManager)
    pool = [{"kind":"build-fts","job_id":"one","status":"running", "params_json":'{"sources":["fr-dila"]}'}]
    params = {"sources":["eu-cellar"]}
    assert manager._dedup_hit("build-fts", params, pool) is None
    assert manager._blocked_by_running("build-fts", params, pool)
