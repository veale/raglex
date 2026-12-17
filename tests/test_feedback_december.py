"""Regressions for the December live retrieval reports."""

import pytest

from raglex.config import Config
from raglex.facade import Facade, _targeted_at_ris
from raglex.core.models import DocType, Record
from raglex.storage import Catalogue
from raglex.storage.catalogue import FtsQueryError, _apply_filters
from raglex.fulltext import index as fts
from raglex.adapters.nl_rechtspraak import parse_content


def facade_at(tmp_path):
    return Facade(Config(data_dir=tmp_path, catalogue_path=str(tmp_path / 'c.sqlite'),
                         raw_dir=tmp_path / 'raw', text_dir=tmp_path / 'text',
                         settings_path=tmp_path / 'settings.json',
                         embed_provider='local-hashing', embed_model=None))


@pytest.mark.parametrize('courts, expected', [
    (['UK Supreme Court'], {'uksc'}),
    (['House of Lords'], {'ukhl'}),
    (['UK Supreme Court', 'House of Lords'], {'uksc', 'ukhl'}),
    (['UKSC'], {'uksc'}),
    (['Not a court'], set()),
])
def test_court_filter_precedes_pagination_and_counts(tmp_path, monkeypatch, courts, expected):
    f = facade_at(tmp_path)
    with f._open() as (cat, rs, ts):
        for i, court in enumerate(['ewca', 'uksc', 'ukhl']):
            record = Record(source='uk-caselaw', stable_id=f'case-{i}',
                            doc_type=DocType.JUDGMENT, court=court,
                            text='Current Legal Problems', raw_bytes=court.encode())
            record.ensure_payload_hash()
            cat.upsert_document(record)
            ts.put(record.payload_hash, record.text)

    def candidates(self, query, *, filters, limit):
        sql, params = _apply_filters('SELECT d.stable_id AS doc_id FROM documents d WHERE 1=1', [], filters)
        return [dict(row, rank=1, char_start=0) for row in self.conn.execute(sql + ' ORDER BY d.stable_id LIMIT ?', params + [limit])]

    monkeypatch.setattr(Catalogue, 'fts_search', candidates)
    monkeypatch.setattr(Catalogue, 'fts_total', lambda *a, **k: pytest.fail('exact count needs no second scan'))
    result = f.freetext_search('"Current Legal Problems"', court=courts, limit=1, with_network=False)
    assert result['total'] == len(expected)
    assert {row['value'] for row in result['facets']['court']} == expected
    assert len(result['items']) == min(1, len(expected))
    if expected:
        assert result['items'][0]['court'] in expected


def test_timeout_is_an_error_not_an_empty_search_answer():
    class Slow:
        def fts_search(self, *args, **kwargs):
            raise FtsQueryError('canceling statement due to statement timeout')
    result = fts.search(Slow(), None, '"independent of" OR "act independently"')
    assert result.error and 'time budget' in result.error
    assert not result.hits


def test_eurlex_treaty_articles_are_bounded_by_their_wrappers():
    from raglex.formats.eurlex_html import parse_eurlex_html

    parsed = parse_eurlex_html(b"""<html><body><div class="content">
    <div id="165"><p class="ti-art">Article 165</p><p>Education cooperation.</p></div>
    <div id="166"><p class="ti-art">Article 166</p><p>Vocational training.</p></div>
    <table><tr><td><p>Article 165</p></td></tr></table>
    </div></body></html>""")
    assert [s.label for s in parsed.segments] == ["Article 165", "Article 166"]
    assert parsed.text.count("Education cooperation.") == 1
    assert "Vocational training." not in parsed.text[:parsed.segments[0].char_end]
    assert "Vocational training." in parsed.text[parsed.segments[1].char_start:]


