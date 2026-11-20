import pytest

from raglex.adapters.bailii_parquet import parse_parquet_row
from raglex.citations.eu_identity import bailii_case_identity
from raglex.config import Config
from raglex.core.models import DocType, Record
from raglex.facade import Facade


@pytest.fixture
def facade(tmp_path):
    return Facade(Config(data_dir=tmp_path, catalogue_path=tmp_path / 'cat.sqlite',
                         raw_dir=tmp_path / 'raw', text_dir=tmp_path / 'text',
                         settings_path=tmp_path / 'settings.json', embed_provider='local-hashing', embed_model=None))


def store(facade, sid, *, bailii=False, opinion=False, ecli=None, celex=None, title='Lindqvist'):
    slug = 'euecj/2025/c42124_o' if opinion else 'euecj/2003/c10101'
    text = 'OPINION OF ADVOCATE GENERAL\nEMILIOU\n' if opinion else 'JUDGMENT OF THE COURT\n'
    text += '1. The official text and its reasons are long enough to constitute a real judicial document. ' * 4
    html = f'<p>{text}</p>'.encode()
    rec = Record(source='eu-cellar', stable_id=sid, ecli=ecli,
                 doc_type=DocType.JUDGMENT if bailii else DocType.OPINION if opinion else DocType.JUDGMENT,
                 title=title, text=text, raw_bytes=html, raw_ext='html',
                 landing_url=f'https://www.bailii.org/eu/cases/EUECJ/{slug.split("/",1)[1]}.html' if bailii
                 else f'https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:{celex}',
                 extra={'imported': 'bailii-parquet'} if bailii else {'celex': celex, 'format': 'eurlex-html'})
    rec.ensure_payload_hash()
    with facade._open() as (cat, rs, ts):
        raw_hash = rs.put(html, ext='html')
        cat.upsert_document(rec, raw_path=str(rs.path_for(raw_hash, 'html')),
                            text_path=str(ts.put(rec.payload_hash, text)))
        if celex:
            cat.put_alias(celex.casefold(), sid)
    return rec


def test_parses_own_ecli_and_opinion_role_regardless_of_attribute_order():
    html = '<meta content="EU:C:2025:928" name="ECLI"><p>OPINION OF ADVOCATE GENERAL</p>' + '<p>Reasons.</p>' * 30
    p = parse_parquet_row({'path': '/eu/cases/EUECJ/2025/C42124_O.html', 'html_content': html})
    assert p.ecli == 'ECLI:EU:C:2025:928'
    assert p.primary_id == p.ecli
    assert p.doc_type == 'opinion'
    assert p.celex == '62024CC0421'


def test_identifies_docket_without_confusing_judgment_opinion_order_or_cited_ecli():
    assert bailii_case_identity('euecj/2003/c10101')['celex'] == '62001CJ0101'
    assert bailii_case_identity('euecj/2003/c10101_o')['celex'] == '62001CC0101'
    assert bailii_case_identity('euecj/2003/c10101_co')['celex'] == '62001CO0101'
    assert bailii_case_identity('euecj/1990/c1889')['celex'] == '61989CJ0018'
    assert bailii_case_identity('euecj/2021/c28221p_r_co')['celex'] is None
    assert bailii_case_identity('euecj/2003/c10101', html='<p>Citing ECLI:EU:C:2002:513</p>')['ecli'] is None
    assert bailii_case_identity('uksc/2025/1') == {}


def test_repair_preserves_rendition_but_search_and_bookmarks_prefer_official(facade):
    official = store(facade, 'ECLI:EU:C:2003:596', ecli='ECLI:EU:C:2003:596', celex='62001CJ0101')
    secondary = store(facade, 'euecj/2003/c10101', bailii=True)
    preview = facade.repair_eu_case_copies()
    assert preview['redirected'] == 1
    with facade._open() as (cat, _rs, _ts):
        assert cat.get_document(secondary.stable_id)['search_excluded'] == 0
    result = facade.repair_eu_case_copies(apply=True)
    assert result['redirected'] == 1 and not result['failures']
    with facade._open() as (cat, _rs, _ts):
        archived = cat.get_document(secondary.stable_id)
        assert archived['payload_hash'] == secondary.payload_hash
        assert archived['search_excluded'] == 1
        assert cat.get_document(official.stable_id)['payload_hash'] == official.payload_hash
        assert secondary.stable_id in cat.document_identity_ids(official.stable_id)
        assert cat.find_document_id(official.stable_id) == official.stable_id
        assert cat.find_existing([official.stable_id])[official.stable_id] == official.stable_id
        assert [r['stable_id'] for r in cat.search_documents(query='Lindqvist')] == [official.stable_id]
    assert facade.canonical_read_target(secondary.stable_id)['stable_id'] == official.stable_id
    assert facade.repair_eu_case_copies(apply=True)['changes'] == []


