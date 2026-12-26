"""Publish completed Myriad shards using RagLex's live projection locks."""
from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
import threading
import time

from .build_documents import _ELIGIBLE
from .document import VERSION
from .hpc_pilot import _COLUMNS, _check_file, _environment, _json, _progress
from ..core.text import fix_cp1252_c1, scrub_surrogates
from ..storage.textstore import TextStore, segment_digest

_INPUT_COLUMNS = "doc_id,payload_hash,title,body_hash,segment_hash,headings"
log = logging.getLogger(__name__)

_PUBLISH_COLUMNS = _COLUMNS.removesuffix(",indexed_at")
_UPDATE = ",".join(f"{column}=EXCLUDED.{column}" for column in _COLUMNS.split(",")[1:])


def estimate_remaining(_facade, _params, on_progress, cancel_check):
    """Estimate gaps including documents absent from the document-search table."""
    import psycopg
    from psycopg.rows import dict_row

    with psycopg.connect(os.environ["RAGLEX_PILOT_SOURCE_DSN"], autocommit=True, row_factory=dict_row,
                         options="-c default_transaction_read_only=on -c statement_timeout=180000"
                                 " -c application_name=raglex-search-inventory") as db:
        samples = []
        rate = 0.12
        for index, seed in enumerate((82703, 60489, 25461)):
            if cancel_check():
                return {"samples": samples}
            _progress(on_progress, "sampling outstanding search work", str(seed), index, 3)
            samples.append(db.execute(
                "WITH sample AS MATERIALIZED (SELECT stable_id,source,payload_hash FROM documents "
                "TABLESAMPLE SYSTEM (%s) REPEATABLE (%s) WHERE has_text=1 AND search_excluded=0) "
                "SELECT source,count(*) AS eligible,count(*) FILTER (WHERE x.version IS DISTINCT FROM %s "
                "OR x.payload_hash IS DISTINCT FROM d.payload_hash OR coalesce(x.body_hash,'')='') AS outstanding, "
                "count(*) FILTER (WHERE x.doc_id IS NULL) AS missing_index_row "
                "FROM sample d LEFT JOIN LATERAL (SELECT doc_id,version,payload_hash,body_hash "
                "FROM doc_search_index WHERE doc_id=d.stable_id OFFSET 0) x ON true "
                "WHERE x.doc_id IS NOT NULL OR EXISTS (SELECT 1 FROM doc_fts WHERE doc_id=d.stable_id) "
                "GROUP BY source ORDER BY source", (rate, seed, VERSION),
            ).fetchall())
        return {"table_sample_percent": rate, "samples": samples}


def _inputs(path):
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        for line in stream:
            row = json.loads(line)
            body = row["body"]
            normalized = fix_cp1252_c1(scrub_surrogates(body, join_pairs=False))
            yield (row["stable_id"], row["payload_hash"], row["title"],
                   hashlib.sha256(normalized.encode()).hexdigest(), row["segment_digest"],
                   json.dumps(row["headings"])), row["body_digest"]


