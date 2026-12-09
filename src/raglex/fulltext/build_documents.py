"""Resumable pair/term backfill. Readiness is earned only by a complete source walk."""
from __future__ import annotations

from datetime import datetime, timezone

from .document import VERSION
from .storage import put
from ..storage.textstore import segment_digest


def build(facade, *, sources=None, after_source='', after_stable_id='',
          limit=None, on_progress=None, cancel_check=None, _resume_run_id=None):
    # JobManager supplies a lineage ID to every checkpointed runner. This runner's
    # source/ID checkpoint, rather than a document annotation, is its durable cursor.
    if limit is not None and (not isinstance(limit, int) or limit < 1):
        raise ValueError('limit must be positive or None')
    if sources is not None:
        if not isinstance(sources, list) or not sources or any(not isinstance(s, str) or not s.strip() for s in sources):
            raise ValueError('sources must be a non-empty list or None')
        sources = None if '*' in sources else sorted(set(sources))
    state = dict(examined=0, indexed=0, skipped=0, sources_complete=[], complete=False)
    phase = ['', 0]

    def progress(stage, item, checkpoint=None):
        if on_progress:
            if phase[0] != stage:
                phase[:] = [stage, state['examined']]
            event = dict(stage=stage, item=item, done=state['examined']-phase[1],
                         examined_total=state['examined'])
            if checkpoint:
                event['_checkpoint'] = checkpoint
            on_progress(**event)

    with facade._open() as (cat, _, ts):
        if cat.backend != 'postgres':
            return dict(state, error='Document search requires PostgreSQL')
        progress('selecting document search sources', 'source inventory')
        targets = sorted(set(sources or [r['source'] for r in cat.conn.execute(
            'SELECT DISTINCT source FROM documents').fetchall()]))
        for source in targets:
            if source < after_source:
                continue
            cursor = after_stable_id if source == after_source else ''
            while True:
                if cancel_check and cancel_check():
                    return dict(state, cancelled=True)
                progress('selecting document search batch', f'{source} after {cursor or "start"}')
                rows = cat.conn.execute(
                    'SELECT d.stable_id,d.payload_hash,d.title,'
                    '(EXISTS(SELECT 1 FROM doc_fts f WHERE f.doc_id=d.stable_id) '
                    'OR EXISTS(SELECT 1 FROM doc_search_index x WHERE x.doc_id=d.stable_id)) AS indexed,'
                    '(SELECT x.version FROM doc_search_index x WHERE x.doc_id=d.stable_id '
                    "AND x.payload_hash=d.payload_hash AND x.body_hash<>'') AS search_version "
                    'FROM (SELECT stable_id,payload_hash,title FROM documents '
                    'WHERE source=? AND stable_id>? AND has_text=1 AND search_excluded=0 '
                    'ORDER BY stable_id LIMIT 250) d ORDER BY stable_id', [source, cursor]).fetchall()
                if not rows:
                    break
                for row in rows:
                    if cancel_check and cancel_check():
                        return dict(state, cancelled=True)
                    if limit is not None and state['examined'] >= limit:
                        return dict(state, limit_reached=True,
                                    error='Requested document limit reached; source coverage remains incomplete')
                    sid = row['stable_id']
                    progress('building document search index', sid)
                    if not row['indexed'] or row['search_version'] == VERSION:
                        state['skipped'] += 1
                    else:
                        try:
                            text = ts.get(row['payload_hash'])
                            segments = ts.get_segments(row['payload_hash'])
                            headings = [(row['title'] or sid, 0)]
                            headings.extend((seg.label, seg.char_start) for seg in segments
                                            if seg.label and seg.label != row['title'])
                            with cat._atomic():
                                if not put(cat, sid, text, headings, expected_hash=row['payload_hash'],
                                           expected_segment_hash=segment_digest(segments)):
                                    return dict(state, error=f'{sid}: payload changed; retry from the preserved checkpoint')
                                # Source projections can be reparsed under the same
                                # RAW hash. Verify after locking the index row so a
                                # concurrent publisher cannot certify an older read.
                                if ts.get(row['payload_hash']) != text or ts.get_segments(row['payload_hash']) != segments:
                                    raise RuntimeError('Text projection changed while indexing; retry this document')
                        except Exception as exc:
                            # Do not advance past an unreadable or failed document;
                            # a resumed job must retry it, not certify the suffix.
                            return dict(state, error=f'{sid}: {type(exc).__name__}: {exc}')
                        state['indexed'] += 1
                    state['examined'] += 1
                    cursor = sid
                    progress('building document search index', sid,
                             {'source': source, 'after_stable_id': sid})
            progress('validating document search coverage', source)
            # This reconciliation belongs in the durable job, never in requests.
            # It catches writes/renames behind the cursor and proves that a resume
            # did not overlook an older document or a missing index row.
            with cat._maintenance_timeout():
                missing = cat.conn.execute(
                    'SELECT d.stable_id FROM documents d WHERE d.source=? AND d.has_text=1 '
                    'AND d.search_excluded=0 '
                    'AND (EXISTS(SELECT 1 FROM doc_fts f WHERE f.doc_id=d.stable_id) '
                    'OR EXISTS(SELECT 1 FROM doc_search_index x WHERE x.doc_id=d.stable_id)) '
                    'AND NOT EXISTS(SELECT 1 FROM doc_search_index x WHERE x.doc_id=d.stable_id '
                    "AND x.payload_hash=d.payload_hash AND x.version=? AND x.body_hash<>'') LIMIT 1",
                    [source, VERSION]).fetchone()
            if missing:
                progress('validating document search coverage', missing['stable_id'],
                         {'source': source, 'after_stable_id': ''})
                return dict(state, error='Source changed behind the cursor; retry from the preserved source-start checkpoint')
            # A bounded run never reaches here for a partly examined source.
            cat.conn.execute(
                'INSERT INTO doc_search_sources(source,version,measured_at) VALUES (?,?,?) '
                'ON CONFLICT(source) DO UPDATE SET version=excluded.version,measured_at=excluded.measured_at',
                [source, VERSION, datetime.now(timezone.utc).isoformat()])
            state['sources_complete'].append(source)
        if not sources:
            ready = {row['source'] for row in cat.conn.execute(
                'SELECT source FROM doc_search_sources WHERE version=?', [VERSION]).fetchall()}
            missing_sources = set(targets)-ready
            pending = cat.conn.execute(
                'SELECT d.source,x.doc_id FROM doc_search_index x JOIN documents d ON d.stable_id=x.doc_id '
                f'WHERE x.version<>{VERSION} AND d.search_excluded=0 AND d.has_text=1 LIMIT 1').fetchone()
            if missing_sources or pending:
                retry_source = sorted(missing_sources)[0] if missing_sources else pending['source']
                progress('validating global document search coverage', retry_source,
                         {'source': retry_source, 'after_stable_id': ''})
                return dict(state, error='Global coverage is incomplete; retry from the preserved source checkpoint')
            cat.conn.execute(
                'INSERT INTO doc_search_sources(source,version,measured_at) VALUES (?,?,?) '
                'ON CONFLICT(source) DO UPDATE SET version=excluded.version,measured_at=excluded.measured_at',
                ['*', VERSION, datetime.now(timezone.utc).isoformat()])
        progress('analyzing document search index', 'planner statistics')
        with cat._maintenance_timeout():
            cat.conn.execute('ANALYZE doc_search_index')
    return dict(state, complete=True)
