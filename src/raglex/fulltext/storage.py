"""Versioned document term/pair indexes; no positional vectors in candidate reads."""
from __future__ import annotations

import json
import logging
from time import monotonic
from datetime import datetime, timezone

from .document import VERSION, literal_keys, needs_text, phrase_keys, term_key, terms
from .query import And, Near, Not, Or, Phrase, Term

log = logging.getLogger(__name__)

_SMALL_SCOPE_LIMIT = 2_048
_PHRASE_FIRST_LIMIT = 8_192
_STEMMED_ANCHOR_LIMIT = 250_000

PARTS_DDL = """
CREATE TABLE IF NOT EXISTS doc_search_term_parts (
    doc_id text NOT NULL REFERENCES doc_search_index(doc_id) ON DELETE CASCADE ON UPDATE CASCADE,
    stream text NOT NULL,
    part integer NOT NULL,
    terms tsvector NOT NULL,
    PRIMARY KEY (doc_id,stream,part)
);
CREATE INDEX IF NOT EXISTS doc_search_part_terms_idx ON doc_search_term_parts USING GIN(terms);
"""

DDL = """
CREATE TABLE IF NOT EXISTS doc_search_index (
    doc_id TEXT PRIMARY KEY,
    payload_hash TEXT NOT NULL,
    body_hash TEXT NOT NULL DEFAULT '',
    version INTEGER NOT NULL,
    body_terms TSVECTOR NOT NULL,
    heading_terms TSVECTOR NOT NULL,
    body_keys BIGINT[] NOT NULL,
    heading_keys BIGINT[] NOT NULL,
    headings_json TEXT NOT NULL,
    indexed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS doc_search_body_terms_idx ON doc_search_index USING GIN(body_terms);
CREATE INDEX IF NOT EXISTS doc_search_heading_terms_idx ON doc_search_index USING GIN(heading_terms);
CREATE INDEX IF NOT EXISTS doc_search_body_keys_idx ON doc_search_index USING GIN(body_keys);
CREATE INDEX IF NOT EXISTS doc_search_heading_keys_idx ON doc_search_index USING GIN(heading_keys);
CREATE INDEX IF NOT EXISTS doc_search_pending_idx ON doc_search_index(doc_id) WHERE version=0;
CREATE INDEX IF NOT EXISTS doc_search_stale_v1_idx ON doc_search_index(doc_id) WHERE version<>1;
CREATE INDEX IF NOT EXISTS doc_search_payload_idx ON doc_search_index(payload_hash);
CREATE TABLE IF NOT EXISTS doc_search_sources (
    source TEXT PRIMARY KEY,
    version INTEGER NOT NULL,
    measured_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS doc_search_projections (
    payload_hash TEXT PRIMARY KEY,
    body_hash TEXT,
    segment_hash TEXT
);
CREATE TABLE IF NOT EXISTS doc_search_build_failures (
    doc_id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    error TEXT NOT NULL,
    failed_at TEXT NOT NULL,
    deferred_by TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS doc_search_build_failures_source_idx ON doc_search_build_failures(source);
""" + PARTS_DDL


def install(cat):
    # API warmers and the scheduler can initialize concurrently. CREATE TRIGGER
    # has no IF NOT EXISTS; serialize the check/create sequence across processes.
    lock = "hashtextextended(current_schema() || ':raglex-document-search-v1',0)"
    previous = cat.conn.execute('SHOW lock_timeout').fetchone()['lock_timeout']
    acquired = False
    try:
        cat.conn.execute("SET lock_timeout='5s'")
        cat.conn.execute(f'SELECT pg_advisory_lock({lock})')
        acquired = True
        _install(cat)
    finally:
        if acquired:
            cat.conn.execute(f'SELECT pg_advisory_unlock({lock})')
        cat.conn.execute("SELECT set_config('lock_timeout',?,false)", [previous])


def _defer_gin_merges(cat):
    """A document upsert writes all four GINs. A merge on any one of them
    can time out and roll back the entire document. Retain explicit operator
    limits, and leave the default indexes to the durable upkeep job."""
    from .upkeep import GIN_INDEXES

    for name in GIN_INDEXES:
        if cat.conn.execute(
                "SELECT 1 FROM pg_class WHERE oid=?::regclass "
                "AND position('gin_pending_list_limit' in array_to_string(reloptions, ','))>0",
                [name]).fetchone():
            continue
        try:
            # install() already sets a short lock timeout.
            cat.conn.execute(f'ALTER INDEX "{name}" SET (gin_pending_list_limit=2147483647)')
        except Exception:  # noqa: BLE001 — a busy index is retried at the next start
            log.warning("could not defer pending-list merges on %s yet", name, exc_info=True)


