"""Read-only export and disposable PostgreSQL benchmark for the Myriad search pilot."""
from __future__ import annotations

import argparse
import gzip
import hashlib
from itertools import batched as chunks
import json
import os
import re
from pathlib import Path
import time
from types import SimpleNamespace
import unicodedata
from uuid import uuid4

from . import storage
from .document import VERSION
from ..storage.textstore import TextStore, segment_digest

_COLUMNS = ("doc_id,payload_hash,body_hash,version,body_terms,heading_terms,"
            "body_keys,heading_keys,headings_json,indexed_at")
# The worker needs the index rows only. The importer and serial baseline
# both pay for maintaining the production indexes as they insert.
_HEAP_DDL = "\n".join(line for line in storage.DDL.splitlines()
                      if not line.startswith("CREATE INDEX "))


def _checksum(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _json(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _file_record(path, count):
    return {"file": path.name, "rows": count, "bytes": path.stat().st_size, "sha256": _checksum(path)}


def _check_file(path, expected):
    if path.stat().st_size != expected["bytes"] or _checksum(path) != expected["sha256"]:
        raise ValueError(f"Checksum mismatch for {path.name}")


def _environment(db):
    return {
        **db.execute(
            "SELECT current_setting('server_version_num') AS postgres, "
            "pg_encoding_to_char(encoding) AS encoding, datcollate AS collate, "
            "datctype AS ctype, datlocprovider AS locale_provider, "
            "pg_database_collation_actual_version(oid) AS collation_version "
            "FROM pg_database WHERE datname=current_database()"
        ).fetchone(),
        "unicode": unicodedata.unidata_version,
        "index_version": VERSION,
    }


def _progress(callback, stage, item, done=0, total=None):
    if callback:
        fields = {} if total is None else {"total": total}
        callback(stage=stage, item=item, done=done, **fields)


def export(_facade, params, on_progress, cancel_check):
    """Export a bounded sample from the live catalogue using a read-only session."""
    import psycopg
    from psycopg.rows import dict_row

    directory = Path(params["directory"])
    directory.mkdir(parents=True, exist_ok=True)
    sources = params["sources"]
    outstanding = bool(params.get("outstanding"))
    shard_size = params.get("shard_size", 250)
    doc_types = params.get("doc_types", ["judgment"])
    if not doc_types or not set(doc_types) <= {"judgment", "decision", "opinion"}:
        raise ValueError("Select published court records by their stored document types")
    if not 1 <= shard_size <= 250:
        raise ValueError("Shard size must be between 1 and 250")
    if not sources or not all(0 < count <= 50_000 for count in sources.values()):
        raise ValueError("A bounded positive sample per source is required")
    cursors = params.get("after", {})
    destination = directory / "input.json"
    if destination.exists():
        result = json.loads(destination.read_text())
        if (result.get("requested", result["counts"]) != sources or result.get("after", {}) != cursors
                or result.get("outstanding", False) != outstanding
                or result.get("doc_types", ["judgment"]) != doc_types
                or result.get("shard_size", 250) != shard_size):
            raise ValueError("The completed export belongs to a different sample")
        for shard in result["shards"]:
            _check_file(directory / shard["file"], shard)
        return result
    ts = TextStore(os.environ["RAGLEX_PILOT_TEXT_DIR"])
    started = time.monotonic()
    result = {"shards": [], "unreadable": [], "counts": dict.fromkeys(sources, 0), "after": cursors,
              "requested": sources, "outstanding": outstanding, "shard_size": shard_size,
              "scanned_through": {}, "exhausted": [], "doc_types": doc_types}
    from .build_documents import _CURRENT, _ELIGIBLE

    with psycopg.connect(os.environ["RAGLEX_PILOT_SOURCE_DSN"], row_factory=dict_row,
                         autocommit=True,
                         options="-c default_transaction_read_only=on -c statement_timeout=30000") as db:
        result["environment"] = _environment(db)
        for source, requested in sources.items():
            after = cursors.get(source, "")
            while result["counts"][source] < requested:
                if cancel_check():
                    return {"cancelled": True}
                _progress(on_progress, "selecting public court records", source,
                          result["counts"][source], requested)
                # Materialize the next bounded keyset page before probing the full-text
                # and document-search indexes. An already-indexed prefix can be huge.
                eligibility = (f"({_ELIGIBLE}) AND NOT ({_CURRENT.replace('?', '%s')})"
                               if outstanding else "true")
                rows = db.execute(
                    "WITH page AS MATERIALIZED (SELECT stable_id,payload_hash,title,has_text,search_excluded "
                    "FROM documents WHERE source=%s AND stable_id>%s AND doc_type=ANY(%s) "
                    "AND search_excluded=0 AND has_text=1 AND payload_hash IS NOT NULL "
                    "AND landing_url LIKE 'https://%%' ORDER BY stable_id LIMIT %s) "
                    f"SELECT stable_id,payload_hash,title,({eligibility}) AS eligible "
                    "FROM page d ORDER BY stable_id",
                    (source, after, doc_types, shard_size, VERSION)
                    if outstanding else (source, after, doc_types, shard_size),
                ).fetchall()
                if not rows:
                    result["exhausted"].append(source)
                    break
                records, byte_count = [], 0
                for row in rows:
                    if cancel_check():
                        return {"cancelled": True}
                    after = row["stable_id"]
                    if not row.pop("eligible"):
                        continue
                    if len(records) % 16 == 0:
                        _progress(on_progress, "packing public court text", after, len(records))
                    payload = row["payload_hash"]
                    try:
                        body = ts.get(payload, preserve_newlines=True)
                    except OSError:
                        result["unreadable"].append(after)
                        continue
                    segments = ts.get_segments(payload)
                    title = row["title"]
                    headings = [(title or after, 0)]
                    headings.extend((segment.label, segment.char_start) for segment in segments
                                    if segment.label and segment.label != title)
                    record = json.dumps({
                        **row, "source": source, "body": body, "headings": headings,
                        "body_digest": hashlib.sha256(body.encode()).hexdigest(),
                        "segment_digest": segment_digest(segments),
                    }, ensure_ascii=False).encode() + b"\n"
                    records.append(record)
                    byte_count += len(record)
                    result["counts"][source] += 1
                    if result["counts"][source] == requested or byte_count >= 48 * 1024**2:
                        break
                if records:
                    path = directory / f"shard-{len(result['shards']) + 1:04d}.jsonl.gz"
                    temporary = path.with_suffix(".tmp")
                    with gzip.open(temporary, "wb", compresslevel=3) as stream:
                        stream.writelines(records)
                    temporary.replace(path)
                    result["shards"].append({**_file_record(path, len(records)),
                                             "source": source, "input_bytes": byte_count})
            result["scanned_through"][source] = after
    if result["counts"] != sources and not outstanding:
        return {"error": "A source could not provide its full pilot sample", **result}
    result["documents"] = sum(result["counts"].values())
    result["export_seconds"] = round(time.monotonic() - started, 3)
    _json(destination, result)
    return result


def _database(dsn):
    import psycopg
    from psycopg.rows import dict_row

    db = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
    if db.info.hostaddr or db.info.dbname != "raglex_pilot":
        db.close()
        raise ValueError("The benchmark requires a disposable local raglex_pilot database")
    return db


def _compiled_rows(db, source, output, *, batched, on_progress=None, cancel_check=None):
    """Use the production writer, with GIN maintenance deferred on batch workers."""
    from ..storage.catalogue import Catalogue
    from ..storage._postgres import PgConnShim

    if cancel_check is None:
        cancel_check = lambda: False
    cat = Catalogue.__new__(Catalogue)
    cat.backend, cat.conn = "postgres", PgConnShim(db)
    db.execute("CREATE TEMP TABLE documents(stable_id text PRIMARY KEY, payload_hash text)")
    # A dedicated database allows existing production table names to be used.
    db.execute(_HEAP_DDL if batched else storage.DDL)
    count = 0
    started = time.monotonic()
    with gzip.open(source, "rt", encoding="utf-8") as stream:
        for batch in chunks(stream, 32 if batched else 1):
            with db.transaction():
                for line in batch:
                    if cancel_check():
                        raise InterruptedError("Search pilot cancelled")
                    rec = json.loads(line)
                    sid, payload, body = rec["stable_id"], rec["payload_hash"], rec["body"]
                    _progress(on_progress, "compiling document search rows", sid, count)
                    if hashlib.sha256(body.encode()).hexdigest() != rec["body_digest"]:
                        raise ValueError(f"Body digest mismatch for {sid}")
                    db.execute("INSERT INTO documents VALUES (%s,%s)", (sid, payload))
                    if not storage.put(cat, sid, body, rec["headings"], expected_hash=payload,
                                       expected_segment_hash=rec["segment_digest"]):
                        raise ValueError(f"Index preparation did not publish {sid}")
                    count += 1
    compile_seconds = time.monotonic() - started
    # The current shard format carries one vector per stream. Publishing only
    # the parent row would silently lose part of the document's vocabulary.
    overflow = db.execute(
        "SELECT doc_id FROM doc_search_term_parts LIMIT 1").fetchone()
    if overflow:
        raise ValueError(f"Index {overflow['doc_id']} locally with build-document-search. "
                         "The pilot CSV cannot represent a multipart term vector.")
    # Timestamp is a publication property. Exclude it from the row parity check.
    cols = _COLUMNS.removesuffix(",indexed_at") + ",'pilot' AS indexed_at"
    temporary = output.with_suffix(".tmp")
    row_digest = hashlib.sha256()
    with gzip.open(temporary, "wb", compresslevel=3) as stream:
        with db.cursor().copy(f"COPY (SELECT {cols} FROM doc_search_index ORDER BY doc_id COLLATE \"C\") "
                              "TO STDOUT WITH (FORMAT CSV)") as copy:
            for data in copy:
                row_digest.update(data)
                stream.write(data)
    temporary.replace(output)
    db.execute("DROP TABLE doc_search_term_parts,doc_search_index,doc_search_sources,doc_search_projections,doc_search_build_failures,documents")
    return {**_file_record(output, count), "row_sha256": row_digest.hexdigest(),
            "compile_seconds": round(compile_seconds, 3),
            "elapsed_seconds": round(time.monotonic() - started, 3)}


def _load(db, outputs, expected_count, on_progress, cancel_check):
    """Time bounded COPY and WAL-logged GIN updates in an isolated database."""
    db.execute(storage.DDL)
    db.execute(f"CREATE TEMP TABLE pilot_staging (LIKE doc_search_index) ON COMMIT PRESERVE ROWS")
    inserted = 0
    started = time.monotonic()
    for output, expected_digest in outputs:
        if cancel_check():
            raise InterruptedError("Search pilot cancelled")
        _progress(on_progress, "copying and merging into the test index", output.name,
                  inserted, expected_count)
        digest = hashlib.sha256()
        with db.transaction():
            with gzip.open(output, "rb") as stream:
                with db.cursor().copy(f"COPY pilot_staging ({_COLUMNS}) FROM STDIN WITH (FORMAT CSV)") as copy:
                    while data := stream.read(1024 * 1024):
                        digest.update(data)
                        copy.write(data)
            if digest.hexdigest() != expected_digest:
                raise ValueError(f"Compiled row digest mismatch for {output.name}")
            inserted += db.execute(
                f"INSERT INTO doc_search_index ({_COLUMNS}) SELECT {_COLUMNS} FROM pilot_staging"
            ).rowcount
            db.execute("TRUNCATE pilot_staging")
    if inserted != expected_count:
        raise ValueError(f"Imported {inserted} documents, expected {expected_count}")
    return {"documents": inserted, "load_seconds": round(time.monotonic() - started, 3),
            "relation_bytes": db.execute(
                "SELECT pg_total_relation_size('doc_search_index') AS n").fetchone()["n"]}


def _verify_phrases(db, directory, manifest, on_progress, cancel_check):
    """Compare the imported index to literal matches found without using the index."""
    from .document import phrase_keys
    from .query import parse
    from .search_documents import search
    from ..storage.catalogue import Catalogue
    from ..storage._postgres import PgConnShim

    phrases = ("the applicant", "die klage")
    reference = {phrase: set() for phrase in phrases}
    patterns = {phrase: re.compile(r"\b" + r"[^\w]{1,4}".join(
        re.escape(word) for word in phrase.split()) + r"\b", re.I) for phrase in phrases}
    possible = set()
    for phrase in phrases:
        keys = phrase_keys(parse(f'"{phrase}"').node)
        possible.update(row["doc_id"] for row in db.execute(
            "SELECT doc_id FROM doc_search_index WHERE body_keys @> %s::bigint[] "
            "OR heading_keys @> %s::bigint[]", (keys, keys)))
    db.execute("CREATE TEMP TABLE documents(stable_id text PRIMARY KEY,payload_hash text,"
               "has_text integer DEFAULT 1,search_excluded integer DEFAULT 0)")
    bodies = {}
    done = 0
    for shard in manifest["shards"]:
        if cancel_check():
            raise InterruptedError("Search pilot cancelled")
        _progress(on_progress, "checking exact phrases against source text", shard["file"],
                  done, manifest["documents"])
        with gzip.open(directory / shard["file"], "rt", encoding="utf-8") as stream:
            with db.cursor().copy("COPY documents(stable_id,payload_hash) FROM STDIN") as copy:
                for line in stream:
                    rec = json.loads(line)
                    sid, payload, body = rec["stable_id"], rec["payload_hash"], rec["body"]
                    copy.write_row((sid, payload))
                    if sid in possible:
                        bodies[payload] = body
                    for phrase, pattern in patterns.items():
                        if pattern.search(body) or any(pattern.search(label) for label, _ in rec["headings"]):
                            reference[phrase].add(sid)
                    done += 1
    db.execute("INSERT INTO doc_search_sources VALUES ('*',%s,'pilot')", (VERSION,))
    cat = Catalogue.__new__(Catalogue)
    cat.backend, cat.conn = "postgres", PgConnShim(db)
    textstore = SimpleNamespace(get=lambda payload, **_: bodies[payload])
    verified = {}
    for phrase in phrases:
        _progress(on_progress, "checking exact search membership", phrase, len(verified), len(phrases))
        if cancel_check():
            raise InterruptedError("Search pilot cancelled")
        found = search(cat, textstore, f'"{phrase}"', ranking=False, limit=0, seconds=90)
        if found.error or set(found.matched) != reference[phrase]:
            raise ValueError(f"Exact phrase membership differs for {phrase}: {found.error or 'ID mismatch'}")
        verified[phrase] = found.total
    return verified


def build(_facade, params, on_progress, cancel_check):
    directory = Path(params["directory"])
    manifest = json.loads((directory / "input.json").read_text())
    mode = params["mode"]
    output = directory / mode
    output.mkdir(exist_ok=True)
    dsn = os.environ["RAGLEX_PILOT_WORK_DSN"]
    with _database(dsn) as db:
        schema = f"pilot_{uuid4().hex}"
        db.execute(f"CREATE SCHEMA {schema}")
        db.execute(f"SET search_path TO {schema},public")
        try:
            environment = _environment(db)
            expected_environment = manifest["environment"]
            if any(environment.get(key) != value for key, value in expected_environment.items()):
                raise ValueError(f"Worker environment differs from export: {environment}")
            if mode == "merge":
                files = []
                for i, shard in enumerate(manifest["shards"], 1):
                    results = []
                    labels = (("serial", "batch", "reference", "myriad") if params.get("reference")
                              else ("serial", "batch", "myriad"))
                    for label in labels:
                        stage = directory / label
                        row = json.loads((stage / f"shard-{i:04d}.json").read_text())
                        if row["input_sha256"] != shard["sha256"] or row["rows"] != shard["rows"]:
                            raise ValueError(f"Manifest mismatch for shard {i} in {label}")
                        path = stage / row["file"]
                        _check_file(path, row)
                        results.append(row["row_sha256"])
                    if len(set(results)) != 1:
                        raise ValueError(f"Production writer and Myriad differed on shard {i}")
                    files.append((path, results[0]))
                result = _load(db, files, manifest["documents"], on_progress, cancel_check)
                result["verified_phrases"] = _verify_phrases(db, directory, manifest, on_progress, cancel_check)
                _json(output / "summary.json", result)
                return result

            shards = list(enumerate(manifest["shards"], 1))
            first, stride = params.get("shard"), params.get("stride")
            if first is not None:
                if not 1 <= first <= len(shards) or stride is not None and not 1 <= first <= stride:
                    raise ValueError("The task index does not identify a shard")
                shards = shards[first - 1::stride] if stride else shards[first - 1:first]
            results = []
            for i, shard in shards:
                if cancel_check():
                    return {"cancelled": True}
                marker = output / f"shard-{i:04d}.json"
                path = directory / shard["file"]
                _progress(on_progress, "checking shard files", path.name, len(results), len(shards))
                _check_file(path, shard)
                if marker.exists():
                    previous = json.loads(marker.read_text())
                    if previous["input_sha256"] != shard["sha256"] or previous["rows"] != shard["rows"]:
                        raise ValueError(f"Input or row count for existing shard {i} changed")
                    _check_file(output / previous["file"], previous)
                    results.append(previous)
                    continue
                result = _compiled_rows(db, path, output / f"rows-{i:04d}.csv.gz",
                                        batched=mode != "serial", on_progress=on_progress,
                                        cancel_check=cancel_check)
                if result["rows"] != shard["rows"]:
                    raise ValueError(f"Incomplete shard {i}")
                result["input_sha256"] = shard["sha256"]
                _json(marker, result)
                results.append(result)
            return {"documents": sum(row["rows"] for row in results),
                    "compile_seconds": round(sum(row["compile_seconds"] for row in results), 3),
                    "elapsed_seconds": round(sum(row["elapsed_seconds"] for row in results), 3)}
        finally:
            db.execute(f"DROP SCHEMA {schema} CASCADE")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("export", "serial", "batch", "reference", "myriad", "merge", "publish",
                                         "estimate"))
    parser.add_argument("directory")
    parser.add_argument("--shard", type=int)
    parser.add_argument("--stride", type=int, help="Process every Nth shard from the task index")
    parser.add_argument("--reference", action="store_true",
                        help="Require parity with a separate build on the production PostgreSQL image")
    parser.add_argument("--sources", type=json.loads)
    parser.add_argument("--doc-types", type=json.loads, default=["judgment"])
    parser.add_argument("--outstanding", action="store_true")
    parser.add_argument("--shard-size", type=int, default=250)
    parser.add_argument("--after", type=json.loads, default={})
    parser.add_argument("--wait-seconds", type=int, default=0)
    parser.add_argument("--limit-shards", type=int)
    parser.add_argument("--gin-pending-mib", type=int, default=16)
    parser.add_argument("--background-gin-cleanup", action="store_true")
    args = parser.parse_args()
    if args.mode == "myriad":
        # Slurm owns the worker lifecycle. Its published shard marker is the
        # retry boundary and no shared catalogue is accessed by compute nodes.
        result = build(None, vars(args), None, lambda: False)
        print(json.dumps(result))
        return
    if args.mode == "export" and not args.sources:
        parser.error("export requires --sources")
    from ..config import Config
    from ..facade import Facade
    from ..jobs import JobManager

    config = Config.from_env()
    if not str(config.catalogue_path).endswith("pilot.sqlite"):
        parser.error("the pilot coordinator requires a dedicated pilot.sqlite catalogue")
    manager = JobManager(Facade(config), origin="search-pilot")
    kind = {"export": "search-index-pilot-export", "publish": "search-index-publish",
            "estimate": "search-index-estimate-remaining"}.get(
        args.mode, "search-index-pilot-build")
    result = manager.start(kind,
                           f"Search index pilot {args.mode}", vars(args))
    job_id = result["job_id"]
    print(job_id, flush=True)
    while True:
        status = manager.get(job_id, tail=0)
        if status["status"] not in {"queued", "running"}:
            print(json.dumps(status["result"]))
            if status["status"] != "done":
                raise SystemExit(1)
            return
        time.sleep(1)


if __name__ == "__main__":
    main()