def _publish_shard(db, textstore, directory, shard, number, cancel_check, *, gin_pending_mib=16):
    filename = f"shard-{number:04d}.json"
    rows_path = directory / "myriad" / f"rows-{number:04d}.csv.gz"
    output = json.loads((directory / "myriad" / filename).read_text())
    if (output["file"] != rows_path.name or output["input_sha256"] != shard["sha256"]
            or output["rows"] != shard["rows"]):
        raise ValueError(f"Returned manifest differs from export for {filename}")
    input_path = directory / shard["file"]
    _check_file(input_path, shard)
    _check_file(rows_path, output)
    inputs = list(_inputs(input_path))
    expected = {row[0]: raw_digest for row, raw_digest in inputs}

    with db.transaction():
        db.execute("SET LOCAL lock_timeout='3s'")
        db.execute("SET LOCAL statement_timeout='600s'")
        # Keep small transactions from repeatedly flushing the large live GIN
        # indexes. This applies only to the publishing transaction.
        db.execute("SELECT set_config('gin_pending_list_limit',%s,true)", (f"{gin_pending_mib}MB",))
        db.execute("CREATE TEMP TABLE relay_inputs(doc_id text PRIMARY KEY,payload_hash text,"
                   "title text,body_hash text,segment_hash text,headings text) ON COMMIT DROP")
        db.execute("CREATE TEMP TABLE relay_rows (LIKE doc_search_index) ON COMMIT DROP")
        with db.cursor().copy(f"COPY relay_inputs ({_INPUT_COLUMNS}) FROM STDIN") as copy:
            for record, _ in inputs:
                copy.write_row(record)
        digest = hashlib.sha256()
        with gzip.open(rows_path, "rb") as stream:
            with db.cursor().copy(f"COPY relay_rows ({_COLUMNS}) FROM STDIN WITH (FORMAT CSV)") as copy:
                while chunk := stream.read(1024 * 1024):
                    digest.update(chunk)
                    copy.write(chunk)
        if digest.hexdigest() != output["row_sha256"]:
            raise ValueError(f"Returned row checksum differs for {filename}")
        stats = db.execute(
            "SELECT count(*) AS n,count(DISTINCT r.doc_id) AS unique_ids,"
            "count(*) FILTER (WHERE i.doc_id IS NOT NULL AND i.payload_hash=r.payload_hash "
            "AND i.body_hash=r.body_hash AND i.headings=r.headings_json "
            "AND r.version=%s) AS bound FROM relay_rows r LEFT JOIN relay_inputs i USING(doc_id)",
            (VERSION,),
        ).fetchone()
        if any(stats[key] != shard["rows"] for key in ("n", "unique_ids", "bound")):
            raise ValueError(f"Compiled rows do not match their input identities for {filename}")

        # Match the production writer's document -> index -> projection lock order.
        # A placeholder supplies the index lock for a new document during reparses.
        candidates = db.execute(
            "SELECT i.doc_id,i.payload_hash,i.body_hash,i.segment_hash FROM relay_inputs i "
            "JOIN documents d ON d.stable_id=i.doc_id "
            "WHERE d.payload_hash=i.payload_hash AND d.title IS NOT DISTINCT FROM i.title "
            f"AND d.source=%s AND ({_ELIGIBLE}) "
            "AND NOT EXISTS (SELECT 1 FROM doc_search_index x WHERE x.doc_id=i.doc_id "
            "AND x.payload_hash=i.payload_hash AND x.version=%s AND x.body_hash<>'') "
            "ORDER BY d.stable_id FOR UPDATE OF d",
            (shard["source"], VERSION),
        ).fetchall()
        ids = [record["doc_id"] for record in candidates]
        created = db.execute(
            "INSERT INTO doc_search_index (doc_id,payload_hash,version,body_terms,heading_terms,"
            "body_keys,heading_keys,headings_json,indexed_at) "
            "SELECT doc_id,payload_hash,0,''::tsvector,''::tsvector,ARRAY[]::bigint[],"
            "ARRAY[]::bigint[],'[]','' FROM relay_inputs WHERE doc_id=ANY(%s) ORDER BY doc_id "
            "ON CONFLICT(doc_id) DO NOTHING RETURNING doc_id", (ids,),
        ).fetchall()
        db.execute("SELECT doc_id FROM doc_search_index WHERE doc_id=ANY(%s) ORDER BY doc_id FOR UPDATE",
                   (ids,)).fetchall()
        payloads = sorted({row["payload_hash"] for row in candidates})
        db.execute("INSERT INTO doc_search_projections(payload_hash) "
                   "SELECT unnest(%s::text[]) ORDER BY 1 ON CONFLICT DO NOTHING", (payloads,))
        projections = {row["payload_hash"]: row for row in db.execute(
            "SELECT * FROM doc_search_projections WHERE payload_hash=ANY(%s) "
            "ORDER BY payload_hash FOR SHARE", (payloads,))}
        verified = []
        for record in candidates:
            if cancel_check():
                raise InterruptedError("Search import cancelled")
            sid, payload = record["doc_id"], record["payload_hash"]
            projection = projections[payload]
            if (projection["body_hash"] and projection["body_hash"] != record["body_hash"]
                    or projection["segment_hash"] and projection["segment_hash"] != record["segment_hash"]):
                continue
            try:
                body = textstore.get(payload, preserve_newlines=True)
                segments = textstore.get_segments(payload)
            except (OSError, UnicodeError):
                continue
            if (hashlib.sha256(body.encode()).hexdigest() == expected[sid]
                    and segment_digest(segments) == record["segment_hash"]):
                verified.append(sid)
        verified_set = set(verified)
        db.execute("DELETE FROM doc_search_index WHERE doc_id=ANY(%s) AND version=0",
                   ([row["doc_id"] for row in created if row["doc_id"] not in verified_set],))
        published_ids = db.execute(
            f"INSERT INTO doc_search_index ({_COLUMNS}) "
            f"SELECT {_PUBLISH_COLUMNS},now()::text FROM relay_rows WHERE doc_id=ANY(%s) ORDER BY doc_id "
            f"ON CONFLICT(doc_id) DO UPDATE SET {_UPDATE} "
            "WHERE doc_search_index.version<>%s OR doc_search_index.payload_hash<>EXCLUDED.payload_hash "
            "OR doc_search_index.body_hash='' RETURNING doc_id", (verified, VERSION),
        ).fetchall()
        published = len(published_ids)
        # Only replaced rows lose their previous local overflow fragments.
        if published_ids:
            db.execute("DELETE FROM doc_search_term_parts WHERE doc_id=ANY(%s)",
                       ([row["doc_id"] for row in published_ids],))
        db.execute("DELETE FROM doc_search_build_failures f USING doc_search_index x "
                   "WHERE f.doc_id=x.doc_id AND f.doc_id=ANY(%s) AND x.version=%s", (verified, VERSION))
    return {"rows": shard["rows"], "published": published, "skipped": shard["rows"] - published,
            "changed_or_unreadable": len(candidates) - len(verified),
            "input_sha256": shard["sha256"]}