def _install(cat):
    # Installed once per process/schema by Catalogue, not per search. A payload
    # rewrite must become visibly pending in the same transaction as the rewrite.
    cat.conn.executescript(DDL)
    _defer_gin_merges(cat)
    if not cat.conn.execute("SELECT 1 FROM pg_attribute WHERE attrelid='doc_search_index'::regclass "
                            "AND attname='body_hash' AND NOT attisdropped").fetchone():
        cat.conn.execute("SET lock_timeout='5s'")
        try:
            cat.conn.execute("ALTER TABLE doc_search_index ADD COLUMN body_hash TEXT NOT NULL DEFAULT ''")
            # Old entries have no projection fingerprint. Clear tiny readiness
            # metadata rather than rewriting the whole index during startup.
            cat.conn.execute('DELETE FROM doc_search_sources')
        finally:
            cat.conn.execute('RESET lock_timeout')
    for operation in ['UPDATE OF stable_id', 'DELETE']:
        suffix = 'rename' if operation.startswith('UPDATE') else 'delete'
        name = 'document_search_identity_'+suffix+'_v1'
        if cat.conn.execute("SELECT 1 FROM pg_trigger WHERE tgrelid='documents'::regclass "
                            'AND tgname=? AND NOT tgisinternal', [name]).fetchone():
            continue
        cat.conn.execute("SET lock_timeout='5s'")
        try:
            body = ("DELETE FROM doc_search_index WHERE doc_id=OLD.stable_id; RETURN OLD;"
                    if suffix == 'delete' else """
                    IF OLD.stable_id IS DISTINCT FROM NEW.stable_id THEN
                      IF EXISTS(SELECT 1 FROM doc_search_index WHERE doc_id=NEW.stable_id) THEN
                        UPDATE doc_search_index SET version=0 WHERE doc_id=NEW.stable_id;
                        DELETE FROM doc_search_index WHERE doc_id=OLD.stable_id;
                      ELSE
                        UPDATE doc_search_index SET doc_id=NEW.stable_id WHERE doc_id=OLD.stable_id;
                      END IF;
                    END IF; RETURN NEW;
                    """)
            cat.conn.execute(f'CREATE OR REPLACE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql '
                             f'AS $$ BEGIN {body} END $$')
            cat.conn.execute(f'CREATE TRIGGER {name} AFTER {operation} ON documents '
                             f'FOR EACH ROW EXECUTE FUNCTION {name}()')
        finally:
            cat.conn.execute('RESET lock_timeout')
    exists = cat.conn.execute(
        "SELECT 1 FROM pg_trigger WHERE tgrelid='documents'::regclass "
        "AND tgname='document_search_invalidate_v1' AND NOT tgisinternal").fetchone()
    if not exists:
        cat.conn.execute("SET lock_timeout='5s'")
        try:
            cat.conn.execute("""
                CREATE OR REPLACE FUNCTION document_search_invalidate_v1()
                RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
                  IF OLD.payload_hash IS DISTINCT FROM NEW.payload_hash
                     OR OLD.title IS DISTINCT FROM NEW.title THEN
                    UPDATE doc_search_index SET version=0 WHERE doc_id=NEW.stable_id;
                  END IF;
                  RETURN NEW;
                END $$
            """)
            cat.conn.execute("CREATE TRIGGER document_search_invalidate_v1 "
                             "AFTER UPDATE OF payload_hash,title ON documents "
                             "FOR EACH ROW EXECUTE FUNCTION document_search_invalidate_v1()")
        finally:
            cat.conn.execute("RESET lock_timeout")

    # Statement transition tables cover arbitrary heading changes, including old
    # writers which do not yet know about the document index. One invalidation per
    # affected document avoids a write for every one of millions of heading rows.
    for operation, relation in [('INSERT', 'new_headings'), ('DELETE', 'old_headings'),
                                ('UPDATE', 'new_headings')]:
        name = 'document_search_headings_'+operation.lower()+'_v1'
        if cat.conn.execute('SELECT 1 FROM pg_trigger WHERE tgrelid=\'doc_headings\'::regclass '
                            'AND tgname=? AND NOT tgisinternal', [name]).fetchone():
            continue
        cat.conn.execute("SET lock_timeout='5s'")
        try:
            changed = f'SELECT DISTINCT doc_id FROM {relation}'
            if operation == 'UPDATE':
                changed += ' UNION SELECT doc_id FROM old_headings'
            cat.conn.execute(f"""
                CREATE OR REPLACE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
                  UPDATE doc_search_index x SET version=0 FROM
                    ({changed}) changed WHERE x.doc_id=changed.doc_id;
                  RETURN NULL;
                END $$
            """)
            transition = ('NEW' if operation == 'INSERT' else 'OLD')+' TABLE AS '+relation
            if operation == 'UPDATE':
                transition = 'OLD TABLE AS old_headings NEW TABLE AS new_headings'
            cat.conn.execute(f'CREATE TRIGGER {name} AFTER {operation} ON doc_headings '
                             f'REFERENCING {transition} FOR EACH STATEMENT EXECUTE FUNCTION {name}()')
        finally:
            cat.conn.execute('RESET lock_timeout')
    exists = cat.conn.execute(
        "SELECT 1 FROM pg_trigger WHERE tgrelid='doc_fts'::regclass "
        "AND tgname='document_search_body_pending_v1' AND NOT tgisinternal").fetchone()
    if not exists:
        cat.conn.execute("SET lock_timeout='5s'")
        try:
            cat.conn.execute("""
                CREATE OR REPLACE FUNCTION document_search_body_pending_v1()
                RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN
                  INSERT INTO doc_search_index
                    (doc_id,payload_hash,version,body_terms,heading_terms,body_keys,heading_keys,headings_json,indexed_at)
                  SELECT NEW.doc_id,COALESCE(payload_hash,''),0,''::tsvector,''::tsvector,
                         ARRAY[]::bigint[],ARRAY[]::bigint[],'[]',''
                  FROM documents WHERE stable_id=NEW.doc_id
                  ON CONFLICT(doc_id) DO UPDATE SET version=0;
                  RETURN NEW;
                END $$
            """)
            cat.conn.execute("CREATE TRIGGER document_search_body_pending_v1 "
                             "AFTER INSERT ON doc_fts FOR EACH ROW WHEN (NEW.part=0) "
                             "EXECUTE FUNCTION document_search_body_pending_v1()")
        finally:
            cat.conn.execute("RESET lock_timeout")


