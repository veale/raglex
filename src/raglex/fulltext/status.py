"""Persist expensive coverage measurements as jobs; read progress without a corpus scan."""
from datetime import datetime, timezone
import json


def measure(facade, params, progress, cancel):
    progress(stage="measuring full-text coverage", done=0)
    if cancel():
        return {"cancelled": True}
    with facade._open() as (cat, _, __):
        with cat._maintenance_timeout():
            rows = cat.fts_coverage()
    progress(stage="measuring full-text coverage", done=len(rows), total=len(rows))
    return {"rows": rows, "measured_at": datetime.now(timezone.utc).isoformat()}


def snapshot(cat):
    row = cat.conn.execute(
        "SELECT result_json FROM jobs WHERE kind='measure-fts-coverage' AND status='done' "
        "ORDER BY finished_at DESC LIMIT 1").fetchone()
    return json.loads(row["result_json"]) if row and row["result_json"] else {}


def progress(facade):
    with facade._open() as (cat, _, __):
        rows = cat.conn.execute(
            "SELECT job_id,status,params_json,progress_json,result_json,kind FROM jobs "
            "WHERE kind IN ('build-fts','queue-fulltext','measure-fts-coverage') "
            "ORDER BY started_at DESC").fetchall()
    latest = {}
    measuring = False
    for row in rows:
        if row["kind"] == "measure-fts-coverage":
            measuring |= row["status"] in {"queued", "running"}
            continue
        params = json.loads(row["params_json"] or "{}")
        key = tuple(sorted(params.get("sources") or ["*"]))
        if row["kind"] != "build-fts" or key in latest:
            continue
        counters = json.loads(row["progress_json"] or "{}")
        result = json.loads(row["result_json"] or "{}")
        latest[key] = {"job_id": row["job_id"], "status": row["status"],
                       "sources": list(key), "stage": counters.get("stage"),
                       "examined": counters.get("done", 0), "total": counters.get("total"),
                       "indexed": result.get("indexed"), "item": counters.get("item")}
    counts = {state: sum(r["status"] == state for r in latest.values())
              for state in ("running", "queued", "done", "error", "cancelled", "interrupted")}
    return {**counts, "measuring": measuring,
            "current": [r for r in latest.values() if r["status"] == "running"],
            "sources_checked": len(latest)}
