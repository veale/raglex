#!/usr/bin/env python3
"""Watch an existing document-search lineage and retry transient failures."""
from __future__ import annotations

import argparse
import json
import time

from raglex.config import Config
from raglex.facade import Facade
from raglex.jobs import JobManager

_TRANSIENT = ("statement timeout", "deadlock detected", "could not obtain lock",
              "connection is closed", "server closed the connection")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("seed_job")
    args = parser.parse_args()
    manager = JobManager(Facade(Config.from_env()), origin="search-backfill-watch")
    seed = manager.get(args.seed_job, tail=0)
    if seed.get("kind") != "build-document-search":
        parser.error("seed job must be a document-search backfill")
    root = seed["resume"]["root_job_id"]
    current = seed
    last_report = None
    failures_at_checkpoint = 0
    checkpoint = None
    while True:
        jobs = manager.list(limit=120)
        lineage = [job for job in jobs if job["resume"]["root_job_id"] == root]
        if lineage:
            latest = max(lineage, key=lambda job: job["resume"]["attempt"])
            current = manager.get(latest["id"], tail=0)
        state = current["status"]
        report = (current["id"], state)
        if report != last_report:
            print(json.dumps({"job_id": report[0], "status": state, "result": current.get("result"),
                              "checkpoint": current["resume"]["checkpoint"]}), flush=True)
            last_report = report

        if state in {"running", "queued"}:
            time.sleep(15)
            continue
        if state in {"done", "cancelled"}:
            return
        error = (current.get("result") or {}).get("error", "")
        if state != "error" or not any(reason in error.lower() for reason in _TRANSIENT):
            return
        if any(job["kind"] == "build-document-search" and job["status"] in {"running", "queued"}
               for job in jobs):
            time.sleep(30)
            continue
        latest_checkpoint = current["resume"]["checkpoint"]
        if checkpoint != latest_checkpoint:
            checkpoint = latest_checkpoint
            failures_at_checkpoint = 0
        if failures_at_checkpoint == 3:
            print(json.dumps({"status": "blocked", "job_id": current["id"], "error": error,
                              "checkpoint": checkpoint}), flush=True)
            return
        time.sleep(30 * (failures_at_checkpoint + 1))
        # The service may have restored the lineage while this retry was waiting.
        if any(job["kind"] == "build-document-search" and job["status"] in {"running", "queued"}
               for job in manager.list(limit=120)):
            continue
        failures_at_checkpoint += 1
        restarted = manager.restart(current["id"])
        if not restarted.get("job_id"):
            raise RuntimeError(f"Would not restart {current['id']}: {restarted}")
        current = manager.get(restarted["job_id"], tail=0)


if __name__ == "__main__":
    main()
