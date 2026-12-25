import asyncio
from datetime import date

import pytest

from raglex.config import Config
from raglex.core.models import DocType, Record, Segment
from raglex.facade import Facade
from raglex.mcp_server import build_server
from raglex.provision_requests import normalize_pinpoints
from raglex.storage import TextStore


@pytest.fixture
def f(tmp_path):
    return Facade(Config(data_dir=tmp_path, catalogue_path=tmp_path/'cat.sqlite',
                         raw_dir=tmp_path/'raw', text_dir=tmp_path/'text',
                         settings_path=tmp_path/'settings.json', embed_provider='local-hashing', embed_model=None))


def seed(f, sid='32016R0679', blocks=None, source='eu-legislation', title='General Data Protection Regulation'):
    blocks = blocks or [('Recital 41','Law must be clear and precise.'),
                        ('Recital 42','This is deliberately not selected.'),
                        ('Recital 45','Processing must have a lawful basis.'),
                        ('Article 5','Principles relating to processing.'),
                        ('Article 6','Processing shall be lawful only if a condition applies.'),
                        ('Article 7','Conditions for consent.'), ('Article 8','Children and consent.')]
    text = '\n\n'.join(body for _, body in blocks)
    segs, start = [], 0
    for label, body in blocks:
        segs.append(Segment(label, start, start+len(body), kind='recital' if label.startswith('Recital') else 'article'))
        start += len(body)+2
    rec = Record(source=source, stable_id=sid, doc_type=DocType.LEGISLATION, title=title,
                 decision_date=date(2016,4,27), text=text, raw_bytes=text.encode(),
                 landing_url='https://example.org/'+sid)
    rec.ensure_payload_hash()
    with f._open() as (cat, _, ts):
        cat.upsert_document(rec, text_path=str(ts.put(rec.payload_hash,text)))
        ts.put_segments(rec.payload_hash,segs)
    return rec


def labels(entry):
    return [segment['label'] for segment in entry['passage'].get('segments', []) if segment.get('focus')]


def test_reported_gdpr_mixed_selection_reads_body_once_and_no_graph(f, monkeypatch):
    rec = seed(f)
    reads = []
    get = TextStore.get
    def read(self, digest):
        reads.append(digest)
        return get(self, digest)
    monkeypatch.setattr(TextStore,'get',read)
    monkeypatch.setattr(f,'get_document',lambda *a: pytest.fail('built the full citator page for a quote selection'))
    result = f.lookup(citation='GDPR', pincite=['Article 6','Recital 41','Recital 45'], context=0,
                      cited_by=False, similar=False, autofetch=False)
    assert result['held'] and result['complete']
    assert [labels(e) for e in result['passages']] == [['Article 6'],['Recital 41'],['Recital 45']]
    assert all(e['status']=='ok' for e in result['passages'])
    assert reads == [rec.payload_hash]
    assert 'citing' not in result and 'similar' not in result
    assert result['url'] == 'https://example.org/32016R0679'


def test_two_numeric_pinpoints_are_separate_and_explicit_ranges_are_inclusive(f):
    seed(f, blocks=[('para 1','One.'),('para 2','Two.'),('para 3','Three.'),('para 4','Four.')])
    selection = f.lookup(citation='32016R0679',pincite=[1,4],context=0,autofetch=False)
    assert [labels(e) for e in selection['passages']] == [['para 1'],['para 4']]
    ranged = f.lookup(citation='32016R0679',pincite='[1]-[4]',context=0,autofetch=False,cited_by=False,similar=False)
    assert [s['label'] for s in ranged['passage']['segments']] == ['para 1','para 2','para 3','para 4']


@pytest.mark.parametrize('pinpoint', ['Articles 6-8','Article6–Article8','Articles 6—8'])
def test_explicit_article_ranges(f, pinpoint):
    seed(f)
    result = f.get_provisions('32016R0679',labels=[pinpoint],context=0)
    assert result['complete'] and labels(result['passages'][0]) == ['Article 6','Article 7','Article 8']


def test_missing_and_reversed_range_endpoints_are_not_a_partial_quote(f):
    seed(f)
    result=f.get_provisions('32016R0679',labels=['Articles 6-99','Articles 8-6','Article 6'],context=0)
    assert not result['complete']
    assert [e['status'] for e in result['passages']] == ['not_found','not_found','ok']
    assert all(not e['passage'].get('segments') for e in result['passages'][:2])


def test_missing_provision_and_parent_only_do_not_erase_success(f):
    seed(f)
    result=f.lookup(citation='GDPR',pincite=['Article 99','Article 6(99)','Recital 45'],context=0,autofetch=False)
    assert not result['complete']
    assert [e['status'] for e in result['passages']] == ['not_found','parent_only','ok']
    assert result['passages'][1]['passage']['anchor_exact'] is False
    assert result['passages'][2]['passage']['segments'][0]['text']=='Processing must have a lawful basis.'


