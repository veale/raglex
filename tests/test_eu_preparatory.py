from raglex.adapters.eu_preparatory import EUPreparatoryAdapter, preparatory_subtype, printed_aliases
from raglex.core.models import DocType, ExtractedVia, Record, Stub


def test_sector_five_subtypes_and_printed_aliases():
    assert preparatory_subtype("52021PC0554")[0] == "proposals"
    assert preparatory_subtype("52021SC0551")[0] == "staff-working"
    assert "COM(2021) 554" in printed_aliases("52021PC0554")
    assert "SWD/2024/123" in printed_aliases("52024SC0123", "SWD(2024) 123 final")


def test_fetch_adds_procedure_edges_and_correct_type(monkeypatch):
    def base_fetch(self, stub):
        return Record(source=self.source, stable_id=stub.stable_id,
                      doc_type=DocType.LEGISLATION, title=stub.stable_id,
                      raw_bytes=b"x", text="COM(2021) 554 final",
                      extracted_via=ExtractedVia.STRUCTURED, extra={})

    from raglex.adapters import eu_legislation
    monkeypatch.setattr(eu_legislation.EULegislationAdapter, "fetch", base_fetch)
    ad = EUPreparatoryAdapter(celex="52021PC0554")
    stub = Stub(stable_id="52021PC0554", hints={
        "title": "Proposal for a Regulation", "adopted_as": ["32023R0839"],
        "related_to": ["52021SC0551"],
    })
    rec = ad.fetch(stub)
    assert rec.source == "eu-preparatory" and rec.doc_type == DocType.PREPARATORY
    assert rec.title == "Proposal for a Regulation"
    assert {r.relationship_type.value for r in rec.relations} == {"adopted_as", "related_to"}
    assert "COM(2021) 554" in rec.extra["aliases"]


def test_notice_title_declares_single_directive_as_orphan_article_home(monkeypatch):
    def base_fetch(self, stub):
        return Record(
            source=self.source, stable_id=stub.stable_id,
            doc_type=DocType.LEGISLATION,
            title="Guidance on the interpretation of Directive 2005/29/EC",
            raw_bytes=b"x", text="Article 5 applies.", extra={},
        )

    from raglex.adapters import eu_legislation
    monkeypatch.setattr(eu_legislation.EULegislationAdapter, "fetch", base_fetch)
    rec = EUPreparatoryAdapter(celex="52021XC1229(05)").fetch(
        # The notice title under test comes from base_fetch. Avoid a live
        # SPARQL lookup for unrelated metadata before the mocked fetch.
        Stub(stable_id="52021XC1229(05)", hints={"related_to": []})
    )
    assert rec.extra["citation_default_instrument"] == {
        "id": "32005L0029", "kind": "directive"
    }


def test_cellar_pdf_fallback_encodes_oj_item_parentheses(monkeypatch):
    from types import SimpleNamespace
    from raglex.adapters import eu_legislation
    from raglex import extraction
    calls=[]
    class Client:
        def get(self,url,**kwargs):
            calls.append((url,kwargs))
            return SimpleNamespace(status_code=200,content=b'%PDF-test')
    monkeypatch.setattr(eu_legislation.EULegislationAdapter,'fetch',lambda self,stub:
        Record(source=self.source,stable_id=stub.stable_id,doc_type=DocType.PREPARATORY,text=None,extra={}))
    monkeypatch.setattr(extraction,'extract_bytes',lambda *a,**k:SimpleNamespace(text='The Blue Guide 2022.',page_spans=[(1,0,20)]))
    ad=EUPreparatoryAdapter(celex='52022XC0629(04)',client=Client())
    rec=ad.fetch(Stub('52022XC0629(04)',hints={'title':'The Blue Guide 2022'}))
    assert rec.text=='The Blue Guide 2022.'
    assert rec.segments[0].label=='p. 1' and rec.segments[0].char_end==20
    assert calls[0][0].endswith('52022XC0629%2804%29')
    assert calls[0][1]['headers']['Accept']=='application/pdf'