# PG16 array_to_tsvector can construct a vector whose lexeme offsets wrap
# past 20 bits. It may be accepted on INSERT and fail only on pg_dump or COPY.
# Count bytes after deduplication, before ever constructing that vector.
_VECTOR = """(SELECT CASE WHEN coalesce(sum(octet_length(lexeme)),0) <= 1048575
                  THEN array_to_tsvector(coalesce(array_agg(lexeme), ARRAY[]::text[])) END
             FROM (SELECT DISTINCT lexeme FROM unnest(?::text[]) AS body
                   CROSS JOIN LATERAL unnest(tsvector_to_array(to_tsvector('english',body)))
                   AS lexeme) words)"""


def _replace_parts(cat, doc_id, streams):
    # Each fragment already fits to_tsvector. Keeping the same fragmentation
    # preserves term membership, including prefixes and negative clauses.
    cat.conn.execute("DELETE FROM doc_search_term_parts WHERE doc_id=? AND stream=ANY(?::text[])",
                     [doc_id, list(streams)])
    for stream, fragments in streams.items():
        if fragments:
            cat.conn.execute(
                "INSERT INTO doc_search_term_parts (doc_id,stream,part,terms) "
                "SELECT ?,?,n,strip(to_tsvector('english',fragment)) "
                "FROM unnest(?::text[]) WITH ORDINALITY AS parts(fragment,n)",
                [doc_id, stream, fragments])


