"""Repair citation metadata without replacing the held opinion text."""
from __future__ import annotations

import json
import time

from .courtlistener import CITATION_METADATA_VERSION, CourtListenerAdapter
from ..core.errors import FetchError, RateLimitException

def repair(facade, *, on_progress=None, cancel_check=None, limit=None):
    if limit is not None and (not isinstance(limit, int) or limit < 1):
        raise ValueError("limit must be a positive number of cases")
    adapter = CourtListenerAdapter()
    if not adapter.configured:
        return {"error": "CourtListener API token is unavailable"}
    updated = skipped = attempted = 0
    unresolved = []

    def request(call):
        # A concurrent harvest can fill the minute window. Wait for a short
        # reset without refetching the cluster if only its docket was throttled.
        for retry in range(3):
            try:
                return call()
            except RateLimitException as exc:
                delay = exc.retry_after
                if retry == 2 or not delay or delay > 90:
                    raise
                until = time.monotonic() + delay + 0.1
                while (remaining := until - time.monotonic()) > 0:
                    if cancel_check and cancel_check():
                        return None
                    time.sleep(min(remaining, 1))

    with facade._open() as (cat, _, __):
        rows = cat.conn.execute(
            "SELECT stable_id, payload_hash, meta_json FROM documents "
            "WHERE source='us-caselaw' ORDER BY stable_id"
        ).fetchall()
        for row in rows:
            sid = row["stable_id"]
            if cancel_check and cancel_check():
                return {"cancelled": True, "updated": updated, "skipped": skipped}
            meta = json.loads(row["meta_json"] or "{}")
            if meta.get("courtlistener_metadata_version") == CITATION_METADATA_VERSION:
                skipped += 1
                continue
            if limit is not None and attempted >= limit:
                return {"updated": updated, "skipped": skipped, "complete": False,
                        "unresolved": unresolved, "limit_reached": True}
            attempted += 1
            if on_progress:
                on_progress(stage="repairing CourtListener citation metadata",
                            item=sid, done=updated + skipped, total=len(rows))
            cluster_id = str(meta.get("cluster_id") or "")
            if not cluster_id.isdigit():
                unresolved.append({"id": sid, "reason": "missing CourtListener cluster ID"})
                continue
            try:
                cluster = request(lambda: adapter._get(f"{adapter.base_url}/clusters/{cluster_id}/", {
                    "fields": "id,docket,case_name_full,citations,precedential_status",
                }))
                if cluster is None:
                    return {"cancelled": True, "updated": updated, "skipped": skipped}
                if str(cluster.get("id")) != cluster_id:
                    unresolved.append({"id": sid, "reason": "cluster identity changed"})
                    continue
                metadata = request(lambda: adapter.case_citation_metadata(cluster, strict=True))
                if metadata is None:
                    return {"cancelled": True, "updated": updated, "skipped": skipped}
            except RateLimitException as exc:
                return {"updated": updated, "skipped": skipped, "complete": False,
                        "error": "CourtListener quota reached. Restart to continue.",
                        "retry_after": exc.retry_after, "unresolved": unresolved}
            except FetchError as exc:
                unresolved.append({"id": sid, "reason": str(exc)})
                continue
            if not metadata.get("court_code"):
                unresolved.append({"id": sid, "reason": "CourtListener returned no court"})
                continue
            # Recheck the version under a lock. A concurrent reharvest may replace
            # this cluster, and a curator's court must not be overwritten.
            with cat._atomic():
                lock = " FOR UPDATE" if cat.backend == "postgres" else ""
                current = cat.conn.execute(
                    "SELECT payload_hash, court, meta_json FROM documents WHERE stable_id=?" + lock, [sid]
                ).fetchone()
                if not current or current["payload_hash"] != row["payload_hash"]:
                    unresolved.append({"id": sid, "reason": "document changed during repair"})
                    continue
                current_meta = json.loads(current["meta_json"] or "{}")
                if str(current_meta.get("cluster_id") or "") != cluster_id:
                    unresolved.append({"id": sid, "reason": "cluster changed during repair"})
                    continue
                if current["court"] and current["court"] != metadata["court_code"]:
                    unresolved.append({"id": sid, "reason": "held court differs from provider"})
                    continue
                cat.update_document_fields(sid, {"court": metadata["court_code"]}, curate=False, commit=False)
                cat.set_document_meta(
                    sid, {**current_meta, **metadata, "courtlistener_metadata_version": CITATION_METADATA_VERSION},
                    commit=False,
                )
                updated += 1
    if updated:
        facade._invalidate_caches()
    return {"updated": updated, "skipped": skipped, "unresolved": unresolved, "complete": not unresolved,
            **({"error": "Some CourtListener records still need metadata"} if unresolved else {})}