def test_batch_across_laws_with_one_missing_and_one_invalid_request(f):
    seed(f)
    seed(f, sid='ukpga/2018/12',source='uk-legislation',title='Data Protection Act 2018',blocks=[('Section 10','Conditions for processing special categories of personal data.')])
    result=f.lookup_many([{'citation':'GDPR','pincite':['Article 6','Recital 45']},
                          {'citation':'ukpga/2018/12','pincite':'Section 10'},
                          {'citation':'unknown/test/law','pincite':['Article 1']},
                          {'citation':'GDPR','pincite':[]}])
    assert not result['complete']
    assert [r['request_index'] for r in result['results']]==[0,1,2,3]
    assert [r['status'] for r in result['results']]==['ok','ok','not_held','error']
    assert labels(result['results'][1]['result']['passages'][0])==['Section 10']
    assert result['results'][2]['request']['pincite']==['Article 1']


def test_shared_budget_omits_whole_passage_and_keeps_smaller_later_quote(f):
    seed(f,blocks=[('Article 6','A'*2100),('Recital 41','A shorter recital.')])
    result=f.lookup_many([{'citation':'GDPR','pincite':['Article 6','Recital 41']}],max_chars=2000)
    answer=result['results'][0]['result'];first,last=answer['passages']
    assert result['text_chars']==len('A shorter recital.') and not result['complete']
    assert first['status']=='omitted' and first['required_chars']==2100
    assert 'text' not in first['passage']['segments'][0]
    assert last['passage']['segments'][0]['text']=='A shorter recital.'
    # Budgeting a reply must not alter held text or poison later reads.
    assert len(f.get_provision('32016R0679',label='Article 6',context=0)['segments'][0]['text'])==2100


def test_global_budget_is_shared_across_authorities(f):
    seed(f,blocks=[('Article 6','A'*1500)])
    seed(f,sid='ukpga/2018/12',source='uk-legislation',blocks=[('Section 10','B'*1500)])
    result=f.lookup_many([{'citation':'GDPR','pincite':'Article 6'},
                          {'citation':'ukpga/2018/12','pincite':'Section 10'}],max_chars=2000)
    assert [r['status'] for r in result['results']]==['ok','incomplete']
    assert result['text_chars']==1500


@pytest.mark.parametrize('value',[[],['Article 6']*51,True,-1,[''],['Article 6',None]])
def test_invalid_pinpoint_shapes_are_clear_errors(value):
    with pytest.raises(ValueError):normalize_pinpoints(value)


def test_batch_limits_are_checked_before_retrieval(f,monkeypatch):
    monkeypatch.setattr(f,'lookup',lambda **k:pytest.fail('retrieved an invalid batch'))
    for requests in [[],[{'citation':'GDPR'}]*21,[{'citation':'GDPR','pincite':['Article 6']*50},{'citation':'GDPR'}]]:
        with pytest.raises(ValueError):f.lookup_many(requests)
    with pytest.raises(ValueError):f.lookup_many([{'citation':'GDPR'}],max_chars=120001)


def test_inherited_recitals_are_loaded_once_and_keep_provenance(f,monkeypatch):
    seed(f,sid='02016R0679-20250101',blocks=[('Article 6','Consolidated legal text.')])
    calls=[]
    def inherited(*args,**kwargs):
        calls.append(True)
        return {'text':'Recital one.\n\nRecital two.','segments':[
            {'label':'Recital 41','kind':'recital','level':0,'char_start':0,'char_end':12},
            {'label':'Recital 45','kind':'recital','level':0,'char_start':14,'char_end':26}],
            'source_stable_id':'32016R0679','source_title':'GDPR','source_url':'https://example.org/original',
            'base_stable_id':'32016R0679','source_is_base_act':True,'unchanged':True,'virtual':True,'note':'Inherited unchanged.'}
    monkeypatch.setattr(f,'_inherited_recitals',inherited)
    result=f.get_provisions('02016R0679-20250101',labels=['Article 6','Recital 41','Recital 45'],context=0)
    assert result['complete'] and len(calls)==1
    assert result['passages'][1]['passage']['inherited_recitals']['source_stable_id']=='32016R0679'
    assert result['passages'][1]['passage']['segments'][0]['inherited']


def unwrap(result):
    import json
    if hasattr(result, 'content'):
        structured = getattr(result, 'structured_content', None)
        if isinstance(structured, dict):
            return structured.get('result', structured)
        return json.loads(result.content[0].text)
    return result[1] if isinstance(result, tuple) else result


def test_mcp_accepts_reported_payload_and_exposes_typed_cross_law_batch(f):
    seed(f)
    server=build_server(f.config)
    result=unwrap(asyncio.run(server.call_tool('lookup',{'citation':'GDPR','pincite':['Article 6','Recital 41','Recital 45'],
                                                         'context':0,'cited_by':False,'similar':False,'autofetch':False})))
    assert result['complete'] and len(result['passages'])==3
    result=unwrap(asyncio.run(server.call_tool('lookup_many',{'requests':[{'citation':'GDPR','pincite':['Article 6','Recital 45']}]})))
    assert result['complete']
    tools={tool.name:tool for tool in asyncio.run(server.list_tools())}
    assert 'requests' in tools['lookup_many'].input_schema['properties']