def _clean_index(db, name):
    from psycopg.rows import tuple_row

    with db.cursor(row_factory=tuple_row) as cursor:
        cursor.execute("SELECT gin_clean_pending_list(%s::regclass)", (name,))
        return cursor.fetchone()[0]


def _clean_body_keys(db):
    from .upkeep import BODY_KEYS
    return _clean_index(db, BODY_KEYS)


def _clean_document_indexes(db, cancel_check):
    from .upkeep import GIN_INDEXES
    pages = 0
    for name in GIN_INDEXES:
        if cancel_check():
            break
        pages += _clean_index(db, name)
    return pages


#: a key no word pair hashes to, so a scan for it reads the pending list and returns nothing
_ABSENT_KEY = -(2 ** 63)
_WARM_EVERY_SECONDS = 30
_WARM_OPTIONS = ("-c application_name=raglex-pending-warm -c statement_timeout=170000 "
                 "-c enable_seqscan=off -c max_parallel_workers_per_gather=0")


def _keep_pending_cached(dsn, stop):
    """Re-read the word-pair index's pending list while it is being merged.

    Every phrase search reads the whole list, and the merge's own random reads push it
    out of cache: on 2026-12-25 one lookup in it took 101 s from disk and 0.4 s cached,
    so searches ran into their statement timeout for as long as the merge lasted."""
    import psycopg

    try:
        with psycopg.connect(dsn, autocommit=True, options=_WARM_OPTIONS) as db:
            while not stop.is_set():
                try:
                    db.execute("SELECT count(*) FROM doc_search_index "
                               "WHERE body_keys @> %s::bigint[]", [[_ABSENT_KEY]])
                except psycopg.errors.QueryCanceled:
                    pass  # a cold read can outlast the timeout; what it read stays cached
                stop.wait(_WARM_EVERY_SECONDS)
    except psycopg.Error:
        log.warning("could not keep the phrase index pending list cached", exc_info=True)


