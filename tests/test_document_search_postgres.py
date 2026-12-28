"""Real GIN and trigger tests; only a unique disposable schema is changed."""
import hashlib
import os
import uuid
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from raglex.fulltext.search_documents import search
from raglex.fulltext.storage import install
from raglex.storage import Catalogue, TextStore
from raglex.storage._postgres import PgConnShim

pytestmark = pytest.mark.skipif(not os.environ.get('RAGLEX_TEST_POSTGRES_DSN'),
                                reason='requires isolated PostgreSQL test DSN')


@pytest.fixture
def indexed(tmp_path, request):
    import psycopg
    from psycopg import sql
    from psycopg.rows import dict_row
    schema = 'document_search_test_'+uuid.uuid4().hex
    raw = psycopg.connect(os.environ['RAGLEX_TEST_POSTGRES_DSN'], autocommit=True,
                          row_factory=dict_row)
    raw.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema)))
    raw.execute(sql.SQL('SET search_path TO {},public').format(sql.Identifier(schema)))
    cat = Catalogue.__new__(Catalogue)
    cat.backend = 'postgres'
    cat.conn = PgConnShim(raw)
    cat._document_search_schema = True
    if getattr(request, 'param', None) == 'full':
        from raglex.storage._postgres import PG_DDL
        cat.conn.executescript(PG_DDL)
        for column in ('effective_date', 'date_provenance'):
            cat.conn.execute(f'ALTER TABLE documents ADD COLUMN {column} text')
    else:
        cat.conn.execute('CREATE TABLE documents(stable_id text primary key,payload_hash text,title text,'
                     'source text,court text,doc_type text,decision_date text,effective_date text,has_text integer default 1,'
                     'search_excluded integer default 0)')
        cat.conn.execute('CREATE TABLE doc_fts(doc_id text,part integer,char_start integer,char_end integer,'
                     'words integer,tsv tsvector,indexed_at text,primary key(doc_id,part))')
        cat.conn.execute('CREATE TABLE doc_headings(doc_id text,heading_no integer,label text,'
                     'char_start integer,tsv tsvector,primary key(doc_id,heading_no))')
    install(cat)
    cat.conn.execute("INSERT INTO doc_search_sources VALUES ('*',1,'test')")
    ts = TextStore(tmp_path/'text', on_write=cat.invalidate_document_search)

    def add(sid, text, headings=None, source='test'):
        ph = hashlib.sha256(text.encode()).hexdigest()
        ts.put(ph, text)
        cat.conn.execute('INSERT INTO documents(stable_id,payload_hash,title,source) VALUES (?,?,?,?) '
                         'ON CONFLICT(stable_id) DO UPDATE SET payload_hash=excluded.payload_hash',
                         [sid, ph, sid, source])
        cat.put_doc_fts(sid, text, headings=headings or [])
        return ph
    try:
        yield cat, ts, add
    finally:
        raw.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(schema)))
        raw.close()


def ids(cat, ts, query, **kwargs):
    result = search(cat, ts, query, **kwargs)
    assert not result.error, result.error
    assert not result.truncated
    return set(result.matched)


@pytest.mark.parametrize('indexed', ['full'], indirect=True)
def test_harvest_upsert_indexes_atomically_and_reparse_refreshes(indexed, tmp_path, monkeypatch):
    from raglex.core.models import Record, DocType
    from raglex.facade import Facade
    from raglex.config import Config
    from raglex.formats.base import ParsedDoc

    cat, ts, _ = indexed
    raw_path = tmp_path/'raw.xml'
    raw_path.write_bytes(b'<raw/>')

    def publish(text):
        record = Record(source='test', stable_id='case', doc_type=DocType.JUDGMENT,
                        title='Case title', text=text, raw_bytes=text.encode(), extra={'format': 'akn'})
        record.ensure_payload_hash()
        path = ts.put(record.payload_hash, text)
        ts.put_segments(record.payload_hash, [])
        cat.upsert_document(record, raw_path=str(raw_path), text_path=str(path))
        return record

    first = publish('duty of care')
    assert ids(cat, ts, '"duty of care"') == {'case'}
    second = publish('new negligence')
    assert ids(cat, ts, '"duty of care"') == set()
    assert ids(cat, ts, 'negligence') == {'case'}
    assert cat.list_versions('case')[0]['payload_hash'] == first.payload_hash

    facade = Facade(Config(data_dir=tmp_path, catalogue_path=':memory:', raw_dir=tmp_path/'raw',
                           text_dir=tmp_path/'text', settings_path=tmp_path/'settings.json',
                           embed_provider='hashing', embed_model=None))
    @contextmanager
    def opened():
        yield cat, None, ts
    monkeypatch.setattr(facade, '_open', opened)
    monkeypatch.setattr('raglex.formats.parse', lambda *args: ParsedDoc(text='reparsed damages', segments=[]))
    outcome = facade.reparse_document(stable_id='case')
    assert outcome['reparsed'] and not outcome.get('error')
    assert cat.get_document('case')['payload_hash'] == second.payload_hash
    assert ids(cat, ts, 'negligence') == set()
    assert ids(cat, ts, 'damages') == {'case'}


def test_document_boolean_truth_and_mixed_or(indexed):
    cat, ts, add = indexed
    cat.FTS_PART_WORDS = 2
    add('a', 'negligence caused substantial losses and damages')
    add('b', 'There were duties of care.')
    add('c', 'A duty of care.')
    assert ids(cat, ts, 'negligence AND damages') == {'a'}
    assert ids(cat, ts, 'negligence AND NOT damages') == set()
    assert ids(cat, ts, '"duty of care" OR negligence') == {'a', 'c'}
    assert ids(cat, ts, '"duty of care" OR "duties of care"') == {'b', 'c'}


@pytest.mark.parametrize('scope_limit', [2, 3])
def test_court_scope_probe_does_not_truncate_search(indexed, monkeypatch, scope_limit):
    from raglex.fulltext import storage

    cat, ts, add = indexed
    for sid, text in (('a', 'negligently caused damages'), ('b', 'no breach'),
                      ('c', 'there was a duty of care'), ('outside', 'negligence and damages')):
        add(sid, text)
    cat.conn.execute("UPDATE documents SET court='UKSC' WHERE stable_id<>'outside'")
    monkeypatch.setattr(storage, '_SMALL_SCOPE_LIMIT', scope_limit)
    filters = {'court': ['uksc']}
    assert ids(cat, ts, '(neglig* AND damages) OR "duty of care"', filters=filters, maximum=2) == {'a', 'c'}


def test_candidate_indexes_belong_to_this_schema(indexed):
    cat, ts, add = indexed
    rows = cat.conn.execute("SELECT indexname FROM pg_indexes WHERE schemaname=current_schema() "
                             "AND tablename='doc_search_index'").fetchall()
    assert {row['indexname'] for row in rows} >= {
        'doc_search_body_terms_idx', 'doc_search_heading_terms_idx',
        'doc_search_body_keys_idx', 'doc_search_heading_keys_idx'}