def put(cat, doc_id, text, headings, *, expected_hash=None, expected_segment_hash=None):
    from ..storage.catalogue import _fts_parts
    from ..core.text import fix_cp1252_c1, scrub_surrogates
    import hashlib

    text = fix_cp1252_c1(scrub_surrogates(text, join_pairs=False))
    body_hash = hashlib.sha256(text.encode('utf-8')).hexdigest()
    # Office/PDF extractors can leave NULs. PostgreSQL rejects them; replace one
    # character with one character so literal gaps and source offsets stay aligned.
    text = text.replace('\x00', '\ufffd')

    row = cat.conn.execute('SELECT payload_hash FROM documents WHERE stable_id=? FOR UPDATE',
                           (doc_id,)).fetchone()
    if not row:
        return False
    if expected_hash is not None and row['payload_hash'] != expected_hash:
        return False
    # Lock index then projection, matching TextStore invalidation's lock order.
    # A parser can publish new text under the same RAW hash, so payload CAS alone
    # cannot prevent a delayed writer from certifying an older text projection.
    cat.conn.execute(
        'INSERT INTO doc_search_index '
        '(doc_id,payload_hash,version,body_terms,heading_terms,body_keys,heading_keys,headings_json,indexed_at) '
        "VALUES (?,?,0,''::tsvector,''::tsvector,ARRAY[]::bigint[],ARRAY[]::bigint[],'[]','') "
        'ON CONFLICT(doc_id) DO NOTHING', [doc_id, row['payload_hash'] or ''])
    cat.conn.execute('SELECT doc_id FROM doc_search_index WHERE doc_id=? FOR UPDATE', [doc_id])
    cat.conn.execute('INSERT INTO doc_search_projections(payload_hash) VALUES (?) '
                     'ON CONFLICT(payload_hash) DO NOTHING', [row['payload_hash'] or ''])
    projection = cat.conn.execute('SELECT body_hash,segment_hash FROM doc_search_projections '
                                  'WHERE payload_hash=? FOR SHARE', [row['payload_hash'] or '']).fetchone()
    if projection['body_hash'] and projection['body_hash'] != body_hash:
        return False
    if projection['segment_hash'] and projection['segment_hash'] != expected_segment_hash:
        return False
    labels = [str(label).replace('\x00', '\ufffd') for label, _ in headings]
    fragments = [text[a:b] for a, b in _fts_parts(text, 120_000)]
    overflow = cat.conn.execute(
        f'WITH v AS MATERIALIZED (SELECT {_VECTOR} AS body,{_VECTOR} AS heading) '
        'INSERT INTO doc_search_index '
        '(doc_id,payload_hash,body_hash,version,body_terms,heading_terms,body_keys,heading_keys,headings_json,indexed_at) '
        "SELECT ?,?,?,?,coalesce(body,''::tsvector),coalesce(heading,''::tsvector),"
        '?::bigint[],?::bigint[],?,? FROM v '
        'ON CONFLICT(doc_id) DO UPDATE SET payload_hash=excluded.payload_hash,body_hash=excluded.body_hash,version=excluded.version,'
        'body_terms=excluded.body_terms,heading_terms=excluded.heading_terms,body_keys=excluded.body_keys,'
        'heading_keys=excluded.heading_keys,headings_json=excluded.headings_json,indexed_at=excluded.indexed_at '
        'RETURNING (SELECT body IS NULL FROM v) AS body, (SELECT heading IS NULL FROM v) AS heading',
        [fragments, labels, doc_id, row['payload_hash'] or '', body_hash, VERSION, literal_keys([text]),
         literal_keys(labels), json.dumps(headings), datetime.now(timezone.utc).isoformat()]).fetchone()
    _replace_parts(cat, doc_id, {'body': fragments if overflow['body'] else None,
                                 'heading': labels if overflow['heading'] else None})
    return True


def headings_changed(cat, doc_id, headings, *, certify=False):
    labels = [str(label).replace('\x00', '\ufffd') for label, _ in headings]
    # A headings-only refresh cannot certify a pending body as current.
    overflow = cat.conn.execute(
        f'WITH v AS MATERIALIZED (SELECT {_VECTOR} AS heading) '
        "UPDATE doc_search_index SET heading_terms=coalesce(v.heading,''::tsvector),"
        'heading_keys=?::bigint[],headings_json=?,version=? FROM v WHERE doc_id=? '
        'RETURNING v.heading IS NULL AS heading',
        [labels, literal_keys(labels), json.dumps(headings), VERSION if certify else 0, doc_id]).fetchone()
    if overflow:
        _replace_parts(cat, doc_id, {'heading': labels if overflow['heading'] else None})


