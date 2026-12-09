"""Durable, disposable-schema benchmark against an independent literal oracle."""
from __future__ import annotations

import re
import time
import uuid
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

from . import storage
from .search_documents import search, rank_confirmed
from .query import _WORD_CHARS, parse


def run(facade, *, phrase='intelligence services processing', maximum_documents=60_000,
        on_progress=None, cancel_check=None, workers=4):
    import psycopg
    from psycopg import sql
    from psycopg.rows import dict_row
    from ..storage.catalogue import Catalogue
    from ..storage._postgres import PgConnShim

    words = _WORD_CHARS.findall(phrase)
    if len(words) < 2 or maximum_documents < 1 or not 1 <= workers <= 8:
        raise ValueError('Benchmark requires a multi-word phrase and a positive corpus bound')
    # This oracle intentionally shares neither the production matcher nor its pair
    # generator. The benchmark phrase is literal with one-to-four separator chars.
    oracle = re.compile(r'\b'+r'[^\w]{1,4}'.join(re.escape(w) for w in words)+r'\b', re.I)
    lexical = ' & '.join("'"+w.replace("'", "")+"'" for w in words)
    positional = ' <-> '.join("'"+w.replace("'", "")+"'" for w in words)
    schema = 'raglex_search_benchmark_'+uuid.uuid4().hex
    started = time.monotonic()
    with facade._open() as (source, _, ts):
        if source.backend != 'postgres':
            return {'error': 'Benchmark requires PostgreSQL'}
        def progress(stage, done=0, item='', total=None):
            if on_progress:
                on_progress(stage=stage, done=done, item=item, **({'total': total} if total is not None else {}))
        progress('selecting benchmark corpus', item=phrase)
        # Bound the posting-list sample before metadata joins. This is setup work
        # in a durable job, not a search request's 15-second statement budget.
        with source._maintenance_timeout(120_000):
            selected = source.conn.execute(
                "WITH selected AS MATERIALIZED (SELECT DISTINCT doc_id FROM doc_fts "
                "WHERE tsv @@ to_tsquery('english',?) LIMIT ?) "
                "SELECT d.stable_id,d.payload_hash,d.title,d.source,d.court,d.doc_type,d.decision_date "
                "FROM selected f JOIN documents d ON d.stable_id=f.doc_id "
                'WHERE d.search_excluded=0 AND d.payload_hash IS NOT NULL',
                [lexical, maximum_documents]).fetchall()
        raw = psycopg.connect(source.db_path, autocommit=True, row_factory=dict_row)
        bench = Catalogue.__new__(Catalogue)
        bench.backend = 'postgres'
        bench.conn = PgConnShim(raw)
        reference = set()
        index_seconds, oracle_seconds, text_bytes = 0.0, 0.0, 0
        pool = None
        worker_connections = []
        local = threading.local()
        guard = threading.Lock()
        stopping = threading.Event()
        completed = [0]

        def initialize_worker():
            connection = psycopg.connect(source.db_path, autocommit=True, row_factory=dict_row)
            connection.execute(sql.SQL('SET search_path TO {},public').format(sql.Identifier(schema)))
            worker = Catalogue.__new__(Catalogue)
            worker.backend = 'postgres'
            worker.conn = PgConnShim(connection)
            local.cat = worker
            with guard:
                worker_connections.append(connection)

        def index_one(row, labels):
            with guard:
                if stopping.is_set() or (cancel_check and cancel_check()):
                    stopping.set()
                    return None
                progress('indexing benchmark documents', completed[0], row['stable_id'], len(selected))
            text = ts.get(row['payload_hash'])
            tick = time.monotonic()
            confirmed = bool(oracle.search(text) or any(oracle.search(label) for label, _ in labels))
            oracle_time = time.monotonic()-tick
            tick = time.monotonic()
            worker = local.cat
            worker.conn.execute(
                'INSERT INTO documents(stable_id,payload_hash,title,source,court,doc_type,decision_date) '
                'VALUES (?,?,?,?,?,?,?)', list(row.values()))
            with worker.conn.transaction():
                storage.put(worker, row['stable_id'], text, labels, expected_hash=row['payload_hash'])
            elapsed = time.monotonic()-tick
            with guard:
                completed[0] += 1
            return row['stable_id'], confirmed, oracle_time, elapsed, len(text.encode('utf-8'))

        try:
            raw.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema)))
            raw.execute(sql.SQL('SET search_path TO {},public').format(sql.Identifier(schema)))
            bench.conn.execute('CREATE UNLOGGED TABLE documents(stable_id text primary key,payload_hash text,'
                               'title text,source text,court text,doc_type text,decision_date text,'
                               'has_text integer default 1,search_excluded integer default 0)')
            bench.conn.execute('CREATE UNLOGGED TABLE doc_fts(doc_id text,part integer)')
            # Disposable indexes are rebuilt on every benchmark; they need no WAL.
            bench.conn.executescript(storage.DDL.replace('CREATE TABLE', 'CREATE UNLOGGED TABLE'))
            pool = ThreadPoolExecutor(max_workers=workers, initializer=initialize_worker)
            for start in range(0, len(selected), 100):
                if cancel_check and cancel_check():
                    return {'cancelled': True, 'complete': False}
                batch = selected[start:start+100]
                ids = [row['stable_id'] for row in batch]
                headings = {}
                for row in source.conn.execute(
                        'SELECT doc_id,label,char_start FROM doc_headings WHERE doc_id=ANY(?::text[]) '
                        'ORDER BY doc_id,heading_no', [ids]).fetchall():
                    headings.setdefault(row['doc_id'], []).append((row['label'], row['char_start']))
                futures = [pool.submit(index_one, row, headings.get(row['stable_id'], [])) for row in batch]
                for future in as_completed(futures):
                    item = future.result()
                    if item is None:
                        return {'cancelled': True, 'complete': False}
                    sid, confirmed, oracle_time, elapsed, size = item
                    if confirmed:
                        reference.add(sid)
                    oracle_seconds += oracle_time
                    index_seconds += elapsed
                    text_bytes += size
            bench.conn.execute("INSERT INTO doc_search_sources VALUES ('*',1,'benchmark')")
            indexes = bench.conn.execute(
                'SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid '
                'JOIN pg_namespace n ON n.oid=c.relnamespace '
                'WHERE n.nspname=current_schema() AND i.indisvalid').fetchall()
            required = {'doc_search_body_terms_idx', 'doc_search_heading_terms_idx',
                        'doc_search_body_keys_idx', 'doc_search_heading_keys_idx'}
            if not required <= {row['relname'] for row in indexes}:
                return {'error': 'Benchmark candidate indexes are missing or invalid', 'complete': False}
            bench.conn.execute('ANALYZE doc_search_index')
            timings = []
            for attempt in range(2):
                progress('measuring complete phrase search', attempt, phrase, 2)
                tick = time.monotonic()
                result = search(bench, ts, '"'+phrase+'"', limit=10, ranking=False)
                timings.append(round(time.monotonic()-tick, 4))
                if result.error:
                    return {'error': result.error, 'complete': False, 'documents': len(selected)}
                actual = set(result.matched)
                if actual != reference:
                    return {'error': 'Independent oracle mismatch', 'complete': False,
                            'missing': sorted(reference-actual), 'extra': sorted(actual-reference)}
            size = bench.conn.execute(
                "SELECT pg_total_relation_size('doc_search_index') AS bytes").fetchone()['bytes']
            progress('measuring ranking of confirmed documents', item=phrase)
            tick = time.monotonic()
            ranks, rank_note = rank_confirmed(source, sorted(reference), parse('"'+phrase+'"'), timeout_ms=1500)
            rank_seconds = time.monotonic()-tick
            progress('measuring legacy positional read', item=phrase)
            tick = time.monotonic()
            legacy_error = None
            try:
                source._fts_query("SELECT count(*) FROM doc_fts WHERE tsv @@ to_tsquery('english',?)", [positional])
            except Exception as exc:
                legacy_error = str(exc)
            return {'complete': True, 'documents': len(selected), 'phrase': phrase,
                    'oracle_documents': len(reference), 'matched_documents': result.total,
                    'oracle_ids': sorted(reference), 'candidate_documents': result.candidates,
                    'search_seconds': timings, 'index_worker_seconds': round(index_seconds, 3), 'workers': workers,
                    'oracle_cpu_seconds': round(oracle_seconds, 3), 'index_bytes': size,
                    'text_bytes': text_bytes, 'ranking_seconds': round(rank_seconds, 4),
                    'ranked_documents': len(ranks), 'ranking_note': rank_note,
                    'legacy_whole_corpus_seconds': round(time.monotonic()-tick, 3),
                    'legacy_error': legacy_error,
                    'cache': 'warm after build; no host cache eviction',
                    'scope': 'bounded corpus from body-word conjunction; legacy timing is whole corpus',
                    'elapsed_seconds': round(time.monotonic()-started, 3)}
        finally:
            stopping.set()
            if pool is not None:
                pool.shutdown(wait=True, cancel_futures=True)
            for connection in worker_connections:
                connection.close()
            raw.execute(sql.SQL('DROP SCHEMA IF EXISTS {} CASCADE').format(sql.Identifier(schema)))
            raw.close()
