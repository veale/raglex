"""Resumable pair/term backfill. Readiness is earned only by a complete source walk."""
from __future__ import annotations

from datetime import datetime, timezone
import logging
import shutil
from uuid import uuid4

from .document import VERSION
from .storage import put
from ..storage.textstore import segment_digest

log = logging.getLogger(__name__)


def ordered_sources(facade, sources, jurisdictions):
    if not jurisdictions:
        return sorted(set(sources))
    labels = [facade._norm_jurisdiction(name) for name in jurisdictions]
    priorities = {label: i for i, label in enumerate(labels)}

    def key(source):
        label = facade._jurisdiction_of(source)
        return priorities.get(label, len(priorities)), label, source

    return sorted(set(sources), key=key)


def _inventory(cat):
    # Jump between source keys on the source index instead of scanning the corpus.
    return [row['source'] for row in cat.conn.execute("""
        WITH RECURSIVE inventory AS (
            (SELECT source FROM documents WHERE source IS NOT NULL ORDER BY source LIMIT 1)
            UNION ALL
            SELECT (SELECT source FROM documents WHERE source > inventory.source
                    ORDER BY source LIMIT 1)
            FROM inventory WHERE source IS NOT NULL
        )
        SELECT source FROM inventory WHERE source IS NOT NULL
    """).fetchall()]


_ELIGIBLE = (
    "d.has_text=1 AND d.search_excluded=0 "
    "AND (EXISTS(SELECT 1 FROM doc_fts f WHERE f.doc_id=d.stable_id) "
    "OR EXISTS(SELECT 1 FROM doc_search_index x WHERE x.doc_id=d.stable_id))"
)
_CURRENT = (
    "EXISTS(SELECT 1 FROM doc_search_index x WHERE x.doc_id=d.stable_id "
    "AND x.payload_hash=d.payload_hash AND x.version=? AND x.body_hash<>'')"
)


class _ProjectionChanged(RuntimeError):
    pass


class _BuildStopped(RuntimeError):
    def __init__(self, **details):
        self.details = details


def _write_document(cat, ts, source, row, *, keep_running):
    sid = row['stable_id']
    for attempt in range(3):
        keep_running()
        try:
            # Writer fingerprints and segment offsets refer to the stored text,
            # including any carriage returns from the source.
            text = ts.get(row['payload_hash'], preserve_newlines=True)
            segments = ts.get_segments(row['payload_hash'])
            headings = [(row['title'] or sid, 0)]
            headings.extend((seg.label, seg.char_start) for seg in segments
                            if seg.label and seg.label != row['title'])
            with cat._atomic():
                # Match bulk publication's local threshold so a backfill write
                # needn't start a foreground GIN cleanup at the server default.
                cat.conn.execute("SET LOCAL gin_pending_list_limit='48MB'")
                if not put(cat, sid, text, headings, expected_hash=row['payload_hash'],
                           expected_segment_hash=segment_digest(segments)):
                    raise _ProjectionChanged('payload or projection changed')
                current = cat.conn.execute(
                    'SELECT title FROM documents WHERE stable_id=?', [sid],
                ).fetchone()
                if current['title'] != row['title']:
                    raise _ProjectionChanged('document title changed while indexing')
                # A reparse can replace the text without changing its raw hash.
                if (ts.get(row['payload_hash'], preserve_newlines=True) != text
                        or ts.get_segments(row['payload_hash']) != segments):
                    raise _ProjectionChanged('stored projection changed while indexing')
            return True
        except Exception as exc:
            retryable = isinstance(exc, _ProjectionChanged) or getattr(exc, 'sqlstate', None) in {
                '40001', '40P01', '55P03',
            }
            if not retryable or attempt == 2:
                raise
            row = cat.conn.execute(
                f'SELECT d.stable_id,d.payload_hash,d.title FROM documents d '
                f'WHERE d.source=? AND d.stable_id=? AND {_ELIGIBLE} AND NOT {_CURRENT}',
                [source, sid, VERSION],
            ).fetchone()
            if not row:
                # The document moved, was withdrawn, or a concurrent writer
                # already indexed its latest projection.
                return False
    return False