def test_phrase_index_merge_retains_matches_and_can_run_again(indexed, monkeypatch):
    import psycopg
    from psycopg import sql
    from raglex.fulltext.hpc_publish import merge_phrase_index

    cat, ts, add = indexed
    add('case', 'A duty of care.')
    dsn = os.environ['RAGLEX_TEST_POSTGRES_DSN']
    schema = cat.conn.execute('SELECT current_schema() AS name').fetchone()['name']
    connect = psycopg.connect

    def connect_to_schema(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.execute(sql.SQL('SET search_path TO {},public').format(sql.Identifier(schema)))
        return db

    monkeypatch.setattr(psycopg, 'connect', connect_to_schema)
    facade = SimpleNamespace(config=SimpleNamespace(catalogue_path=dsn))
    stages = []
    progress = lambda **event: stages.append(event['stage'])
    result = merge_phrase_index(facade, progress, lambda: False)
    assert result['complete'] and result['gin_pages_cleaned'] > 0
    assert stages == ['merging pending document phrase keys', 'analyzing document phrase keys']
    assert ids(cat, ts, '"duty of care"') == {'case'}
    assert merge_phrase_index(facade, progress, lambda: False) == {
        'complete': True, 'gin_pages_cleaned': 0,
    }


def test_phrase_boundaries_false_pairs_stopwords_and_unicode(indexed):
    cat, ts, add = indexed
    cat.FTS_PART_WORDS = 1
    add('phrase', 'A duty\nof care.')
    add('pairs', 'duty of something. provision of care.')
    add('joined', 'dutyofcare')
    add('unicode', 'A DUTY OF CARE and Kindness.')
    assert ids(cat, ts, '"duty of care"') == {'phrase', 'unicode'}
    assert ids(cat, ts, '"of care"') == {'phrase', 'pairs', 'unicode'}
    assert ids(cat, ts, '"kindness"') == {'unicode'}
    assert ids(cat, ts, 'duty AND NOT "duty of care"') == {'pairs'}


def test_stored_extractor_nuls_remain_searchable_and_keep_offsets(indexed):
    cat, ts, add = indexed
    add('nul', 'before\x00duty of care')
    result = search(cat, ts, '"duty of care"')
    assert not result.error and result.total == 1 and result.hits[0].char_start == 7


def test_proximity_stemming_prefixes_and_relaxed_phrases(indexed):
    cat, ts, add = indexed
    cat.FTS_PART_WORDS = 1
    add('near', 'Negligently caused damages and duties of care.')
    add('far', 'Negligence caused very substantial damages.')
    assert ids(cat, ts, 'neglig* NEAR/2 damages') == {'near'}
    assert ids(cat, ts, '"duty of care"', exact=False) == {'near'}
    assert ids(cat, ts, 'negligence AND the damages') == {'near', 'far'}
    assert search(cat, ts, '"of the"', exact=False).error
    assert ids(cat, ts, '"of the" OR negligence', exact=False) == {'near', 'far'}


def test_normalized_multi_lexeme_names_and_prefixes_are_not_reparsed(indexed):
    cat, ts, add = indexed
    add('name', "O'Brien caused damages")
    add('fragment', 'O somewhere else. Brien caused damages')
    assert ids(cat, ts, "O'Brien") == {'name', 'fragment'}
    assert ids(cat, ts, '"O\'Brien"') == {'name'}
    assert ids(cat, ts, "O'Brien NEAR/2 damages") == {'name'}
    assert ids(cat, ts, "O'Bri* NEAR/2 damages") == {'name'}


def test_heading_and_body_membership_without_invented_phrase(indexed):
    cat, ts, add = indexed
    add('case', 'negligence and duty of', headings=[('care damages', 4)])
    assert ids(cat, ts, 'negligence AND damages') == {'case'}
    assert ids(cat, ts, '"duty of care"') == set()
    assert ids(cat, ts, '"care damages"') == {'case'}
    cat.put_doc_headings('case', [('replacement', 0)])
    assert ids(cat, ts, 'damages') == set()


def test_legacy_heading_writer_invalidates_instead_of_silently_serving_old_labels(indexed):
    cat, ts, add = indexed
    add('case', 'body', headings=[('old heading', 0)])
    cat.conn.execute("DELETE FROM doc_headings WHERE doc_id='case'")
    assert 'awaiting refresh' in search(cat, ts, 'heading').error


def test_in_place_heading_edit_invalidates_membership(indexed):
    cat, ts, add = indexed
    add('case', 'body', headings=[('old heading', 0)])
    cat.conn.execute("UPDATE doc_headings SET label='new label' WHERE doc_id='case'")
    assert 'awaiting refresh' in search(cat, ts, '"new label"').error


def test_payload_change_is_an_error_until_current_text_is_indexed(indexed):
    cat, ts, add = indexed
    add('case', 'duty of care')
    ph = hashlib.sha256(b'new body').hexdigest()
    cat.conn.execute('UPDATE documents SET payload_hash=? WHERE stable_id=?', [ph, 'case'])
    result = search(cat, ts, '"duty of care"')
    assert result.error and 'awaiting refresh' in result.error
    assert not result.matched
    add('case', 'new body')
    assert ids(cat, ts, '"duty of care"') == set()
    assert ids(cat, ts, 'new') == {'case'}


def test_stale_writer_cannot_certify_old_text_under_the_new_payload(indexed):
    from raglex.storage.catalogue import FtsQueryError
    cat, ts, add = indexed
    old_hash = add('case', 'old body')
    add('case', 'new body')
    with pytest.raises(FtsQueryError, match='Payload changed'):
        cat.put_doc_fts('case', 'old body', expected_payload_hash=old_hash)
    assert ids(cat, ts, 'new') == {'case'}


def test_identity_change_preserves_document_membership(indexed):
    cat, ts, add = indexed
    add('old-id', 'duty of care')
    cat.conn.execute("UPDATE documents SET stable_id='new-id' WHERE stable_id='old-id'")
    assert ids(cat, ts, '"duty of care"') == {'new-id'}
    cat.conn.execute("DELETE FROM documents WHERE stable_id='new-id'")
    assert ids(cat, ts, '"duty of care"') == set()


def test_reparse_under_same_raw_hash_invalidates_the_index(indexed):
    cat, ts, add = indexed
    ph = add('case', 'old projection')
    ts.put(ph, 'new projection')
    assert 'awaiting refresh' in search(cat, ts, 'new').error
    cat.put_doc_fts('case', ts.get(ph), expected_payload_hash=ph)
    assert ids(cat, ts, 'new') == {'case'}
    assert ids(cat, ts, 'old') == set()


def test_heading_refresh_cannot_resurrect_a_concurrent_pending_body(indexed, monkeypatch):
    import threading
    import time
    import psycopg
    from psycopg import sql
    from psycopg.rows import dict_row

    cat, ts, add = indexed
    ph = add('case', 'old projection')
    schema = cat.conn.execute('SELECT current_schema() AS name').fetchone()['name']
    raw = psycopg.connect(os.environ['RAGLEX_TEST_POSTGRES_DSN'], autocommit=True, row_factory=dict_row)
    raw.execute(sql.SQL('SET search_path TO {},public').format(sql.Identifier(schema)))
    raw.execute('SET statement_timeout=5000')
    peer = Catalogue.__new__(Catalogue)
    peer.conn = PgConnShim(raw)
    peer._document_search_schema = True
    finished = threading.Event()
    failures = []

    def invalidate():
        try:
            peer.invalidate_document_search(ph, hashlib.sha256(b'new projection').hexdigest())
        except Exception as exc:
            failures.append(exc)
        finally:
            finished.set()

    writer = threading.Thread(target=invalidate)
    execute = cat.conn.execute

    def interleaved(statement, params=()):
        result = execute(statement, params)
        if statement.startswith('SELECT version FROM doc_search_index'):
            writer.start()
            deadline = time.monotonic()+3
            while not finished.is_set():
                execute('SELECT pg_stat_clear_snapshot()')
                waiting = execute('SELECT wait_event_type FROM pg_stat_activity WHERE pid=?',
                                  [raw.info.backend_pid]).fetchone()
                if waiting and waiting['wait_event_type'] == 'Lock':
                    break
                assert time.monotonic() < deadline, 'publisher did not reach the race window'
                time.sleep(.005)
        return result

    try:
        monkeypatch.setattr(cat.conn, 'execute', interleaved)
        cat.put_doc_headings('case', [('new heading', 0)])
        writer.join(5)
        assert finished.is_set() and not failures
        assert 'awaiting refresh' in search(cat, ts, 'new').error
    finally:
        if writer.is_alive():
            raw.cancel()
            writer.join(5)
        raw.close()


def test_changed_segment_projection_invalidates_but_identical_rewrite_does_not(indexed):
    from raglex.core.models import Segment
    cat, ts, add = indexed
    ph = add('case', 'body')
    segments = [Segment(kind='paragraph', label='new heading', char_start=0, char_end=4)]
    ts.put_segments(ph, segments)
    assert 'awaiting refresh' in search(cat, ts, 'body').error
    from raglex.storage.textstore import segment_digest
    cat.put_doc_fts('case', 'body', headings=[('new heading', 0)],
                     expected_segment_hash=segment_digest(segments))
    ts.put_segments(ph, segments)
    assert ids(cat, ts, '"new heading"') == {'case'}


def test_delayed_writer_cannot_certify_the_previous_projection_under_same_raw_hash(indexed):
    from raglex.storage.catalogue import FtsQueryError
    cat, ts, add = indexed
    ph = add('case', 'old projection')
    ts.put(ph, 'new projection')
    with pytest.raises(FtsQueryError, match='projection changed'):
        cat.put_doc_fts('case', 'old projection', expected_payload_hash=ph)
    assert 'awaiting refresh' in search(cat, ts, 'new').error
    cat.put_doc_fts('case', 'new projection', expected_payload_hash=ph)
    assert ids(cat, ts, 'new') == {'case'}


def test_daily_fulltext_reconciliation_repairs_changed_projection(indexed):
    from raglex.fulltext.index import build
    cat, ts, add = indexed
    ph = add('case', 'old projection')
    ts.put(ph, 'new projection')
    result = build(cat, ts, sources=['test'], limit=None)
    assert result['complete'] and result['indexed'] == 1
    assert ids(cat, ts, 'new') == {'case'}
    again = build(cat, ts, sources=['test'], limit=None)
    assert again['skipped'] == 1 and again['indexed'] == 0


def test_out_of_band_projection_change_is_never_used_as_literal_proof(indexed):
    cat, ts, add = indexed
    ph = add('case', 'duty of care')
    ts.path_for(ph).write_text('duties of care')
    result = search(cat, ts, '"duty of care"')
    assert result.error and 'projection changed' in result.error
    assert not result.matched


def test_index_backfill_and_verification_budgets_are_loud(indexed):
    cat, ts, add = indexed
    for sid in ['a', 'b', 'c']:
        add(sid, 'duty of something. provision of care.')
    result = search(cat, ts, '"duty of care"', maximum=2)
    assert result.error and 'budget' in result.error
    assert not result.matched and not result.hits
    cat.conn.execute('DELETE FROM doc_search_sources')
    assert 'not ready' in search(cat, ts, '"duty of care"').error


def test_unknown_index_generation_cannot_silently_disappear(indexed):
    cat, ts, add = indexed
    add('a', 'duty of care')
    cat.conn.execute("UPDATE doc_search_index SET version=2 WHERE doc_id='a'")
    result = search(cat, ts, '"duty of care"')
    assert result.error and 'awaiting refresh' in result.error
    assert not result.matched


def test_scopes_precede_enumeration_and_counts_are_documents(indexed):
    cat, ts, add = indexed
    cat.FTS_PART_WORDS = 1
    add('a', 'care care care care', source='first')
    add('b', 'care', source='second')
    result = search(cat, ts, 'care', filters={'source': ['first']}, limit=1, maximum=1)
    assert not result.error and result.total == 1 and result.matched == ['a']


def test_ranking_failure_preserves_complete_membership(indexed, monkeypatch):
    cat, ts, add = indexed
    add('a', 'duty of care')
    add('b', 'duty of care duty of care')
    original = cat._fts_query
    def interrupted(sql, params, **kwargs):
        if 'max(ts_rank_cd' in sql:
            raise RuntimeError('simulated ranking cancellation')
        return original(sql, params, **kwargs)
    monkeypatch.setattr(cat, '_fts_query', interrupted)
    result = search(cat, ts, '"duty of care"', limit=1)
    assert not result.error and result.total == 2 and result.verified == 2
    assert set(result.matched) == {'a', 'b'} and len(result.hits) == 1
    assert any('ranking' in note and 'complete' in note for note in result.notes)


def test_cancelled_backfill_resumes_without_certifying_a_partial_source(indexed):
    from raglex.fulltext.build_documents import build
    cat, ts, add = indexed
    for sid in ['a', 'b', 'c']:
        add(sid, 'duty of care')
    cat.conn.execute('DELETE FROM doc_search_index')
    cat.conn.execute('DELETE FROM doc_search_sources')
    @contextmanager
    def opened():
        yield cat, None, ts
    facade = SimpleNamespace(_open=opened)
    events = []
    stop = build(facade, sources=['test'], on_progress=lambda **event: events.append(event),
                 cancel_check=lambda: any('_checkpoint' in event for event in events))
    assert stop['cancelled'] and stop['indexed'] == 1
    assert not cat.conn.execute('SELECT * FROM doc_search_sources').fetchall()
    checkpoint = next(event['_checkpoint'] for event in events if '_checkpoint' in event)
    resumed = build(facade, sources=['test'], after_source=checkpoint['source'],
                    after_stable_id=checkpoint['after_stable_id'])
    assert resumed['complete'] and resumed['indexed'] == 2
    assert ids(cat, ts, '"duty of care"', filters={'source': ['test']}) == {'a', 'b', 'c'}


def test_backfill_records_unreadable_documents_and_continues_to_later_sources(indexed, caplog):
    from raglex.fulltext.build_documents import build
    cat, ts, add = indexed
    ph = add('a', 'lost text', source='first')
    add('b', 'duty of care', source='first')
    add('c', 'duty of care', source='second')
    cat.conn.execute('DELETE FROM doc_search_index')
    cat.conn.execute('DELETE FROM doc_search_sources')
    ts.path_for(ph).unlink()

    @contextmanager
    def opened():
        yield cat, None, ts

    facade = SimpleNamespace(_open=opened)
    events = []
    result = build(facade, on_progress=lambda **event: events.append(event))
    assert result['error'] and not result['complete']
    assert result['indexed'] == 2 and result['failures_by_source'] == {'first': 1}
    assert result['failures_pending'] == 1 and result['failure_examples'][0]['doc_id'] == 'a'
    assert {row['source'] for row in cat.conn.execute('SELECT source FROM doc_search_sources').fetchall()} == {'second'}
    failure = cat.conn.execute('SELECT doc_id,error FROM doc_search_build_failures').fetchone()
    assert failure['doc_id'] == 'a' and 'FileNotFoundError' in failure['error']
    assert 'deferred a (first)' in caplog.text
    checkpoint = [event['_checkpoint'] for event in events if '_checkpoint' in event][-1]
    assert checkpoint == {'source': 'second', 'after_stable_id': 'c'}

    ts.put(ph, 'lost text')
    resumed = build(facade, after_source=checkpoint['source'], after_stable_id=checkpoint['after_stable_id'])
    assert resumed['complete'] and resumed['indexed'] == 1
    assert not cat.conn.execute('SELECT 1 FROM doc_search_build_failures').fetchone()
    assert ids(cat, ts, '"lost text"') == {'a'}


def test_backfill_repairs_documents_published_behind_its_cursor(indexed):
    from raglex.fulltext.build_documents import build

    cat, ts, add = indexed
    add('z-existing', 'duty of care')
    cat.conn.execute('DELETE FROM doc_search_index')
    cat.conn.execute('DELETE FROM doc_search_sources')

    @contextmanager
    def opened():
        yield cat, None, ts

    events = []
    added = False

    def progress(**event):
        nonlocal added
        events.append(event)
        if not added and event.get('_checkpoint', {}).get('after_stable_id') == 'z-existing':
            added = True
            add('a-late', 'duty of care')

    result = build(SimpleNamespace(_open=opened), sources=['test'], on_progress=progress)
    assert result['complete'] and result['indexed'] == 2 and result['reconciled'] == 1
    assert [event['_checkpoint']['after_stable_id'] for event in events if '_checkpoint' in event] == [
        'z-existing', 'z-existing', 'z-existing',
    ]
    assert ids(cat, ts, '"duty of care"', filters={'source': ['test']}) == {'a-late', 'z-existing'}


def test_global_backfill_reconciles_source_dirtied_while_building_another(indexed):
    from raglex.fulltext.build_documents import build

    cat, ts, add = indexed
    ph = add('a', 'duty of care', source='a-source')
    add('b', 'separate text', source='b-source')
    cat.conn.execute('DELETE FROM doc_search_index')
    cat.conn.execute('DELETE FROM doc_search_sources')

    @contextmanager
    def opened():
        yield cat, None, ts

    def progress(**event):
        if event.get('stage') == 'building document search index' and event['item'] == 'b-source':
            ts.put(ph, 'new wording')

    result = build(SimpleNamespace(_open=opened), on_progress=progress)
    assert result['complete'] and result['reconciled'] == 1
    assert ids(cat, ts, '"new wording"') == {'a'}


def test_backfill_retries_a_concurrent_projection_change(indexed, monkeypatch):
    from raglex.fulltext import build_documents

    cat, ts, add = indexed
    add('a', 'duty of care')
    cat.conn.execute('DELETE FROM doc_search_index')
    cat.conn.execute('DELETE FROM doc_search_sources')
    put = build_documents.put
    attempts = []

    def race_once(cat, sid, *args, **kwargs):
        attempts.append(sid)
        if len(attempts) == 1:
            return False
        return put(cat, sid, *args, **kwargs)

    @contextmanager
    def opened():
        yield cat, None, ts

    monkeypatch.setattr(build_documents, 'put', race_once)
    result = build_documents.build(SimpleNamespace(_open=opened), sources=['test'])
    assert result['complete'] and result['indexed'] == 1
    assert attempts == ['a', 'a']


def test_backfill_reconciles_a_timed_out_write_after_later_documents(indexed, monkeypatch):
    from raglex.fulltext import build_documents

    cat, ts, add = indexed
    for sid in ('a', 'b'):
        add(sid, 'duty of care')
    cat.conn.execute('DELETE FROM doc_search_index')
    cat.conn.execute('DELETE FROM doc_search_sources')
    put = build_documents.put
    attempts = []

    def timeout_once(cat, sid, *args, **kwargs):
        attempts.append(sid)
        if attempts == ['a']:
            cat.conn.execute("SET LOCAL statement_timeout='10ms'")
            cat.conn.execute('SELECT pg_sleep(0.1)')
        return put(cat, sid, *args, **kwargs)

    @contextmanager
    def opened():
        yield cat, None, ts

    monkeypatch.setattr(build_documents, 'put', timeout_once)
    result = build_documents.build(SimpleNamespace(_open=opened), sources=['test'])
    assert result['complete'] and result['indexed'] == 2
    assert attempts == ['a', 'b', 'a']
    assert cat.conn.execute('SELECT count(*) AS n FROM doc_search_build_failures').fetchone()['n'] == 0


def test_backfill_and_search_preserve_fingerprinted_line_endings(indexed):
    from raglex.fulltext.build_documents import build

    cat, ts, add = indexed
    body = 'Introduction\r\nduty of care'
    payload = add('a', body)
    cat.conn.execute('DELETE FROM doc_search_index')
    cat.conn.execute('DELETE FROM doc_search_sources')

    @contextmanager
    def opened():
        yield cat, None, ts

    result = build(SimpleNamespace(_open=opened), sources=['test'])
    assert result['complete'] and result['indexed'] == 1
    filters = {'source': ['test']}
    assert ids(cat, ts, '"duty of care"', filters=filters) == {'a'}

    # Simulate a row written by the old backfill before the source was stamped.
    old_hash = hashlib.sha256(ts.get(payload).encode()).hexdigest()
    cat.conn.execute('UPDATE doc_search_index SET body_hash=? WHERE doc_id=?', [old_hash, 'a'])
    assert ids(cat, ts, '"duty of care"', filters=filters) == {'a'}


def test_universal_scope_is_walked_and_a_resume_cursor_cannot_certify_unexamined_sources(indexed):
    from raglex.fulltext.build_documents import build
    cat, ts, add = indexed
    add('a', 'duty of care')
    cat.conn.execute('DELETE FROM doc_search_sources')
    cat.conn.execute('DELETE FROM doc_search_index')
    @contextmanager
    def opened():
        yield cat, None, ts
    facade = SimpleNamespace(_open=opened)
    skipped = build(facade, sources=['*'], after_source='zzz')
    assert skipped['error'] and not skipped['complete']
    assert not cat.conn.execute("SELECT 1 FROM doc_search_sources WHERE source='*'").fetchone()
    full = build(facade, sources=['*'])
    assert full['complete'] and full['indexed'] == 1
    assert ids(cat, ts, '"duty of care"') == {'a'}


def test_invalid_or_bounded_backfill_cannot_advertise_full_coverage(indexed):
    from raglex.fulltext.build_documents import build
    cat, ts, add = indexed
    for sid in ['a', 'b']:
        add(sid, 'duty of care')
    cat.conn.execute('DELETE FROM doc_search_sources')
    cat.conn.execute('DELETE FROM doc_search_index')
    @contextmanager
    def opened():
        yield cat, None, ts
    facade = SimpleNamespace(_open=opened)
    with pytest.raises(ValueError):
        build(facade, sources=[])
    with pytest.raises(ValueError):
        build(facade, limit=0)
    limited = build(facade, sources=['test'], limit=1)
    assert limited['error'] and not limited['complete']
    assert not cat.conn.execute('SELECT * FROM doc_search_sources').fetchall()


def test_staged_rollout_resumes_in_jurisdiction_order(indexed):
    from raglex.fulltext.build_documents import build
    from raglex.fulltext.index import search as dispatch
    from raglex.fulltext.storage import scope_ready

    cat, ts, add = indexed
    add('a', 'duty of care', source='a-eu')
    add('b', 'duty of care', source='z-uk')
    cat.conn.execute('DELETE FROM doc_search_sources')
    cat.conn.execute('DELETE FROM doc_search_index')

    @contextmanager
    def opened():
        yield cat, None, ts

    facade = SimpleNamespace(_open=opened, _norm_jurisdiction=str.upper,
                             _jurisdiction_of=lambda source: source[-2:].upper())
    priority = ['UK', 'EU']
    first = build(facade, jurisdictions=priority, limit=1)
    assert first['sources_complete'] == ['z-uk']
    assert scope_ready(cat, {'source': ['z-uk']})
    assert not scope_ready(cat, {'source': ['z-uk', 'a-eu']})
    assert dispatch(cat, ts, '"duty of care"', filters={'source': ['z-uk']}).matched == ['b']
    legacy = dispatch(cat, ts, '"duty of care"', filters={'source': ['a-eu']})
    assert legacy.matched == ['a'] and any('legacy parts index' in note for note in legacy.notes)
    resumed = build(facade, jurisdictions=priority, after_source='z-uk', after_stable_id='b')
    assert resumed['complete'] and resumed['sources_complete'] == ['z-uk', 'a-eu']
    assert scope_ready(cat, None)


def test_priority_pass_resumes_without_losing_primary_cursor(indexed):
    from raglex.fulltext.build_documents import build

    cat, ts, add = indexed
    add('a', 'primary first', source='de')
    add('b', 'primary next', source='de')
    add('c', 'priority first', source='echr')
    add('d', 'priority next', source='echr')
    cat.conn.execute("DELETE FROM doc_search_index WHERE doc_id <> 'a'")
    cat.conn.execute('DELETE FROM doc_search_sources')

    @contextmanager
    def opened():
        yield cat, None, ts

    facade = SimpleNamespace(_open=opened)
    checkpoints = []

    def progress(**event):
        if event.get('_checkpoint'):
            checkpoints.append(event['_checkpoint'])

    first = build(facade, after_source='de', after_stable_id='a', priority_sources=['echr'],
                  limit=1, on_progress=progress)
    assert not first['complete']
    assert checkpoints[-1] == {'source': 'de', 'after_stable_id': 'a',
                               'priority_source': 'echr', 'priority_after_stable_id': 'c'}
    resumed = build(facade, after_source='de', after_stable_id='a', priority_sources=['echr'],
                    priority_source='echr', priority_after_stable_id='c')
    assert resumed['complete'] and resumed['sources_complete'] == ['echr', 'de']
    assert resumed['indexed'] == 2 and resumed['skipped'] == 0


def test_background_literal_scans_uncertified_scope_by_complete_body(indexed):
    from raglex.fulltext.index import search as dispatch

    cat, ts, add = indexed
    add('a', 'the right to\neducation', source='echr')
    missing_hash = add('b', 'an unrelated judgment', source='echr')
    add('c', 'the right to education', source='other')
    cat.conn.execute('DELETE FROM doc_search_sources')
    cat.conn.execute('DELETE FROM doc_fts')
    result = dispatch(cat, ts, '"right to education"', filters={'source': ['echr']},
                      timeout_ms=300_000, cancel_check=lambda: False)
    assert result.route == 'scoped_text_scan'
    assert result.matched == ['a'] and result.verified == 1 and result.candidates == 2
    assert result.scan_incomplete is None

    fallback = dispatch(cat, ts, '"right to education" OR "unrelated judgment"',
                        filters={'source': ['echr']}, cancel_check=lambda: False)
    assert fallback.matched == ['a', 'b']
    assert fallback.route == 'scoped_text_scan'

    ts.path_for(missing_hash).unlink()
    partial = dispatch(cat, ts, '"right to education"', filters={'source': ['echr']},
                       timeout_ms=300_000, cancel_check=lambda: False)
    assert partial.matched == ['a'] and partial.verified == 1
    assert partial.scan_incomplete == {
        'examined': 2, 'scope_documents': 2, 'unreadable': 1,
        'unreadable_examples': ['b'], 'time_budget_reached': False,
    }


def test_myriad_publish_preserves_current_rows_and_rejects_changed_text(indexed, tmp_path):
    import gzip
    import json

    from raglex.fulltext.hpc_pilot import _COLUMNS, _file_record
    from raglex.fulltext.hpc_publish import _clean_body_keys, _publish_shard
    from raglex.fulltext.storage import put
    from raglex.storage.textstore import segment_digest

    cat, ts, add = indexed
    raw = cat.conn.raw
    texts = {"good": "a duty of care", "changed": "the former decision",
             "current": "the current decision", "withdrawn": "the withdrawn decision"}
    source = tmp_path / "shard-0001.jsonl.gz"
    output = tmp_path / "myriad" / "rows-0001.csv.gz"
    output.parent.mkdir()
    payloads = {}
    with gzip.open(source, "wt", encoding="utf-8") as stream:
        for sid, body in texts.items():
            payload = add(sid, body)
            payloads[sid] = payload
            segments = segment_digest([])
            with raw.transaction():
                assert put(cat, sid, body, [(sid, 0)], expected_hash=payload, expected_segment_hash=segments)
            stream.write(json.dumps({"stable_id": sid, "payload_hash": payload, "title": sid, "body": body,
                                     "body_digest": hashlib.sha256(body.encode()).hexdigest(),
                                     "headings": [[sid, 0]], "segment_digest": segments}) + "\n")
    digest = hashlib.sha256()
    with gzip.open(output, "wb") as stream:
        with raw.cursor().copy(f"COPY (SELECT {_COLUMNS} FROM doc_search_index ORDER BY doc_id) "
                               "TO STDOUT WITH (FORMAT CSV)") as copy:
            for chunk in copy:
                digest.update(chunk)
                stream.write(chunk)
    shard = {**_file_record(source, 4), "source": "test"}
    receipt = {**_file_record(output, 4), "input_sha256": shard["sha256"],
               "row_sha256": digest.hexdigest()}
    receipt_path = output.parent / "shard-0001.json"
    receipt_path.write_text(json.dumps({**receipt, "row_sha256": "wrong"}))
    raw.execute("UPDATE doc_search_index SET version=0 WHERE doc_id<>'current'")
    ts.put(payloads["changed"], "a different decision")
    raw.execute("UPDATE documents SET search_excluded=1 WHERE stable_id='withdrawn'")
    with pytest.raises(ValueError, match="row checksum"):
        _publish_shard(raw, ts, tmp_path, shard, 1, lambda: False)
    assert raw.execute("SELECT version FROM doc_search_index WHERE doc_id='good'").fetchone()["version"] == 0
    receipt_path.write_text(json.dumps(receipt))
    result = _publish_shard(raw, ts, tmp_path, shard, 1, lambda: False)
    assert result["published"] == 1 and result["skipped"] == 3
    ready = raw.execute("SELECT doc_id FROM doc_search_index WHERE version=1 ORDER BY doc_id").fetchall()
    assert [row["doc_id"] for row in ready] == ["current", "good"]
    retry = _publish_shard(raw, ts, tmp_path, shard, 1, lambda: False)
    assert retry["published"] == 0 and retry["skipped"] == 4
    assert _clean_body_keys(raw) >= 0


@pytest.mark.parametrize('indexed', ['full'], indirect=True)
def test_mcp_snapshot_uses_verified_evidence_and_survives_ranking_timeout(indexed, tmp_path, monkeypatch):
    from raglex.config import Config
    from raglex.core.models import DocType, Record
    from raglex.facade import Facade
    from raglex.fulltext import search_documents

    cat, ts, _ = indexed
    for sid, title, text in (
        ('a', 'First judgment', 'The right to privacy was discussed.'),
        ('b', 'The right to privacy', 'An unrelated holding.'),
        ('outside', 'Another judgment', 'An unrelated holding.'),
    ):
        rec = Record(source='test', stable_id=sid, doc_type=DocType.JUDGMENT,
                     title=title, raw_bytes=(sid + text).encode(), text=text)
        rec.ensure_payload_hash()
        cat.upsert_document(rec, text_path=str(ts.put(rec.payload_hash, text)))
        cat.put_doc_fts(sid, text, headings=[(title, 0)])
    cat.conn.execute("UPDATE documents SET court='UKSC', decision_date='2021-01-01', "
                     "effective_date='2021-01-01' WHERE stable_id='a'")
    cat.conn.execute("UPDATE documents SET court='EWCA', decision_date='2023-01-01', "
                     "effective_date='2023-01-01' WHERE stable_id='b'")
    monkeypatch.setattr(search_documents, 'rank_confirmed', lambda *args, **kw: (
        {}, 'Positional ranking exceeded its budget or was unavailable.'))
    facade = Facade(Config(data_dir=tmp_path, catalogue_path=':memory:',
                           raw_dir=tmp_path/'raw', text_dir=tmp_path/'text',
                           settings_path=tmp_path/'settings.json',
                           embed_provider='local-hashing', embed_model=None))

    @contextmanager
    def open_fixture():
        yield cat, None, ts

    monkeypatch.setattr(facade, '_open', open_fixture)
    page = facade.freetext_for_agent('"right to privacy"', limit=1, result_owner='reader')
    assert page['total'] == 2 and page['match_complete']
    assert page['ranking_status'] == 'unavailable' and page['order'] == 'newest'
    assert page['items'][0]['id'] == 'b'
    assert page['items'][0]['passages'][0]['text'] == 'The right to privacy'

    handle = page['result_set_id']
    def within(query, owner='reader', **filters):
        return facade.freetext_for_agent(query, within=handle, result_owner=owner, **filters)

    assert 'expired' in within('holding', owner='other')['error']
    # 'outside' contains exactly the same body as b but was never in this set.
    nested = within('"unrelated holding"')
    assert nested['total'] == 1 and nested['items'][0]['id'] == 'b'
    assert within('discussed')['items'][0]['id'] == 'a'  # beyond the original first page
    assert within('holding', court=['UKSC'])['total'] == 0
    cat.conn.execute("UPDATE documents SET search_excluded=1 WHERE stable_id='b'")
    assert 'changed' in within('discussed', court=['UKSC'])['error']
    cat.conn.execute("UPDATE documents SET search_excluded=0 WHERE stable_id='b'")

    monkeypatch.setattr(search_documents, 'search', lambda *args, **kwargs: pytest.fail(
        'Refining a snapshot must not rerun the text search.'))
    result = facade.refine_text_result_set(
        page['result_set_id'], owner='reader', filters={'court': 'UKSC'},
        sort='relevance', offset=0, limit=1, passages=1, facet=None, facet_offset=0)
    assert result['total'] == 1 and result['items'][0]['id'] == 'a'
    assert 'right to privacy' in result['items'][0]['passages'][0]['text']


def test_merge_keeps_the_pending_list_cached_and_stops_with_it(indexed, monkeypatch, caplog):
    import threading

    import psycopg
    from psycopg import sql
    from raglex.fulltext import hpc_publish

    cat, ts, add = indexed
    add('case', 'A duty of care.')
    dsn = os.environ['RAGLEX_TEST_POSTGRES_DSN']
    schema = cat.conn.execute('SELECT current_schema() AS name').fetchone()['name']
    connect = psycopg.connect

    def connect_to_schema(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.execute(sql.SQL('SET search_path TO {},public').format(sql.Identifier(schema)))
        return db

    monkeypatch.setattr(psycopg, 'connect', connect_to_schema)
    monkeypatch.setattr(hpc_publish, '_WARM_EVERY_SECONDS', 0.05)
    stop = threading.Event()
    warmer = threading.Thread(target=hpc_publish._keep_pending_cached, args=(dsn, stop), daemon=True)
    warmer.start()
    threading.Timer(0.5, stop.set).start()
    warmer.join(timeout=10)
    assert not warmer.is_alive()
    assert 'could not keep' not in caplog.text  # every scan ran


def test_writers_leave_the_pending_list_to_upkeep(indexed, monkeypatch):
    import psycopg
    from psycopg import sql
    from raglex.fulltext import upkeep

    cat, ts, add = indexed
    for index in upkeep.GIN_INDEXES:
        options = cat.conn.execute("SELECT array_to_string(reloptions, ',') AS o FROM pg_class "
                                   "WHERE oid=?::regclass", [index]).fetchone()['o']
        assert 'gin_pending_list_limit=2147483647' in options

    add('case', 'A duty of care.', headings=[("Private duties", 0)])
    assert all(n > 0 for n in upkeep.pending_by_index(cat).values())
    assert upkeep.due(cat) is None
    # A term or heading list alone must schedule the job even below the
    # much larger body-pair threshold.
    monkeypatch.setattr(upkeep, 'OTHER_MERGE_PAGES', 1)
    assert upkeep.due(cat)['pending_by_index']['doc_search_body_terms_idx'] > 0
    monkeypatch.setattr(upkeep, 'BLOATED_BYTES', 0)  # both partial indexes count as bloated
    assert upkeep.due(cat)['bloated'] == list(upkeep.PARTIAL_INDEXES)

    dsn = os.environ['RAGLEX_TEST_POSTGRES_DSN']
    schema = cat.conn.execute('SELECT current_schema() AS name').fetchone()['name']
    connect = psycopg.connect

    def connect_to_schema(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.execute(sql.SQL('SET search_path TO {},public').format(sql.Identifier(schema)))
        return db

    @contextmanager
    def open_stores():
        yield cat, None, ts

    monkeypatch.setattr(psycopg, 'connect', connect_to_schema)
    facade = SimpleNamespace(config=SimpleNamespace(catalogue_path=dsn), _open=open_stores)
    result = upkeep.run(facade, lambda **event: None, lambda: False)
    assert result['complete'] and result['gin_pages_cleaned'] > 0
    assert result['reindexed'] == list(upkeep.PARTIAL_INDEXES)
    assert set(result["cleaned_by_index"]) == set(upkeep.GIN_INDEXES)
    assert all(n > 0 for n in result["cleaned_by_index"].values())
    assert not any(upkeep.pending_by_index(cat).values())
    assert ids(cat, ts, '"duty of care"') == {'case'}
    assert ids(cat, ts, 'private') == {'case'}


@pytest.mark.parametrize('indexed', ['full'], indirect=True)
def test_an_overlong_citation_string_does_not_lose_the_document(indexed):
    import secrets
    from raglex.core.models import (ExtractedVia, RelationshipType, ResolutionStatus,
                                    TypedRelation)
    from raglex.storage.catalogue import _POST_MIGRATE_INDEXES

    cat, ts, add = indexed
    for statement in _POST_MIGRATE_INDEXES:
        if 'relations_pending' in statement:
            cat.conn.execute(statement)
    note = secrets.token_hex(3000)  # incompressible, like a long application note
    cat.add_relations('case', [TypedRelation(
        relationship_type=RelationshipType.APPLIES, raw_citation_string=f'2 Ob 1/95 ({note})',
        dst_id=None, extracted_via=ExtractedVia.STRUCTURED,
        resolution_status=ResolutionStatus.PENDING)])
    row = cat.conn.execute('SELECT raw_citation_string AS raw FROM relations').fetchone()
    assert row['raw'].startswith('2 Ob 1/95 (') and len(row['raw'].encode()) <= 2000


def test_literal_or_combines_probes_and_preserves_earliest_evidence(indexed, monkeypatch):
    cat, ts, add = indexed
    add('body', 'Deceptive design, dark patterns.', [('Dark patterns', 12)])
    add('heading', 'unrelated', [('Deceptive design', 42)])
    add('gap', 'Dark     patterns.')
    add('long', 'A really long alternative.')
    add('pairs', 'really long, but no long alternative.')
    statements = []
    query = cat._fts_query

    def record(sql, *args, **kwargs):
        statements.append(sql)
        return query(sql, *args, **kwargs)

    monkeypatch.setattr(cat, '_fts_query', record)
    result = search(cat, ts, '"dark patterns" OR "deceptive design" OR "really long alternative"',
                    ranking=False)
    assert not result.error
    assert {h.doc_id: h.char_start for h in result.hits} == {'body': 0, 'heading': 42, 'long': 2}
    assert sum(s.count('body_keys &&') for s in statements) == 1
    assert sum(s.count('body_keys @>') for s in statements) == 1
    assert ids(cat, ts, '"dark patterns" OR "deceptive design" AND NOT "really long"') == {'body', 'heading'}


def test_prefetched_bodies_keep_hash_checks_and_cancel_early(indexed, monkeypatch):
    cat, ts, add = indexed
    for i in range(22):
        add(str(i), f'An exact match in {i}.')
    assert len(ids(cat, ts, '"exact match"')) == 22
    reads = []
    get = ts.get

    def read(*args, **kwargs):
        reads.append(args[0])
        return get(*args, **kwargs)

    monkeypatch.setattr(ts, 'get', read)
    result = search(cat, ts, '"exact match"', cancel_check=lambda: True)
    assert 'cancelled' in result.error and len(reads) <= 4
    monkeypatch.setattr(ts, 'get', lambda *args, **kw: 'stale text')
    result = search(cat, ts, '"exact match"')
    assert 'projection changed' in result.error and not result.matched


def test_title_edit_republishes_both_heading_indexes_atomically(indexed, monkeypatch):
    from raglex.fulltext import storage

    cat, ts, add = indexed
    add('ECLI-1', 'Unchanged body.', headings=[('ECLI-1', 0), ('An independent label', 4)])
    cat.update_document_fields('ECLI-1', {'title': 'Commission against Sample'}, curate=False)
    assert ids(cat, ts, '"Commission against Sample"') == {'ECLI-1'}
    assert ids(cat, ts, '"An independent label"') == {'ECLI-1'}
    assert ids(cat, ts, '"ECLI-1"') == set()
    assert ids(cat, ts, 'unchanged') == {'ECLI-1'}
    assert cat.conn.execute("SELECT label FROM doc_headings WHERE doc_id='ECLI-1' "
                            "AND heading_no=0").fetchone()['label'] == 'Commission against Sample'

    def fail(*args, **kwargs):
        raise RuntimeError('heading publication failed')
    monkeypatch.setattr(storage, 'headings_changed', fail)
    with pytest.raises(RuntimeError, match='heading publication'):
        cat.update_document_fields('ECLI-1', {'title': 'Newer title'}, curate=False)
    assert cat.conn.execute("SELECT title FROM documents WHERE stable_id='ECLI-1'").fetchone()[
        'title'] == 'Commission against Sample'
    assert ids(cat, ts, '"Commission against Sample"') == {'ECLI-1'}


def test_title_edit_cannot_recertify_a_stale_body(indexed):
    cat, ts, add = indexed
    add('previous', 'Old text', headings=[('Structural label', 0)])
    cat.update_document_fields('previous', {'title': 'New title'}, curate=False)
    assert ids(cat, ts, '"Structural label"') == {'previous'}
    cat.conn.execute("UPDATE doc_search_index SET version=0 WHERE doc_id='previous'")
    cat.update_document_fields('previous', {'title': 'Other title'}, curate=False)
    assert 'awaiting refresh' in search(cat, ts, 'text').error


def test_large_document_terms_roundtrip_and_remain_searchable(indexed):
    """The single-vector encoding used to accept this write but fail binary restore."""
    cat, ts, add = indexed
    text = "opening " + " ".join(f"lexeme{i:06d}continuation" for i in range(55_000)) + " endpoint"
    add("large", text, [("Heading evidence", 0)])
    raw = cat.conn.raw
    assert raw.execute("SELECT count(*) AS n FROM doc_search_term_parts "
                       "WHERE doc_id='large' AND stream='body'").fetchone()["n"] > 1
    assert ids(cat, ts, "opening AND lexeme054999continuation") == {"large"}
    assert ids(cat, ts, "endpoint AND NOT lexeme054999cont*") == set()
    assert ids(cat, ts, '"Heading evidence" AND lexeme054999cont*') == {"large"}
    for table in ("doc_search_index", "doc_search_term_parts"):
        raw.execute(f"CREATE TEMP TABLE check_{table} (LIKE {table})")
        with raw.cursor().copy(f"COPY {table} TO STDOUT (FORMAT BINARY)") as copy:
            data = b"".join(copy)
        with raw.cursor().copy(f"COPY check_{table} FROM STDIN (FORMAT BINARY)") as copy:
            copy.write(data)
        assert not raw.execute(
            f"SELECT * FROM {table} EXCEPT SELECT * FROM check_{table}").fetchall()
    cat.put_doc_headings("large", [("Updated label", 0)])
    assert ids(cat, ts, "lexeme054999continuation") == {"large"}
    raw.execute("UPDATE documents SET stable_id='renamed' WHERE stable_id='large'")
    assert ids(cat, ts, "lexeme054999continuation") == {"renamed"}
    add("renamed", "new short body")
    assert ids(cat, ts, "lexeme054999continuation") == set()
    assert not raw.execute("SELECT 1 FROM doc_search_term_parts").fetchall()


@pytest.mark.parametrize("indexed", ["full"], indirect=True)
def test_export_citation_indexes_follow_live_edges(indexed):
    from raglex.export_citation_indexes import prepare

    cat, _ts, _add = indexed
    cat.conn.execute(
        "INSERT INTO documents(stable_id,source,doc_type,title,fetched_at) VALUES "
        "('export-a','test','legislation','Act A','2026-01-01'),"
        "('export-b','test','legislation','Act B','2026-01-01'),"
        "('base','test','legislation','Base act','2026-01-01')")
    cat.conn.execute(
        "INSERT INTO relations(src_id,dst_id,relationship_type,resolution_status) "
        "VALUES ('export-a','base','consolidates','resolved')")
    cat.conn.execute(
        "INSERT INTO relations(src_id,dst_id,candidate_id,dst_anchor,resolution_status) VALUES "
        "('direct','export-a',NULL,'Art. 15','resolved'),"
        "('projected',NULL,'base','Article 15(1)','pending'),"
        "('both','base','base','Article 15(2)','resolved'),"
        "('second','export-b',NULL,'Article 15','resolved'),"
        "('other','export-b',NULL,'Article 16','resolved')")

    @contextmanager
    def opened():
        yield cat, None, None

    f = SimpleNamespace(_open=opened)
    editions = ["export-a", "export-b", *(f"export-z{n}" for n in range(115))]
    first = prepare(f, editions)
    assert first["target_count"] == 118
    assert prepare(f, reversed(editions)) == first
    # Even a large export set must leave PostgreSQL able to prove that an
    # individual bound target implies the index's partial predicate.
    from raglex.storage.catalogue import ANCHOR_INDEX_LENGTH, ANCHOR_NORM_SQL
    cat.conn.execute("SET enable_seqscan=off")
    with cat.conn.transaction():
        cat.conn.execute("DROP INDEX relations_dst_idx")
        query_plan = cat.conn.execute(
            "EXPLAIN SELECT relation_id FROM relations WHERE dst_id=? "
            f"AND left({ANCHOR_NORM_SQL}, {ANCHOR_INDEX_LENGTH}) LIKE ?",
            ["export-b", "article15%"], prepare=False).fetchall()
        assert any(first["indexes"][0] in row["QUERY PLAN"] for row in query_plan)
    cat.conn.execute("RESET enable_seqscan")
    plan = cat.conn.execute(
        "SELECT i.indisvalid, pg_get_expr(i.indpred, i.indrelid) AS predicate FROM pg_index i "
        "JOIN pg_class c ON c.oid=i.indexrelid WHERE c.relname IN (?,?) "
        "AND i.indrelid='relations'::regclass", first["indexes"]).fetchall()
    assert len(plan) == 2
    assert all(row["indisvalid"] and "'base'" in row["predicate"] for row in plan)
    prefixes = ["art15", "article15"]
    assert [r["src_id"] for r in cat.relations_to("export-a", anchor_prefixes=prefixes)] == ["direct"]
    assert [r["src_id"] for r in cat.version_inherited_mentions_for(
        "export-a", anchor_prefixes=prefixes, ranked=False)] == ["projected", "both"]
    cat.conn.execute("UPDATE relations SET dst_anchor='Article 16' WHERE src_id='direct'")
    cat.conn.execute("UPDATE relations SET dst_anchor='Article 15' WHERE src_id='other'")
    cat.conn.execute("DELETE FROM relations WHERE src_id IN ('projected','both')")
    assert cat.relations_to("export-a", anchor_prefixes=prefixes) == []
    assert cat.version_inherited_mentions_for("export-a", anchor_prefixes=prefixes) == []
    assert {r["src_id"] for r in cat.relations_to("export-b", anchor_prefixes=prefixes)} == {"second","other"}


@pytest.mark.parametrize("probe", ["bounded", "overflow", "cancelled"])
def test_year_filtered_literal_phrase_keeps_complete_scope(indexed, monkeypatch, probe):
    from psycopg.errors import QueryCanceled
    from raglex.fulltext import storage

    cat, ts, add = indexed
    add("body", "a duty of care survives this filter", source="court")
    add("heading", "the reasoning is below", headings=[("Duty of care", 0)], source="court")
    add("late", "duty of care", source="court")
    add("early", "duty of care", source="court")
    add("excluded", "duty of care", source="court")
    add("mismatch", "duty of care", source="court")
    add("other", "duty of care", source="other")
    # Identifier-derived dates are searchable even when the publisher has no date.
    cat.conn.execute("UPDATE documents SET effective_date='2025-04-01'")
    cat.conn.execute("UPDATE documents SET effective_date='2024-12-31' WHERE stable_id='early'")
    cat.conn.execute("UPDATE documents SET effective_date='2026-01-01' WHERE stable_id='late'")
    cat.conn.execute("UPDATE documents SET search_excluded=1 WHERE stable_id='excluded'")
    cat.conn.execute("UPDATE doc_search_index SET payload_hash='old' WHERE doc_id='mismatch'")
    monkeypatch.setattr(storage, "_SMALL_SCOPE_LIMIT", 1)
    if probe == "overflow":
        monkeypatch.setattr(storage, "_PHRASE_FIRST_LIMIT", 2)

    original = cat._fts_query
    routes = []
    timeouts = []

    def traced(sql, params, *, timeout_ms=15_000):
        if sql.startswith("WITH phrase_matches AS MATERIALIZED"):
            routes.append("phrase")
            timeouts.append(timeout_ms)
            if probe == "cancelled":
                raise QueryCanceled("simulate a slow phrase probe")
        elif sql.startswith("SELECT x.doc_id,x.payload_hash"):
            routes.append("ordinary")
            timeouts.append(timeout_ms)
        return original(sql, params, timeout_ms=timeout_ms)

    monkeypatch.setattr(cat, "_fts_query", traced)
    ticks = iter((10.0, 11.0))
    monkeypatch.setattr(storage, "monotonic", lambda: next(ticks))
    result = search(cat, ts, '"duty of care"', filters={
        "source": ["court"], "year_from": 2025, "year_to": 2025,
    }, maximum=2, timeout_ms=8000)
    assert not result.error and not result.truncated
    assert set(result.matched) == {"body", "heading"}
    assert result.total == result.candidates == 2
    assert routes == (["phrase"] if probe == "bounded" else ["phrase", "ordinary"])
    assert timeouts == ([4000] if probe == "bounded" else [4000, 7000])


def test_small_year_scope_avoids_global_phrase_probe(indexed, monkeypatch):
    from raglex.fulltext import storage

    cat, ts, add = indexed
    add("present", "data protection", source="court")
    add("older", "data protection", source="court")
    cat.conn.execute("UPDATE documents SET effective_date='2025-01-01' WHERE stable_id='present'")
    cat.conn.execute("UPDATE documents SET effective_date='2024-01-01' WHERE stable_id='older'")

    def unexpected(*args, **kwargs):
        pytest.fail("a one-document date scope should use the ID lookup")

    monkeypatch.setattr(storage, "_literal_phrase_candidates", unexpected)
    assert ids(cat, ts, '"data protection"', filters={"source": ["court"], "year_from": 2025}) == {
        "present"
    }


def test_undated_scoped_zero_uses_phrase_postings(indexed, monkeypatch):
    from raglex.fulltext import storage

    cat, ts, add = indexed
    add("case", "Unrelated judgment", source="court")
    plans = []
    original = storage._literal_phrase_candidates

    def traced(*args, **kwargs):
        rows = original(*args, **kwargs)
        plans.append(rows)
        return rows

    monkeypatch.setattr(storage, "_literal_phrase_candidates", traced)
    assert ids(cat, ts, '"duty of care"', filters={"source": ["court"]}) == set()
    assert plans == [[]]


def test_compound_literal_phrase_can_use_a_bounded_date_scope(indexed, monkeypatch):
    from raglex.fulltext import storage

    cat, ts, add = indexed
    add("present", "Fair balance and the margin of appreciation.", source="court")
    add("older", "Fair balance and the margin of appreciation.", source="court")
    add("one-phrase", "There is a fair balance.", source="court")
    cat.conn.execute("UPDATE documents SET effective_date='2025-01-01'")
    cat.conn.execute("UPDATE documents SET effective_date='2024-01-01' WHERE stable_id='older'")
    paths = []
    original = storage._small_document_scope

    def traced(*args, **kwargs):
        rows = original(*args, **kwargs)
        paths.append(len(rows) if rows is not None else None)
        return rows

    monkeypatch.setattr(storage, "_small_document_scope", traced)
    assert ids(cat, ts, '"fair balance" AND "margin of appreciation"',
               filters={"source": ["court"], "year_from": 2025}) == {"present"}
    assert paths == [2]


def test_jurisdiction_scope_applies_court_overrides_before_counting(indexed):
    cat, ts, add = indexed
    add("eu", "Cross-border privacy", source="gdprhub")
    add("national", "Cross-border privacy", source="gdprhub")
    add("eu-body", "Cross-border privacy", source="national")
    cat.conn.execute("UPDATE documents SET court='Court-NL' WHERE stable_id='national'")
    cat.conn.execute("UPDATE documents SET court='dpa-unassigned' WHERE stable_id='eu-body'")
    filters = {"source_or_court": {
        "sources": ["gdprhub"], "courts": [], "body_courts": [],
        "unmapped_eu_courts": True, "known_courts": ["court-nl"],
    }}
    assert ids(cat, ts, '"privacy"', filters=filters) == {"eu", "eu-body"}


@pytest.mark.parametrize("overflow", [False, True])
def test_stemmed_phrase_anchor_keeps_heading_and_overflow_membership(indexed, monkeypatch, overflow):
    from raglex.fulltext import storage

    cat, ts, add = indexed
    add("body", "His rights to an effective remedy.", source="court")
    add("heading", "The reasons follow", headings=[("Right to an effective remedy", 0)], source="court")
    add("parts", "Rights to an effective remedy.", source="court")
    add("separate", "Effective remedies.", headings=[("The right", 0)], source="court")
    add("outside", "Right to an effective remedy.", source="other")
    cat.conn.execute("UPDATE doc_search_index SET body_terms=''::tsvector WHERE doc_id='parts'")
    cat.conn.execute("INSERT INTO doc_search_term_parts (doc_id,stream,part,terms) "
                     "VALUES ('parts','body',1,to_tsvector('english','rights effective')), "
                     "('parts','body',2,to_tsvector('english','remedy'))")
    if overflow:
        monkeypatch.setattr(storage, "_STEMMED_ANCHOR_LIMIT", 1)
    plans = []
    original = storage._stemmed_phrase_candidates

    def traced(*args, **kwargs):
        rows = original(*args, **kwargs)
        plans.append(rows is None)
        return rows

    monkeypatch.setattr(storage, "_stemmed_phrase_candidates", traced)
    assert ids(cat, ts, '"right to an effective remedy"', exact=False,
               filters={"source": ["court"]}) == {"body", "heading", "parts"}
    assert plans == [overflow]