def scope_ready(cat, filters):
    ready = {row['source'] for row in cat.conn.execute(
        'SELECT source FROM doc_search_sources WHERE version=?', [VERSION]).fetchall()}
    if '*' in ready:
        return True
    filters = filters or {}
    sources = set(filters.get('source') or [])
    alternatives = filters.get('source_or_court') or {}
    if alternatives and not alternatives.get('courts') and not alternatives.get('unmapped_eu_courts'):
        narrowed = set(alternatives.get('sources') or [])
        sources = sources & narrowed if sources else narrowed
    return bool(sources) and sources <= ready


def readiness(cat, filters, *, timeout_ms=15_000):
    from ..storage.catalogue import _apply_filters, FtsQueryError

    if not scope_ready(cat, filters):
        raise FtsQueryError('Document search index is not ready for this scope; '
                            'run the durable build-document-search job. No complete result is available.')
    sql, params = _apply_filters(
        'SELECT x.doc_id FROM doc_search_index x JOIN documents d ON d.stable_id=x.doc_id '
        f'WHERE x.version<>{VERSION} AND d.has_text=1', [], filters)
    if cat._fts_query(sql+' LIMIT 1', params, timeout_ms=timeout_ms):
        raise FtsQueryError('Document search index has changed payloads awaiting refresh in this scope. '
                            'No complete result is available; run build-document-search.')


def _small_document_scope(cat, filters, timeout_ms, *, maximum=None):
    from psycopg.errors import QueryCanceled
    from ..storage.catalogue import _apply_filters

    sql, params = _apply_filters(
        'SELECT d.stable_id,d.payload_hash FROM documents d WHERE d.has_text=1', [], filters)
    limit = _SMALL_SCOPE_LIMIT if maximum is None else maximum
    try:
        rows = cat._fts_query(sql+' LIMIT ?', params+[limit+1],
                              timeout_ms=min(timeout_ms, 3500 if maximum else 250))
    except QueryCanceled:
        return None
    return rows if len(rows) <= limit else None


def _snapshot_scope(cat, filters, timeout_ms):
    """Validate the entire parent before narrowing by any additional filters.

    The repeatable-read transaction covers both this check and the per-ID
    candidate reads. A withdrawn or replaced member invalidates the search,
    even if it would have fallen outside the new filters.
    """
    from ..storage.catalogue import _apply_filters, FtsQueryError

    parent = filters["_within"]
    eligible, params = _apply_filters("TRUE", [], filters)
    rows = cat._fts_query(
        f"SELECT d.stable_id, d.payload_hash, x.body_hash, ({eligible}) AS eligible "
        "FROM unnest(?::text[]) AS prior(id) "
        "JOIN documents d ON d.stable_id=prior.id "
        "JOIN doc_search_index x ON x.doc_id=prior.id AND x.payload_hash=d.payload_hash "
        "WHERE x.version=? AND d.search_excluded=0 AND d.has_text=1",
        params+[[r["id"] for r in parent], VERSION], timeout_ms=timeout_ms)
    hashes = {r["stable_id"]: (r["payload_hash"], r["body_hash"]) for r in rows}
    if any(not r.get("evidence") or hashes.get(r["id"]) != (r["payload_hash"], r["evidence"][0])
           for r in parent):
        raise FtsQueryError("The original results changed or lack verified index evidence. "
                            "Run search_text for a fresh set.")
    return [r for r in rows if r["eligible"]]