def test_word_generated_eurlex_proposal_reads_native_article_styles(tmp_path):
    from raglex.formats.eurlex_html import parse_eurlex_html

    parsed = parse_eurlex_html(b"""<html><title>publisher.docx</title><body>
    <p class="Titreobjet">Proposal for a Regulation on online safety</p>
    <p>Explanatory memorandum.</p>
    <p class="Titrearticle">Article 34 - Competences, Supervision and Enforcement</p>
    <p>Article 34 of Regulation 2022/2065 applies.</p>
    <p>1. First numbered paragraph.</p><p>2. Distinct operative provision.</p>
    <p class="Titrearticle">Article 35 - Expedited procedure</p>
    <p>Next provision.</p>
    <p class="Fichefinanciretitre">LEGISLATIVE FINANCIAL STATEMENT</p><p>Financial details.</p>
    </body></html>""")
    assert parsed.title == "Proposal for a Regulation on online safety"
    intro, article, next_article, finances = parsed.segments
    assert intro.kind == finances.kind == "block"
    assert "Explanatory memorandum." in parsed.text[intro.char_start:intro.char_end]
    assert article.label.startswith("Article 34")
    assert "2. Distinct operative provision." in parsed.text[article.char_start:article.char_end]
    assert next_article.label.startswith("Article 35")
    facade = facade_at(tmp_path)
    with facade._open() as (cat, _rs, ts):
        record = Record(source="eu-preparatory", stable_id="52026PC0681",
                        doc_type=DocType.PREPARATORY, text=parsed.text, raw_bytes=b"proposal")
        record.ensure_payload_hash()
        cat.upsert_document(record)
        ts.put(record.payload_hash, parsed.text)
        ts.put_segments(record.payload_hash, parsed.segments)
    result = facade.get_provision(record.stable_id, label="Article 34(2)", context=0)
    assert result["segments"][0]["text"] == "2. Distinct operative provision."
    assert result.get("anchor_exact") is not False


def test_dutch_numbered_group_is_one_real_paragraph_and_keeps_all_text():
    xml = b'''<root><uitspraak><para>Header</para><section>
    <title><nr>4</nr>Assessment</title><paragroup><nr>4.33.</nr>
    <para>First sentence.</para><para>Second <emphasis>sentence</emphasis>.</para>
    <blockquote><para>1. A quoted list.</para></blockquote></paragroup>
    <paragroup><nr>4.34.</nr><para>Next paragraph.</para></paragroup>
    </section></uitspraak></root>'''
    parsed = parse_content(xml)
    assert [s.label for s in parsed.segments] == ['block 1', '4 Assessment', 'para 4.33', 'para 4.34']
    segment = parsed.segments[2]
    text = parsed.text[segment.char_start:segment.char_end]
    assert 'First sentence.' in text and 'Second sentence' in text and '1. A quoted list.' in text
    assert parsed.segments[0].kind == 'block'


def test_stored_dutch_xml_can_be_reparsed_without_refetch(tmp_path):
    f = facade_at(tmp_path)
    raw = b'<root xmlns="http://www.rechtspraak.nl/schema/rechtspraak-1.0"><uitspraak><paragroup><nr>4.33.</nr><para>Real paragraph.</para></paragroup><para>Unnumbered.</para></uitspraak></root>'
    with f._open() as (cat, rs, ts):
        record = Record(source='nl-rechtspraak', stable_id='ECLI:NL:TEST:2026:1',
                        doc_type=DocType.JUDGMENT, raw_bytes=raw, raw_ext='xml')
        record.ensure_payload_hash()
        rs.put(raw, 'xml')
        path = rs.path_for(record.payload_hash, 'xml')
        cat.upsert_document(record, raw_path=str(path))
    assert f.reparse_document(stable_id=record.stable_id)['reparsed']
    body = f.document_body(record.stable_id)
    assert body['segments'][0]['label'] == 'para 4.33'
    assert f.get_provision(stable_id=record.stable_id, label='4.33')['segments']


@pytest.mark.parametrize('citation,source', [('6 Ob 228/24h','at-justiz'), ('Ra 2020/04/0123','at-vwgh')])
def test_austrian_dockets_are_routable_and_have_ris_links(tmp_path, citation, source):
    f = facade_at(tmp_path)
    result = f.lookup(citation=citation, autofetch=False)
    assert result['jurisdiction'] == 'Austria'
    assert result['routable']
    assert result['external_links'][0]['site'] == 'ris'
    adapter = _targeted_at_ris(result['candidate'])
    assert adapter.source == source
    assert adapter.document_type == 'entscheidungstext'
    assert adapter.ids == [result['candidate'].split(':', 3)[3]]


def test_missing_eu_recitals_are_a_holding_gap(tmp_path):
    f = facade_at(tmp_path)
    with f._open() as (cat, rs, ts):
        record = Record(source='eu-legislation', stable_id='02005L0029-20260927',
                        doc_type=DocType.LEGISLATION, text='Operative text only.', raw_bytes=b'operative')
        record.ensure_payload_hash()
        cat.upsert_document(record)
        ts.put(record.payload_hash, record.text)
    result = f.lookup(citation=record.stable_id, autofetch=False, cited_by=False, similar=False)
    assert result['recitals']['status'] == 'not_held'


