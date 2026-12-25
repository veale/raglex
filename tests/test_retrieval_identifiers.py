"""Reported citations must select the correct register and a verified publication."""
from datetime import date

import pytest

from raglex.citations import extract_citations
from raglex.config import Config
from raglex.core.dates import chronological_key, date_fields
from raglex.core.models import DocType, Record
from raglex.facade import Facade
from raglex.fulltext.result_sets import filter_rows


@pytest.fixture
def f():
    return Facade(Config.from_env())


def put(f, source, sid, title, year=2022, **extra):
    rec = Record(source=source, stable_id=sid, title=title, text=title, raw_bytes=title.encode(),
                 decision_date=date(year, 2, 16), extra=extra,
                 doc_type=DocType.LEGISLATION if source == "fr-legislation" else DocType.JUDGMENT)
    rec.ensure_payload_hash()
    with f._open() as (cat, _, ts):
        cat.upsert_document(rec, text_path=str(ts.put(rec.payload_hash, rec.text)))


@pytest.mark.parametrize("raw, expected", [
    ("DMA.100055", "eu:commission:dma.100055"),
    ("DSA.100109", "eu:commission:dsa.100109"),
    ("AT.40099", "eu:commission:at.40099"),
    ("EDPB Binding Decision 1/2023", "edpb:binding-decision:1/2023"),
    ("Guidelines 05/2020 of the EDPB", "edpb:guidelines:5/2020"),
    ("EDPB Opinion 08/2024", "edpb:opinion:8/2024"),
    ("WP169", "a29wp/wp169"),
    ("doc. web n. 1234567", "it/garante/docweb/1234567"),
    ("Decision 1/2023", None),
    ("Decision (EU) 2023/1", "32023D0001"),
])
def test_publication_grammars(raw, expected):
    assert [hit.candidate_id for hit in extract_citations(raw)] == [expected]


def test_each_joined_appeal_keeps_its_own_span():
    raw = "pourvois n° 21-12.345 et 21-12.346"
    hits = extract_citations(raw)
    assert [h.candidate_id for h in hits] == ["fr:pourvoi:21-12.345", "fr:pourvoi:21-12.346"]
    assert [raw[h.char_start:h.char_end] for h in hits] == ["21-12.345", "21-12.346"]


def test_edpb_series_and_consultations_are_distinct(f):
    put(f, "edpb", "urgent", "Urgent Binding Decision 1/2023")
    put(f, "edpb", "draft", "Binding Decision 01/2023", consultation_draft=True)
    put(f, "edpb", "final", "Binding Decision 1/2023 on a dispute")
    assert f._resolve_held_id("EDPB Binding Decision 1/2023")[0] == "final"
    assert f._resolve_held_id("EDPB Urgent Binding Decision 1/2023")[0] == "urgent"
    miss = f.lookup(citation="DMA.100055", autofetch=False)
    assert not miss["held"] and not miss["external_links"]
    assert miss["jurisdiction"] == "European Union"


def test_statute_beats_article_alias(f):
    title = "Loi n° 2024-449 du 21 mai 2024"
    put(f, "fr-legislation", "law", title)
    put(f, "fr-legislation", "article", title + " — Article 58")
    with f._open() as (cat, _, _):
        cat.put_alias("fr:text:2024-449", "article")
    assert f._resolve_held_id(title)[0] == "law"


def test_docket_requires_date_and_joined_numbers_and_bypasses_title_scan(f, monkeypatch):
    order = "ECLI:DE:BVERFG:2022:rk20220216.1bvr154719"
    judgment = "ECLI:DE:BVERFG:2023:rs20230216.1bvr154719"
    put(f, "de-rii", order, "Order", aktenzeichen="1 BvR 1547/19")
    put(f, "de-rii", judgment, "Judgment", 2023, aktenzeichen="1 BvR 1547/19, 1 BvR 2634/20")
    monkeypatch.setattr(f, "list_documents", lambda **kw: pytest.fail("broad title scan"))
    raw = "1 BvR 1547/19"
    found = f.find(raw, jurisdiction="de")
    assert [r["stable_id"] for r in found["results"]] == [judgment, order]
    assert f.lookup(citation=raw, autofetch=False)["ambiguous"]
    assert f._resolve_held_id("BVerfG, 16 February 2023, " + raw)[0] == judgment
    assert f._resolve_held_id(raw + ", 1 BvR 2634/20")[0] == judgment
    assert f._resolve_held_id("16.02.2021 " + raw)[0] is None
    assert f._resolve_held_id("31.02.2023 " + raw)[0] is None


def test_reader_dates_and_escaped_court_roundtrip():
    assert date_fields({"source": "fr-legislation", "decision_date": "2999-01-01"})["date"] is None
    dates = [None, "2023", "2023-11-01", "2023-04-02", "2022"]
    assert sorted(dates, key=lambda d: chronological_key(d, newest=True)) == [
        "2023-11-01", "2023-04-02", "2023", "2022", None]
    rows = [{"court": "A & B"}, {"court": "C"}]
    assert filter_rows(rows, {"court": "A &amp; B"}) == rows[:1]


def test_cnil_original_beats_summary_alias(f):
    put(f, "fr-dila", "fr/cnil/CNILTEXT123", "Délibération SAN-2020-012 du 7 décembre 2020")
    with f._open() as (cat, _, _):
        cat.conn.execute("UPDATE documents SET court='CNIL' WHERE stable_id='fr/cnil/CNILTEXT123'")
        cat.conn.commit()
        cat.put_alias("san-2020-012", "gdprhub/summary")
    put(f, "gdprhub", "gdprhub/summary", "CNIL summary")
    assert f._resolve_held_id("SAN-2020-012")[0] == "fr/cnil/CNILTEXT123"


def test_mined_report_pages_are_not_proof_of_identity(f):
    put(f, "uk-caselaw", "ukhl/2004/22", "Campbell v MGN")
    with f._open() as (cat, _, _):
        cat.put_alias("[2004] 2 ac 45", "ukhl/2004/22", source="parallel:coref")
        cat.put_alias("[2004] 2 ac 457", "ukhl/2004/22", source="publisher")
    conflict = f.lookup(citation="[2004] 2 AC 45", autofetch=False)
    assert not conflict["held"] and conflict["ambiguous"]
    assert conflict["candidates"][0]["stable_id"] == "ukhl/2004/22"
    verified = f.lookup(citation="[2004] 2 AC 457", autofetch=False)
    assert verified["held"]
    assert verified["also_cited_as"] == ["[2004] 2 AC 457"]
    named = f.lookup(citation="Campbell v MGN [2004] 2 AC 457", autofetch=False)
    assert named["held"]