def merge_phrase_index(facade, on_progress, cancel_check, *, analyze_min_pages=0,
                       include_terms_and_headings=False):
    """Drain the existing GIN pending list without rebuilding document keys.

    Planner statistics barely move on a small merge and analysing the key arrays reads
    hundreds of megabytes, so callers that merge often set ``analyze_min_pages``."""
    from ..storage._postgres import is_postgres_dsn

    dsn = str(facade.config.catalogue_path)
    if not is_postgres_dsn(dsn):
        return {"error": "Merging document phrase keys requires PostgreSQL"}
    result = {"gin_pages_cleaned": 0}
    if cancel_check():
        return result
    import psycopg

    with (
        psycopg.connect(dsn, autocommit=True,
                        # Delete pending pages in smaller batches so a stop during
                        # a backlog merge loses less progress.
                        options="-c application_name=raglex-phrase-index-merge "
                                "-c maintenance_work_mem=256MB -c statement_timeout=0") as db,
        ThreadPoolExecutor(max_workers=1) as worker,
    ):
        def run(stage, operation, watch=None, *, index="doc_search_body_keys_idx"):
            _progress(on_progress, stage, index, 0, None)
            future = worker.submit(operation, db)
            reported = time.monotonic()
            while True:
                try:
                    return future.result(timeout=2)
                except TimeoutError:
                    if future.done():
                        return future.result()
                    if cancel_check():
                        db.cancel()
                    elif watch and time.monotonic() - reported >= 10:
                        reported = time.monotonic()
                        watch(stage)
                except psycopg.errors.QueryCanceled:
                    if not cancel_check():
                        raise
                    return None

        from .upkeep import pending_pages_on

        with psycopg.connect(dsn, autocommit=True) as observer:
            waiting = pending_pages_on(observer)

            def report(stage):
                left = pending_pages_on(observer)
                if waiting and left is not None:
                    _progress(on_progress, stage, f"{left * 8 // 1024:,} MB left to merge",
                              max(0, waiting - left), waiting)

            stop = threading.Event()
            warmer = threading.Thread(target=_keep_pending_cached, args=(dsn, stop), daemon=True)
            warmer.start()
            try:
                pages = run("merging pending document phrase keys", _clean_body_keys, report)
            finally:
                stop.set()
                warmer.join(timeout=5)  # a scan still in flight ends on its own
        if pages is None:
            return result
        result["gin_pages_cleaned"] = pages
        if include_terms_and_headings:
            from .upkeep import BODY_KEYS, OTHER_GIN_INDEXES
            from ..interactive import throttle_for_interactive

            result["cleaned_by_index"] = {BODY_KEYS: pages}
            for name in OTHER_GIN_INDEXES:
                throttle_for_interactive(cancel_check=cancel_check)
                if cancel_check():
                    return result
                cleaned = run("merging document search index",
                              lambda conn, idx=name: _clean_index(conn, idx), index=name)
                if cleaned is None:
                    return result
                result["cleaned_by_index"][name] = cleaned
                result["gin_pages_cleaned"] += cleaned
        if pages < analyze_min_pages:
            result["complete"] = True
        elif not cancel_check():
            stats = run("analyzing document phrase keys",
                        lambda conn: conn.execute("ANALYZE doc_search_index (body_keys)"))
            if stats is not None:
                result["complete"] = True
    return result