def _literal_phrase_candidates(cat, phrase_sql, bindings, filters, maximum, timeout_ms):
    """Try a bounded phrase posting set before joining to the document scope."""
    from psycopg.errors import QueryCanceled
    from ..storage.catalogue import _apply_filters

    # Source and date filters can make the planner drive from documents when the
    # phrase would narrow it far more. Materialize a bounded phrase set before
    # joining, but send an overflow row instead of using a clipped set. For a
    # common phrase the normal date-driven plan can still be the better choice.
    sql, params = _apply_filters(
        "WITH phrase_matches AS MATERIALIZED ("
        " SELECT x.doc_id,x.payload_hash,x.body_hash,x.headings_json"
        " FROM doc_search_index x WHERE x.version=? AND ("+phrase_sql+") LIMIT ?"
        "), overflow AS MATERIALIZED ("
        " SELECT EXISTS (SELECT 1 FROM phrase_matches OFFSET ?) AS exceeded"
        ")"
        " SELECT x.doc_id,x.payload_hash,x.body_hash,x.headings_json,false AS exceeded"
        " FROM phrase_matches x JOIN documents d ON d.stable_id=x.doc_id"
        " WHERE NOT (SELECT exceeded FROM overflow) AND d.has_text=1"
        " AND CASE WHEN x.payload_hash=d.payload_hash THEN TRUE ELSE FALSE END",
        [VERSION, *bindings, _PHRASE_FIRST_LIMIT+1, _PHRASE_FIRST_LIMIT], filters)
    try:
        rows = cat._fts_query(
            sql+" UNION ALL SELECT NULL,NULL,NULL,NULL,true FROM overflow WHERE exceeded LIMIT ?",
            params+[maximum+1], timeout_ms=timeout_ms)
    except QueryCanceled:
        # _fts_query rolls back its savepoint. The ordinary plan can still run
        # in the same read-only snapshot with the remaining statement budget.
        return None
    return None if rows and rows[0]['exceeded'] else rows


def _stemmed_phrase_candidates(cat, anchor, predicate, bindings, filters, maximum, timeout_ms):
    """Keep all candidates while avoiding global bitmap intersections of common stems."""
    from psycopg.errors import QueryCanceled
    from ..storage.catalogue import _apply_filters

    scope, scope_params = _apply_filters(
        'SELECT d.stable_id,d.payload_hash FROM documents d WHERE d.has_text=1', [], filters)
    # A heading or overflow part can supply the anchor, and the other terms can
    # live in different parts. The verifier still checks the ordered whole text.
    sql = (
        'WITH scoped AS MATERIALIZED ('+scope+'), anchors AS MATERIALIZED ('
        ' SELECT doc_id FROM ('
        ' SELECT doc_id FROM doc_search_index WHERE version=? AND body_terms @@ ?::tsquery'
        ' UNION ALL SELECT doc_id FROM doc_search_index WHERE version=? AND heading_terms @@ ?::tsquery'
        ' UNION ALL SELECT doc_id FROM doc_search_term_parts WHERE terms @@ ?::tsquery'
        ' ) a LIMIT ?'
        '), overflow AS MATERIALIZED (SELECT EXISTS (SELECT 1 FROM anchors OFFSET ?) AS exceeded),'
        ' eligible AS MATERIALIZED ('
        ' SELECT d.stable_id,d.payload_hash FROM scoped d'
        ' WHERE NOT (SELECT exceeded FROM overflow) AND d.stable_id IN (SELECT doc_id FROM anchors)'
        ')'
        ' SELECT x.doc_id,x.payload_hash,x.body_hash,x.headings_json,false AS exceeded'
        ' FROM eligible d CROSS JOIN LATERAL (SELECT * FROM doc_search_index'
        ' WHERE doc_id=d.stable_id OFFSET 0) x'
        ' WHERE x.payload_hash=d.payload_hash AND x.version=? AND ('+predicate+')'
        ' UNION ALL SELECT NULL,NULL,NULL,NULL,true FROM overflow WHERE exceeded LIMIT ?')
    params = scope_params + [VERSION, anchor, VERSION, anchor, anchor, _STEMMED_ANCHOR_LIMIT+1,
                             _STEMMED_ANCHOR_LIMIT, VERSION, *bindings, maximum+1]
    try:
        rows = cat._fts_query(sql, params, timeout_ms=timeout_ms)
    except QueryCanceled:
        return None
    return None if rows and rows[0]['exceeded'] else rows