def test_does_not_merge_ag_opinion_with_judgment_of_the_same_case(facade):
    store(facade, 'ECLI:EU:C:2024:123', ecli='ECLI:EU:C:2024:123', celex='62024CJ0421')
    sid = 'ECLI:EU:C:2025:928'
    store(facade, sid, bailii=True, opinion=True)
    result = facade.repair_eu_case_copies(apply=True)
    assert result['classified'] == 1 and result['redirected'] == 0
    with facade._open() as (cat, _rs, _ts):
        row = cat.get_document(sid)
        assert row['doc_type'] == 'opinion'
        assert row['search_excluded'] == 0
        assert cat.document_meta(sid)['celex'] == '62024CC0421'


def test_same_name_alone_never_proves_a_duplicate(facade):
    store(facade, 'ECLI:EU:C:2003:999', ecli='ECLI:EU:C:2003:999', celex='62001CJ0999')
    store(facade, 'euecj/2003/c10101', bailii=True)
    result = facade.repair_eu_case_copies(apply=True)
    assert result['redirected'] == 0


def test_future_bailii_import_matches_official_celex_and_never_replaces_it(facade):
    official = store(facade, 'ECLI:EU:C:2003:596', ecli='ECLI:EU:C:2003:596', celex='62001CJ0101')
    parsed = parse_parquet_row({'path': '/eu/cases/EUECJ/2003/C10101.html',
                                'title': 'Lindqvist', 'html_content': '<p>Another rendition.</p>' * 30})
    stats = dict(imported=0, superseded=0, secondary=0, enriched=0, stub=0, skipped=0, aliases=0)
    with facade._open() as (cat, rs, ts):
        facade._ingest_bailii_row(cat, rs, ts, parsed=parsed, raw_bytes=b'<p>Another rendition</p>', st=stats, files=[])
        cat.commit()
        assert cat.get_document(parsed.slug) is None
        assert cat.get_document(official.stable_id)['payload_hash'] == official.payload_hash
        assert cat.get_alias(parsed.slug) == official.stable_id


def test_cancellation_does_not_start_a_publisher_fetch(facade, monkeypatch):
    store(facade, 'ECLI:EU:C:2025:928', bailii=True, opinion=True)
    monkeypatch.setattr(facade, '_refresh_bailii_eu_case', lambda *a, **kw: pytest.fail('Fetched after cancellation'))
    result = facade.repair_eu_case_copies(apply=True, fetch_official=True, cancel_check=lambda: True)
    assert result['examined'] == 0 and result['cancelled']


def test_repair_cursor_resumes_after_durable_classification(facade):
    store(facade, 'ECLI:EU:C:2025:928', bailii=True, opinion=True)
    store(facade, 'ECLI:EU:C:2003:596', ecli='ECLI:EU:C:2003:596', celex='62001CJ0101')
    store(facade, 'euecj/2003/c10101', bailii=True)
    events = []
    first = facade.repair_eu_case_copies(apply=True, limit=1, on_progress=lambda **kw: events.append(kw))
    assert first['next_after_stable_id'] == 'ECLI:EU:C:2025:928'
    assert events[-1]['_checkpoint']['after_stable_id'] == first['next_after_stable_id']
    second = facade.repair_eu_case_copies(apply=True, after_stable_id=first['next_after_stable_id'])
    assert second['redirected'] == 1 and second['examined'] == 1


def test_official_fetch_identity_failure_never_advances_repair_cursor(facade, monkeypatch):
    from raglex.adapters.eu_cellar import EUCellarAdapter
    from raglex.core.models import Stub
    sid = 'ECLI:EU:C:2025:928'
    old = store(facade, sid, bailii=True, opinion=True)
    monkeypatch.setattr(EUCellarAdapter, 'discover', lambda *a, **kw: iter([
        Stub(stable_id='ECLI:EU:C:2025:999', hints={'celex': '62024CC0421'})]))
    result = facade.repair_eu_case_copies(apply=True, fetch_official=True)
    assert result['failures'] and result['next_after_stable_id'] == ''
    with facade._open() as (cat, _rs, _ts):
        assert cat.get_document(sid)['payload_hash'] == old.payload_hash
        assert cat.get_document(sid)['doc_type'] == 'judgment'
