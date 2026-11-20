"""Live report #697: inferred dates, cross-case carry-forward and pinpoint lists."""
import pytest

from raglex.citations import extract_citations
from raglex.config import Config
from raglex.core.dates import date_fields
from raglex.core.models import DocType, ExtractedVia, Record, RelationshipType, ResolutionStatus, TypedRelation
from raglex.facade import Facade, _paragraph_spans, _paragraph_spans_overlap


@pytest.fixture
def facade(tmp_path):
    return Facade(Config(data_dir=tmp_path, catalogue_path=tmp_path / 'cat.sqlite',
                         raw_dir=tmp_path / 'raw', text_dir=tmp_path / 'text',
                         settings_path=tmp_path / 'settings.json', embed_provider='local-hashing', embed_model=None))


def store(facade, sid, *, target=None, anchor=None, decision_date=None):
    text = 'Reasons discussing the cited judicial authority.'
    rels = [TypedRelation(relationship_type=RelationshipType.MENTIONS,
                          raw_citation_string='The target case', dst_id=target, dst_anchor=anchor,
                          extracted_via=ExtractedVia.STRUCTURED, resolution_status=ResolutionStatus.RESOLVED)] if target else []
    record = Record(source='eu-cellar', stable_id=sid, ecli=sid, doc_type=DocType.JUDGMENT,
                    title=sid, text=text, raw_bytes=sid.encode(), decision_date=decision_date,
                    relations=rels)
    record.ensure_payload_hash()
    with facade._open() as (cat, _rs, ts):
        cat.upsert_document(record, text_path=str(ts.put(record.payload_hash, text)))


@pytest.mark.parametrize('row,expected', [
    ({'decision_date': None, 'effective_date': '2026-12-31', 'date_provenance': 'ecli'},
     {'date': '2026', 'date_precision': 'year', 'date_inferred': True, 'date_provenance': 'ecli'}),
    ({'decision_date': '2024-12-31', 'effective_date': '2024-12-31'},
     {'date': '2024-12-31', 'date_precision': 'day', 'date_inferred': False, 'date_provenance': 'decision_date'}),
    ({}, {'date': None, 'date_precision': 'unknown', 'date_inferred': False, 'date_provenance': 'none'}),
])
def test_date_presentation_does_not_turn_a_year_sort_key_into_a_judgment_date(row, expected):
    assert date_fields(row) == expected


def test_citator_and_document_expose_date_precision(facade):
    target, citer = 'ECLI:EU:C:2020:1', 'ECLI:EU:C:2026:579'
    store(facade, target)
    store(facade, citer, target=target)
    result = facade.citing_documents(target, sort='newest', snippets=False)
    row = result['results'][0]
    assert row['date'] == '2026' and row['date_precision'] == 'year'
    assert row['date_inferred'] and row['date_provenance'] == 'ecli'
    assert 'unknown' in result['date_sort_note']
    doc = facade.get_document(citer, reader_only=True)['document']
    assert doc['decision_date'] is None
    assert doc['date'] == '2026' and doc['date_precision'] == 'year'
    # The conservative indexed year-boundary key remains available internally.
    with facade._open() as (cat, _rs, _ts):
        assert cat.get_document(citer)['effective_date'] == '2026-12-31'


@pytest.mark.parametrize('stored', ['para 69 and 70', 'paragraphs 69, 70', 'para 60 and 69',
                                   '[60], [69]', '[69]-[70]', 'para 69–70', 'para 69 to 70',
                                   'para 69‑70', 'paragraphs 60; 70', 'paras 60, 69, and 70'])
def test_paragraph_lists_and_ranges_overlap_exactly(stored):
    assert _paragraph_spans_overlap((68, 73), stored)


def test_paragraph_lists_do_not_imply_the_gaps_between_members():
    assert _paragraph_spans('paras 69 and 90') == [(69, 69), (90, 90)]
    assert not _paragraph_spans_overlap((70, 89), 'paras 69 and 90')
    assert not _paragraph_spans_overlap((68, 73), 'Article 69')
    assert not _paragraph_spans_overlap((68, 73), 'para 169 and 170')
    assert not _paragraph_spans_overlap((3, 3), 'para 3.19')


def test_sql_prefilter_does_not_drop_later_list_members_or_bare_ranges(facade):
    target = 'ECLI:EU:C:2023:537'
    store(facade, target)
    anchors = ['para 69 and 70', 'paragraphs 68, 72', '[60] and [69]', '[70]-[71]',
               'para 69–70', 'para 169 and 170', 'para 60 and 90', 'Article 69']
    for n, anchor in enumerate(anchors):
        store(facade, f'ECLI:EU:C:2024:{n + 1}', target=target, anchor=anchor)
    result = facade.document_mentions(target, anchor='[68]-[73]', snippet_docs=0)
    assert {g['src_id'] for g in result['groups']} == {f'ECLI:EU:C:2024:{n}' for n in range(1, 6)}
    separate = facade.document_mentions(target, anchor='paras 60 and 90', snippet_docs=0)
    assert {g['anchors'][0] for g in separate['groups']} == {'[60] and [69]', 'para 60 and 90'}


def test_case_discussion_breaks_an_old_statute_carry_chain():
    text = ('The Communications Act 2003, section 2, was considered earlier. '
            'The Court then considered C-184/20. Under Article 9(1) GDPR the judgment concerns sensitive data. '
            'The judgment\'s section 85 discusses the meaning of reveal.')
    cites = extract_citations(text)
    assert not [c for c in cites if c.raw.lower() == 'section 85' and c.method == 'carry_forward']


def test_a_new_statute_reference_can_start_a_fresh_chain_after_a_case():
    text = ('The Court decided C-184/20. The Communications Act 2003 applies here. '
            'Under section 85 the position is different.')
    assert any(c.raw.lower() == 'section 85' and c.candidate_id == 'ukpga/2003/21'
               for c in extract_citations(text))


def test_explicit_that_act_remains_valid_across_a_case_discussion():
    text = ('The Communications Act 2003 applies. The Court decided C-184/20. '
            'Section 85 of that Act is the provision in question.')
    assert any(c.raw.lower() == 'section 85' and c.candidate_id == 'ukpga/2003/21'
               for c in extract_citations(text))


def test_source_declared_year_precision_is_retained():
    fields = date_fields({'decision_date': '2016-01-01', 'meta_json': '{"date_precision":"year"}'})
    assert fields['date'] == '2016' and fields['date_precision'] == 'year'
    assert fields['date_inferred'] and fields['date_provenance'] == 'source_year'


def test_case_discussion_does_not_break_unambiguous_article_carry_forward():
    text = ('Directive 95/46 remains relevant (judgment C-597/19, EU:C:2021:492, paragraph 107). '
            'Article 4(1) requires interpretation.')
    assert any(c.raw.startswith('Article 4') and c.candidate_id == '31995L0046'
               for c in extract_citations(text))