def candidates(cat, parsed, filters, maximum, lexical=None, *, timeout_ms=15_000):
    """Compile a safe candidate superset, with independent term evidence columns.

    NOT of an uncertain phrase contributes TRUE, never its false-positive set's
    complement. The document evaluator establishes exact truth before subtraction.
    """
    from ..storage.catalogue import _apply_filters, FtsQueryError
    filters = filters or {}
    root_phrase = isinstance(parsed.node, Phrase)
    dated_phrase = (parsed.exact and root_phrase
                    and (filters.get('year_from') or filters.get('year_to')))
    scoped_phrase = root_phrase and any(filters.get(key) for key in (
        'source', 'source_or_court', 'doc_type', 'court', 'year_from', 'year_to', 'tag'))
    dated_positional = (filters.get('year_from') or filters.get('year_to')) and (
        (root_phrase and not parsed.exact) or
        (parsed.exact and isinstance(parsed.node, And) and
         all(isinstance(child, Phrase) for child in parsed.node.children)))
    if "_within" in filters:
        scope = _snapshot_scope(cat, filters, timeout_ms)
    else:
        readiness(cat, filters, timeout_ms=timeout_ms)
        # A narrow date/source scope can make a common phrase cheap to test by
        # document ID. Check that before spending work on the global GIN bitmap.
        if dated_positional:
            started = monotonic()
            scope = _small_document_scope(cat, filters, timeout_ms, maximum=_PHRASE_FIRST_LIMIT)
            timeout_ms = max(1, timeout_ms-int(1000*(monotonic()-started)))
        else:
            scope = (_small_document_scope(cat, filters, timeout_ms)
                     if filters.get('court') or dated_phrase else None)
    projection_params = []
    params = []
    requires_text = needs_text(parsed.node)
    leaves = list({term_key(t): t for t in terms(parsed.node)}.values()) if requires_text else []
    projections = []
    def normalized_query(term):
        # These are already-normalized PostgreSQL lexemes, not raw query syntax.
        # Casting preserves lexemes without parsing/stemming them a second time.
        words = (lexical or {}).get(term.word, [])
        return ["'"+word.replace('\\', '\\\\').replace("'", "''")+"'"+
                (':*' if term.prefix else '') for word in words]
    def lexeme_condition(queries, bindings):
        clauses = []
        for q in queries:
            # An uncorrelated array keeps this an indexed primary-key probe
            # alongside the GIN scans. A correlated EXISTS can scan every row.
            clauses.append('(x.body_terms @@ ?::tsquery OR x.heading_terms @@ ?::tsquery '
                           'OR x.doc_id=ANY(ARRAY(SELECT doc_id FROM doc_search_term_parts '
                           'WHERE terms @@ ?::tsquery)))')
            bindings.extend([q, q, q])
        return '('+' AND '.join(clauses)+')' if clauses else 'FALSE'
    for i, leaf in enumerate(leaves):
        projections.append(lexeme_condition(normalized_query(leaf), projection_params)+f' AS term_{i}')

    def phrase_lexemes(node):
        return list(dict.fromkeys(q for word in node.words for q in normalized_query(Term(word))))

    def condition(node):
        if isinstance(node, Term):
            return lexeme_condition(normalized_query(node), params)
        if isinstance(node, Phrase):
            if parsed.exact:
                keys = phrase_keys(node)
                params.extend([keys, keys])
                return '(x.body_keys @> ?::bigint[] OR x.heading_keys @> ?::bigint[])'
            # Do not require phrase words in the same stored part. The source
            # evaluator supplies the positional evidence after narrowing.
            queries = phrase_lexemes(node)
            return lexeme_condition(queries, params) if queries else 'TRUE'
        if isinstance(node, Not):
            # Only membership-only subtrees can safely be complemented here.
            if uncertain(node.child):
                return 'TRUE'
            return '(NOT '+condition(node.child)+')'
        if isinstance(node, Near):
            validate_positions(node.left)
            validate_positions(node.right)
            return '('+condition(node.left)+' AND '+condition(node.right)+')'
        if isinstance(node, Or) and parsed.exact:
            # Each GIN probe scans the entire pending list. One-key alternatives
            # are exactly an array overlap, even if the same key occurs twice.
            # Keep multi-key conjunctions intact and verify the original tree.
            alternatives = []
            keys = set()
            for child in node.children:
                if isinstance(child, Phrase) and len(one := phrase_keys(child)) == 1:
                    keys.add(one[0])
                else:
                    alternatives.append(condition(child))
            if keys:
                values = sorted(keys)
                params.extend([values, values])
                alternatives.append('(x.body_keys && ?::bigint[] OR x.heading_keys && ?::bigint[])')
            return '('+' OR '.join(alternatives)+')'
        if isinstance(node, (And, Or)):
            op = ' AND ' if isinstance(node, And) else ' OR '
            return '('+op.join(condition(c) for c in node.children)+')'
        return 'FALSE'

    def uncertain(node):
        if isinstance(node, (Phrase, Near)):
            return True
        if isinstance(node, Not):
            return uncertain(node.child)
        if isinstance(node, (And, Or)):
            return any(uncertain(c) for c in node.children)
        return False

    def validate_positions(node):
        if isinstance(node, (And, Not)):
            raise FtsQueryError('AND/NOT inside a NEAR operand has no defined positional meaning')
        if isinstance(node, Near):
            validate_positions(node.left)
            validate_positions(node.right)
        if isinstance(node, Or):
            for child in node.children:
                validate_positions(child)

    predicate = condition(parsed.node)
    phrase_rows = None
    if scope is None and scoped_phrase and parsed.exact:
        started = monotonic()
        phrase_rows = _literal_phrase_candidates(
            cat, predicate, params, filters, maximum, max(1, min(4000, timeout_ms//2)))
        timeout_ms = max(1, timeout_ms-int(1000*(monotonic()-started)))
    elif scope is None and scoped_phrase:
        # A longer stem is a cheap selectivity hint. A cap and a deadline keep
        # common anchors from costing an unbounded extra pass.
        anchors = phrase_lexemes(parsed.node)
        if len(anchors) > 1:
            started = monotonic()
            anchor = max(anchors, key=lambda q: (len(q), q))
            remaining_params = []
            remaining = lexeme_condition([q for q in anchors if q != anchor], remaining_params)
            phrase_rows = _stemmed_phrase_candidates(
                cat, anchor, remaining, remaining_params, filters, maximum, max(1, min(6000, timeout_ms//2)))
            timeout_ms = max(1, timeout_ms-int(1000*(monotonic()-started)))
    projection = ','+','.join(projections) if projections else ''
    headings = ',x.headings_json' if requires_text else ''
    selection = 'SELECT x.doc_id,x.payload_hash,x.body_hash'+headings+projection
    # stable_id uniquely identifies the index row. Keep the payload check as a
    # filter so the planner cannot use a second, more expensive join key. A hash
    # mismatch still excludes the row before the candidate limit.
    normal_predicate = (' WHERE x.version=? '
                 'AND CASE WHEN x.payload_hash=d.payload_hash THEN TRUE ELSE FALSE END '
                 'AND ('+predicate+')')
    if phrase_rows is not None:
        rows = phrase_rows
    elif scope is None:
        sql = (selection+' FROM doc_search_index x JOIN documents d ON d.stable_id=x.doc_id '
               +normal_predicate+' AND d.has_text=1')
        sql, params = _apply_filters(sql, projection_params+[VERSION]+params, filters)
        rows = cat._fts_query(sql+' LIMIT ?', params+[maximum+1], timeout_ms=timeout_ms)
    elif not scope:
        return [], leaves
    else:
        # A whole-corpus bitmap can take seconds for a common term or prefix.
        # OFFSET keeps the stable-ID lookup inside the already bounded scope.
        # Walk the index in key order when the scope has thousands of documents.
        scope = sorted(scope, key=lambda row: row['stable_id'])
        sql = (selection+' FROM unnest(?::text[],?::text[]) AS d(stable_id,payload_hash) '
               'CROSS JOIN LATERAL (SELECT * FROM doc_search_index t '
               'WHERE t.doc_id=d.stable_id OFFSET 0) x'
               ' WHERE x.payload_hash=d.payload_hash AND x.version=? AND ('+predicate+')')
        params = (projection_params+[[r['stable_id'] for r in scope],
                                    [r['payload_hash'] for r in scope]]+[VERSION]+params)
        rows = cat._fts_query(sql+' LIMIT ?', params+[maximum+1], timeout_ms=timeout_ms)
    if len(rows) > maximum:
        raise FtsQueryError(f'Document verification budget ({maximum:,}) exceeded. '
                            'Narrow the scope; no complete result is available.')
    return [dict(row) for row in rows], leaves


def token_lexemes(cat, words):
    words = sorted(set(words))
    out = {}
    for start in range(0, len(words), 2000):
        batch = words[start:start+2000]
        rows = cat._fts_query(
            "SELECT word,tsvector_to_array(to_tsvector('english',word)) AS lexemes "
            'FROM unnest(?::text[]) AS word', [batch])
        out.update((r['word'], r['lexemes']) for r in rows)
    return out