def test_mcp_get_provision_accepts_separate_labels(f):
    seed(f)
    result=unwrap(asyncio.run(build_server(f.config).call_tool('get_provision',
                     {'stable_id':'32016R0679','label':['Article 6','Recital 45'],'context':0})))
    assert result['complete'] and len(result['passages'])==2


def test_selection_defaults_to_exact_units_and_metadata_is_not_repeated(f):
    seed(f)
    result=f.lookup(citation='GDPR',pincite=['Article 6','Recital 45'],autofetch=False)
    assert [labels(e) for e in result['passages']]==[['Article 6'],['Recital 45']]
    assert all(len(e['passage']['segments'])==1 for e in result['passages'])
    assert all('title' not in e['passage'] and 'oscola' not in e['passage'] for e in result['passages'])
    assert result['oscola'] and result['url']


def test_unavailable_historical_text_is_an_incomplete_batch(f,monkeypatch):
    seen=[]
    def lookup(**request):
        seen.append(request)
        return {'held':True,'point_in_time':{'unavailable':'Historical version not held'},'passages':[]}
    monkeypatch.setattr(f,'lookup',lookup)
    result=f.lookup_many([{'citation':'ukpga/2018/12','pincite':'Section 10','as_at':'2020-01-01','original':True}])
    assert not result['complete'] and result['results'][0]['status']=='incomplete'
    assert seen[0]['as_at']=='2020-01-01' and seen[0]['original'] is True


def test_contextual_errors_do_not_return_an_empty_quote(f):
    seed(f)
    with pytest.raises(ValueError,match='context'):f.get_provisions('32016R0679',labels=['Article 6'],context=-1)
    with pytest.raises(ValueError,match='context'):f.get_provision('32016R0679',label='Article 6',context=-1)


def test_fractional_paragraph_ranges_do_not_match_integer_parent(f):
    seed(f,blocks=[('para 3','Parent.'),('para 3.1','First.'),('para 3.2','Second.'),('para 3.3','Third.')])
    result=f.get_provisions('32016R0679',labels=['paras 3.1-3.3','para 3'],context=0)
    assert result['complete']
    assert labels(result['passages'][0])==['para 3.1','para 3.2','para 3.3']
    assert labels(result['passages'][1])==['para 3']


def test_legislative_range_does_not_report_first_articles_citers_as_whole_range(f,monkeypatch):
    seed(f)
    monkeypatch.setattr(f,'citing_documents',lambda *a,**k:pytest.fail('used single-anchor counts for a range'))
    result=f.lookup(citation='GDPR',pincite='Articles 6-8',context=0,cited_by=True,similar=False,autofetch=False)
    assert [s['label'] for s in result['passage']['segments']]==['Article 6','Article 7','Article 8']
    assert result['citing']['not_expanded']


@pytest.mark.parametrize('h,i,ii', [('(h)', '(i)', '(ii)'), ('h)', 'i)', 'ii)')])
def test_eu_subdivision_matches_roman_enumerator_inside_point_h(f, h, i, ii):
    body = f"1. Scope\n(g) previous\n{h} rule\n{i} first\n{ii} second\n2. Other"
    seed(f, blocks=[('Article 5', body)])
    result = f.get_provision('32016R0679', label='Article 5(1)(h)(i)', context=0)
    assert result['segments'][0]['text'] == f'{i} first'
    assert result.get('anchor_exact', True)
    missing = f.get_provision('32016R0679', label='Article 5(1)(h)(iii)', context=0)
    assert not missing['anchor_exact']


def test_omission_marks_are_not_an_exact_quote(f):
    sid = 'european/regulation/2016/0679'
    seed(f, sid=sid, blocks=[('Article 22', '. . . . . .')], source='uk-legislation')
    seed(f)
    result = f.lookup(citation='UK GDPR', pincite='Article 22', context=0,
                      cited_by=False, similar=False, autofetch=False)
    assert result['stable_id'] == sid
    assert result['passage']['anchor_exact'] is False
    assert 'omission' in result['passage']['anchor_note']


def test_scalar_lookup_skips_unused_reverse_citation_panels(f, monkeypatch):
    from raglex.storage import Catalogue

    seed(f)
    def panel(*args, **kwargs):
        pytest.fail("lookup built an unused citation panel")
    monkeypatch.setattr(Catalogue, 'inherited_mentions_for', panel)
    monkeypatch.setattr(Catalogue, 'top_citing_edges', panel)
    monkeypatch.setattr(f, '_treatment_cue_rollup', panel)
    result = f.lookup(citation='GDPR', similar=False, autofetch=False)
    assert result['cited_by']['stats']['documents'] == 0
    assert result['cited_by_count_basis'] == 'direct_and_version_family'
    pinned = f.lookup(citation='GDPR', pincite='Article 6', similar=False, autofetch=False)
    assert pinned['citing']['total'] == 0
    monkeypatch.setattr(f, '_lookup_citer_count', panel)
    plain = f.lookup(citation='GDPR', pincite='Article 6', cited_by=False,
                     similar=False, autofetch=False)
    assert plain['passage']['segments']
    assert plain.get('cited_by_count') is None