def build(facade, *, sources=None, jurisdictions=None, min_free_gib=None, after_source='', after_stable_id='',
          limit=None, on_progress=None, cancel_check=None, _resume_run_id=None,
          priority_sources=(), priority_source='', priority_after_stable_id=''):
    # JobManager supplies a lineage ID to every checkpointed runner. This runner's
    # source/ID checkpoint, rather than a document annotation, is its durable cursor.
    if limit is not None and (not isinstance(limit, int) or limit < 1):
        raise ValueError('limit must be positive or None')
    if jurisdictions is not None and (not isinstance(jurisdictions, list) or not jurisdictions
                                      or any(not isinstance(item, str) or not item.strip() for item in jurisdictions)):
        raise ValueError('jurisdictions must be a non-empty list or None')
    if min_free_gib is not None and (not isinstance(min_free_gib, int) or min_free_gib < 1):
        raise ValueError('min_free_gib must be positive or None')
    if sources is not None:
        if not isinstance(sources, list) or not sources or any(not isinstance(s, str) or not s.strip() for s in sources):
            raise ValueError('sources must be a non-empty list or None')
        sources = None if '*' in sources else sorted(set(sources))
    state = dict(examined=0, indexed=0, skipped=0, deferred_attempts=0, sources_complete=[], complete=False)
    blocked_sources = {}
    attempt_id = uuid4().hex
    phase = ['', 0]
    prepass = False

    def progress(stage, item, checkpoint=None):
        if on_progress:
            if phase[0] != stage:
                phase[:] = [stage, state['examined']]
            event = dict(stage=stage, item=item, done=state['examined']-phase[1],
                         examined_total=state['examined'])
            if checkpoint:
                if prepass:
                    checkpoint = {
                        'source': after_source, 'after_stable_id': after_stable_id,
                        'priority_source': checkpoint['source'],
                        'priority_after_stable_id': checkpoint['after_stable_id'],
                    }
                event['_checkpoint'] = checkpoint
            on_progress(**event)

    def keep_running():
        if cancel_check and cancel_check():
            raise _BuildStopped(cancelled=True)

    def check_batch():
        keep_running()
        if min_free_gib is not None:
            free = shutil.disk_usage(facade.config.data_dir).free
            if free < min_free_gib * 1024**3:
                raise _BuildStopped(error=f'Disk reserve reached ({free / 1024**3:.1f} GiB free, '
                                          f'{min_free_gib} GiB reserved). Backfill can be resumed.')

    def examine(cat, ts, source, row, *, refresh, reconciling=False):
        keep_running()
        if limit is not None and state['examined'] >= limit:
            raise _BuildStopped(limit_reached=True,
                                error='Requested document limit reached; source coverage remains incomplete')
        try:
            written = refresh and _write_document(cat, ts, source, row, keep_running=keep_running)
        except Exception as exc:
            sqlstate = getattr(exc, 'sqlstate', None)
            data_error = sqlstate in {'22021', '22P05', '54000'}
            # Resume past a slow document and leave it for reconciliation.
            # Administrative cancellation must still propagate.
            write_timeout = (sqlstate == '57014' and
                             'statement timeout' in (getattr(getattr(exc, 'diag', None),
                                                            'message_primary', '') or ''))
            if (not isinstance(exc, (FileNotFoundError, UnicodeError, _ProjectionChanged))
                    and not data_error and not write_timeout):
                raise
            sid = row['stable_id']
            error = f'{type(exc).__name__}: {exc}'.replace('\x00', '\\x00')
            with cat._atomic():
                cat.conn.execute(
                    'INSERT INTO doc_search_build_failures(doc_id,source,error,failed_at,deferred_by) VALUES (?,?,?,?,?) '
                    'ON CONFLICT(doc_id) DO UPDATE SET source=excluded.source,error=excluded.error,'
                    'failed_at=excluded.failed_at,deferred_by=excluded.deferred_by',
                    [sid, source, error, datetime.now(timezone.utc).isoformat(), attempt_id if reconciling else ''],
                )
                cat.conn.execute("DELETE FROM doc_search_sources WHERE source IN (?, '*')", [source])
            log.warning('Document search backfill deferred %s (%s): %s', sid, source, error)
            state['deferred_attempts'] += 1
            state['examined'] += 1
            return False
        state['indexed' if written else 'skipped'] += 1
        state['examined'] += 1
        return written

    def certify(cat, source):
        cat.conn.execute(
            'INSERT INTO doc_search_sources(source,version,measured_at) VALUES (?,?,?) '
            'ON CONFLICT(source) DO UPDATE SET version=excluded.version,measured_at=excluded.measured_at',
            [source, VERSION, datetime.now(timezone.utc).isoformat()],
        )
        if source != '*' and source not in state['sources_complete']:
            state['sources_complete'].append(source)

    def reconcile(cat, ts, source, cursor):
        # Completed forward-pass rows never need to be traversed again merely
        # because a harvest published fresh entries behind the cursor. Re-query
        # outstanding work until the same eligibility check can certify the scope.
        checkpoint = {'source': source, 'after_stable_id': cursor}
        previous_batch = ()
        repeats = 0
        progress('reconciling document search coverage', source, checkpoint)
        while True:
            check_batch()
            with cat._maintenance_timeout():
                rows = cat.conn.execute(
                    f'SELECT d.stable_id,d.payload_hash,d.title FROM documents d '
                    f'WHERE d.source=? AND {_ELIGIBLE} AND NOT {_CURRENT} '
                    'AND NOT EXISTS(SELECT 1 FROM doc_search_build_failures f '
                    'WHERE f.doc_id=d.stable_id AND f.deferred_by=?) '
                    'ORDER BY d.stable_id LIMIT 250',
                    [source, VERSION, attempt_id],
                ).fetchall()
            if not rows:
                # A restored, withdrawn or moved document no longer has an
                # outstanding failure in this source.
                with cat._maintenance_timeout():
                    cat.conn.execute(
                        'DELETE FROM doc_search_build_failures f WHERE f.source=? AND NOT EXISTS('
                        f'SELECT 1 FROM documents d WHERE d.stable_id=f.doc_id AND d.source=f.source '
                        f'AND {_ELIGIBLE} AND NOT {_CURRENT})', [source, VERSION],
                    )
                remaining = cat.conn.execute(
                    'SELECT count(*) AS n FROM doc_search_build_failures WHERE source=?', [source],
                ).fetchone()['n']
                if remaining:
                    blocked_sources[source] = remaining
                else:
                    certify(cat, source)
                return
            batch = tuple((row['stable_id'], row['payload_hash']) for row in rows)
            repeats = repeats + 1 if batch == previous_batch else 0
            if repeats >= 3:
                raise _BuildStopped(error=f'{source}: the same document projections keep changing during reconciliation')
            previous_batch = batch
            for row in rows:
                if examine(cat, ts, source, row, refresh=True, reconciling=True):
                    state['reconciled'] += 1
                # The forward cursor is safe to keep. Completed repairs are
                # durable and the next reconciliation reselects only gaps.
                progress('reconciling document search coverage', row['stable_id'], checkpoint)

    def walk(cat, ts, source, cursor):
        progress('building document search index', source)
        while True:
            check_batch()
            rows = cat.conn.execute(
                f'SELECT d.stable_id,d.payload_hash,d.title,({_ELIGIBLE}) AS indexed,'
                f'{_CURRENT} AS current FROM (SELECT stable_id,payload_hash,title,has_text,search_excluded '
                'FROM documents WHERE source=? AND stable_id>? AND has_text=1 AND search_excluded=0 '
                'ORDER BY stable_id LIMIT 250) d ORDER BY stable_id',
                [VERSION, source, cursor],
            ).fetchall()
            if not rows:
                break
            for row in rows:
                examine(cat, ts, source, row, refresh=row['indexed'] and not row['current'])
                cursor = row['stable_id']
                progress('building document search index', cursor,
                         {'source': source, 'after_stable_id': cursor})
        reconcile(cat, ts, source, cursor)

    state['reconciled'] = 0
    try:
        with facade._open() as (cat, _, ts):
            if cat.backend != 'postgres':
                return dict(state, error='Document search requires PostgreSQL')
            progress('selecting document search sources', 'source inventory')
            targets = ordered_sources(facade, sources or _inventory(cat), jurisdictions)
            if after_source and after_source not in targets:
                return dict(state, error='Resume source is absent from the source inventory; start a new walk')
            start = targets.index(after_source) if after_source else 0
            # A newly urgent jurisdiction can be certified ahead of the current
            # source without resetting the original backfill cursor.
            ready = {row['source'] for row in cat.conn.execute(
                'SELECT source FROM doc_search_sources WHERE version=?', [VERSION]).fetchall()} if priority_sources else set()
            first = [source for source in dict.fromkeys(priority_sources)
                     if source in targets and source not in ready and source != after_source]
            prepass = True
            for source in first:
                walk(cat, ts, source, priority_after_stable_id if source == priority_source else '')
            prepass = False
            for source in targets[start:]:
                if source not in first:
                    walk(cat, ts, source, after_stable_id if source == after_source else '')
            if sources:
                # A scoped resume can start after a source which left failures.
                for source in targets[:start]:
                    reconcile(cat, ts, source, '')
            else:
                while True:
                    check_batch()
                    progress('validating global document search coverage', 'source inventory')
                    ready = {row['source'] for row in cat.conn.execute(
                        'SELECT source FROM doc_search_sources WHERE version=?', [VERSION]).fetchall()}
                    missing = set(_inventory(cat)) - ready
                    pending = {row['source'] for row in cat.conn.execute(
                        'SELECT DISTINCT d.source FROM doc_search_index x JOIN documents d '
                        f'ON d.stable_id=x.doc_id WHERE x.version<>{VERSION} '
                        'AND d.search_excluded=0 AND d.has_text=1').fetchall()}
                    remaining = (missing | pending) - blocked_sources.keys()
                    if not remaining:
                        if not blocked_sources:
                            certify(cat, '*')
                        break
                    for source in ordered_sources(facade, remaining, jurisdictions):
                        # A source that appeared (or was not reached on resume)
                        # needs a full walk. Previously certified sources just
                        # need to catch up on stale entries.
                        if source in missing:
                            walk(cat, ts, source, '')
                        else:
                            reconcile(cat, ts, source, '')
            progress('analyzing document search index', 'planner statistics')
            with cat._maintenance_timeout():
                cat.conn.execute('ANALYZE doc_search_index')
            if blocked_sources:
                failures = cat.conn.execute(
                    'SELECT doc_id,source,error,failed_at FROM doc_search_build_failures '
                    'WHERE source=ANY(?::text[]) ORDER BY source,doc_id LIMIT 20', [list(blocked_sources)],
                ).fetchall()
                total = sum(blocked_sources.values())
                return dict(state, failures_pending=total, failures_by_source=blocked_sources,
                            failure_examples=[dict(row) for row in failures],
                            error=f'{total} documents still need repair; see doc_search_build_failures')
    except _BuildStopped as exc:
        if error := exc.details.get('error'):
            log.warning('Document search build stopped: %s', error)
        return dict(state, **exc.details)
    return dict(state, complete=True)