def publish(_facade, params, on_progress, cancel_check):
    import psycopg
    from psycopg.rows import dict_row

    directory = Path(params["directory"])
    manifest = json.loads((directory / "input.json").read_text())
    if not manifest.get("outstanding"):
        raise ValueError("Publishing requires an outstanding-work manifest")
    textstore = TextStore(os.environ["RAGLEX_PILOT_TEXT_DIR"])
    markers = directory / "published"
    markers.mkdir(exist_ok=True)
    pending = dict(enumerate(manifest["shards"], 1))
    result = {"shards": 0, "published": 0, "skipped": 0}
    imported_now = 0
    gin_pending_mib = params.get("gin_pending_mib", 16)
    if not 4 <= gin_pending_mib <= 64:
        raise ValueError("The session GIN pending list limit must be between 4 and 64 MiB")
    dsn = os.environ["RAGLEX_PILOT_SOURCE_DSN"]
    deadline = time.monotonic() + params.get("wait_seconds", 0)
    cleaner_connection = (psycopg.connect(dsn, autocommit=True,
                                           options="-c application_name=raglex-myriad-gin-cleanup "
                                           "-c statement_timeout=600000")
                          if params.get("background_gin_cleanup") else nullcontext())
    with (
        cleaner_connection as cleaner,
        ThreadPoolExecutor(max_workers=1) as maintenance,
        psycopg.connect(dsn, autocommit=True, row_factory=dict_row,
                        options="-c application_name=raglex-myriad-publisher") as db,
    ):
        if _environment(db) != manifest["environment"]:
            raise ValueError("Publication database differs from the export environment")
        cleanup = None
        last_cleanup = -20

        def cancelled():
            if not cancel_check():
                return False
            if cleanup is not None and not cleanup.done():
                cleaner.cancel()
            return True

        def record_cleanup():
            try:
                pages = cleanup.result(timeout=3)
            except psycopg.Error:
                result["gin_cleanup_failures"] = result.get("gin_cleanup_failures", 0) + 1
            else:
                result["gin_pages_cleaned"] = result.get("gin_pages_cleaned", 0) + pages

        def schedule_cleanup():
            nonlocal cleanup, last_cleanup
            if (cleaner is None or imported_now - last_cleanup < 20
                    or cleanup is not None and not cleanup.done()):
                return
            if cleanup is not None:
                record_cleanup()
            cleanup = maintenance.submit(_clean_document_indexes, cleaner, cancel_check)
            last_cleanup = imported_now

        while pending:
            if cancelled():
                return result
            advanced = False
            for number, shard in list(pending.items()):
                if cancelled():
                    return result
                name = f"shard-{number:04d}.json"
                marker = markers / name
                if marker.exists():
                    outcome = json.loads(marker.read_text())
                    if (outcome["input_sha256"] != shard["sha256"] or outcome["rows"] != shard["rows"]):
                        raise ValueError(f"Publication checkpoint differs from source manifest: {name}")
                elif ((directory / "myriad" / name).exists()
                      and (directory / "myriad" / f"rows-{number:04d}.csv.gz").exists()):
                    schedule_cleanup()
                    _progress(on_progress, "publishing compiled search rows", name, result["shards"],
                              len(manifest["shards"]))
                    for attempt in range(4):
                        try:
                            outcome = _publish_shard(db, textstore, directory, shard, number, cancelled,
                                                     gin_pending_mib=gin_pending_mib)
                            break
                        except (psycopg.errors.DeadlockDetected, psycopg.errors.LockNotAvailable,
                                psycopg.errors.SerializationFailure):
                            if attempt == 3 or cancelled():
                                raise
                            time.sleep(attempt + 1)
                        except psycopg.errors.QueryCanceled as exc:
                            if (attempt == 3 or cancelled()
                                    or "statement timeout" not in (exc.diag.message_primary or "")):
                                raise
                            _progress(on_progress, "retrying a timed-out publication", name,
                                      result["shards"], len(manifest["shards"]))
                    _json(marker, outcome)
                    imported_now += 1
                else:
                    continue
                for key in ("published", "skipped"):
                    result[key] += outcome[key]
                result["shards"] += 1
                del pending[number]
                advanced = True
                if params.get("limit_shards") == imported_now:
                    return {**result, "remaining": len(pending)}
            if not advanced and pending:
                if time.monotonic() >= deadline:
                    return {**result, "error": f"{len(pending)} Myriad shards are still missing"}
                _progress(on_progress, "waiting for returned shards", "", result["shards"], len(manifest["shards"]))
                time.sleep(3)
        if cleanup is not None:
            _progress(on_progress, "finishing background GIN cleanup", "document phrase keys",
                      result["shards"], len(manifest["shards"]))
            while not cancelled():
                try:
                    record_cleanup()
                    break
                except TimeoutError:
                    continue
    return result