def test_lookup_retries_official_acquisition_for_metadata_only_node(tmp_path, monkeypatch):
    f = facade_at(tmp_path)
    sid = '32005L0029'
    with f._open() as (cat, rs, ts):
        cat.upsert_document(Record(source='eu-legislation', stable_id=sid,
                                   doc_type=DocType.LEGISLATION))
    attempts = []

    def acquire(**kwargs):
        attempts.append(kwargs)
        with f._open() as (cat, rs, ts):
            record = Record(source='eu-legislation', stable_id=sid,
                            doc_type=DocType.LEGISLATION,
                            text='Recovered official original.', raw_bytes=b'official')
            record.ensure_payload_hash()
            cat.upsert_document(record)
            ts.put(record.payload_hash, record.text)
        return {'resolved': True, 'document': sid, 'stored': 1}

    monkeypatch.setattr(f, 'harvest_reference', acquire)
    first = f.lookup(citation=sid, original=True, cited_by=False, similar=False)
    assert first['text_available'] and len(attempts) == 1
    f.lookup(citation=sid, original=True, cited_by=False, similar=False)
    assert len(attempts) == 1


def test_appeal_report_cannot_precede_its_neutral_decision():
    from raglex.citations.parallel import ClusterIndex, Occurrence, adjacency_groups

    text = '[2004] UKHL 22; [2003] QB 633'
    occurrences = [Occurrence('[2004] UKHL 22', 0, 14, 'ukhl/2004/22'),
                   Occurrence('[2003] QB 633', 16, len(text))]
    assert adjacency_groups(text, occurrences) == []
    clusters = ClusterIndex()
    clusters.add('[2004] ukhl 22', neutral='ukhl/2004/22')
    clusters.add('[2003] qb 633')
    assert not clusters.union('[2004] ukhl 22', '[2003] qb 633')


def test_recital_returns_to_directive_after_incidental_convention_reference():
    from raglex.citations import extract_citations

    text = ('Directive 95/46/EC applies. Its recital mentions Article 8 of the European Convention. '
            'Recital 27 provides for manual processing. Article 2 defines processing. '
            'Article 3 specifies scope. Article 23 provides compensation.')
    citations = extract_citations(text)
    for raw in ['Recital 27', 'Article 2', 'Article 3', 'Article 23']:
        hit = next(c for c in citations if c.raw == raw)
        assert hit.candidate_id == '31995L0046'


def test_bailii_reparse_keeps_quoted_numbers_inside_real_paragraph(tmp_path):
    f = facade_at(tmp_path)
    raw = b'<ol><li value="1">First.</li><li value="2">Second.</li><li value="3">Third.</li></ol><blockquote>101. Quoted paragraph.</blockquote><ol><li value="4">Fourth.</li></ol>'
    sid = 'ewca/civ/2007/262'
    with f._open() as (cat, rs, ts):
        record = Record(source='uk-caselaw', stable_id=sid, doc_type=DocType.JUDGMENT,
                        raw_bytes=raw, raw_ext='html', extra={'imported':'bailii-parquet'})
        record.ensure_payload_hash()
        rs.put(raw, 'html')
        cat.upsert_document(record, raw_path=str(rs.path_for(record.payload_hash,'html')))
    assert f.reparse_document(stable_id=sid)['reparsed']
    body = f.document_body(sid)
    assert [s['label'] for s in body['segments']] == ['para 1','para 2','para 3','para 4']


def test_ambiguous_us_citation_returns_candidates_without_choosing(tmp_path, monkeypatch):
    from raglex.adapters.courtlistener import CourtListenerAdapter
    adapter = CourtListenerAdapter(token='test', ids=['60 F.2d 737'])
    clusters = [{'id':1542549, 'case_name':'The T.J. Hooper', 'absolute_url':'/opinion/1542549/the-tj-hooper/'},
                {'id':6955350, 'case_name':'New England Coal & Coke Co.', 'absolute_url':'/opinion/6955350/companion/'}]
    assert list(adapter._stubs_from_lookup({'status':300, 'clusters':clusters})) == []
    assert len(adapter.ambiguous_candidates) == 2
    f = facade_at(tmp_path)
    monkeypatch.setattr(f, 'harvest_reference', lambda **kwargs: {
        'error':'ambiguous citation', 'candidates':adapter.ambiguous_candidates})
    result = f.lookup(citation='60 F.2d 737')
    assert not result['held'] and result['ambiguous']
    assert result['candidates'][0]['title'] == 'The T.J. Hooper'
    assert 'Choose' in result['note']
