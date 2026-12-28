"""Official Journal pages: reading each witness, weighing them, and citing the result."""
from __future__ import annotations

import io
import zipfile

import pytest

from raglex import oj_reference_backfill as backfill
from raglex.citations.biblatex import export_entry, journal_reference
from raglex.citations.oj_reference import (
    decide, from_cellar, from_masthead, mine_citations, oscola_tail,
    withheld_note)
from raglex.citations.oscola import cite
from raglex.config import Config
from raglex.core.models import DocType, Record
from raglex.facade import Facade

PAGE_31 = ("L", "281", 1995, 31)
DC_SOURCE = (b'<html><head><meta name="DC.source" content="Official Journal L 281 , 23/11/1995 '
             b'P. 0031 - 0050; "></head><body>Directive (OJ L 5, 1.1.1994, p. 9)</body></html>')


@pytest.mark.parametrize("oj_id,first,expected", [
    ("oj:JOL_1995_281_R_0031_006", None, ("L", "281", 1995, 31)),
    ("oj:JOP_1962_013_0204_005", None, ("", "13", 1962, 204)),
    ("oj:JOL_2022_042_I_0005", "0077", ("L", "42I", 2022, 77)),
    ("oj:JOL_2006_400_R_NS002", "0060", ("L", "400", 2006, 60)),
    ("oj:JOL_1994_295_R_FR_0016_023", None, ("L", "295", 1994, 16)),
    # eIDAS: the last number is its place in the issue, not its page
    ("oj:JOL_2014_257_R_0002", "0073", ("L", "257", 2014, 73)),
])
def test_cellar_ids(oj_id, first, expected):
    ref = from_cellar(oj_id, first)
    assert (ref["series"], ref["issue"], ref["year"], ref["page"]) == expected


def test_an_item_number_is_never_passed_off_as_a_page():
    assert from_cellar("oj:JOL_2014_257_R_0002") is None
    assert from_cellar("oj:JOL_2006_400_R_NS002") is None


def test_act_by_act_publication_has_a_number_and_no_page():
    ref = from_cellar("oj:L_202302131", None, "2023-10-11")
    assert ref == {"series": "L", "year": 2023, "eid": "2023/2131", "date": "2023-10-11"}
    assert oscola_tail(ref) == ", OJ L, 2023/2131, 11.10.2023"


def test_masthead_in_the_html_head_and_not_the_reference_in_the_body():
    ref = from_masthead(journal_reference(DC_SOURCE))
    assert (ref["issue"], ref["page"]) == ("281", 31)


def test_masthead_of_a_split_act_is_the_act_not_its_annex():
    def member(page):
        return (f"<ACT><BIB.INSTANCE><DOCUMENT.REF><COLL>L</COLL><NO.OJ>342</NO.OJ><YEAR>2009"
                f"</YEAR></DOCUMENT.REF><PAGE.FIRST>{page}</PAGE.FIRST></BIB.INSTANCE></ACT>")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("a.xml", member(83))
        archive.writestr("b.xml", member(59))
    assert journal_reference(buffer.getvalue())["pages"] == "59"


def _mine(text, *names):
    edges = [(text.index(name), text.index(name) + len(name), celex) for name, celex in names]
    return mine_citations(text, edges)


@pytest.mark.parametrize("text", [
    "Directive 95/46/EC of the European Parliament (OJ L 281, 23.11.1995, p. 31).",
    "Directive 95/46/EC of the European Parliament ( OJ 1995 L 281, p. 31 )",
    "Having regard to Directive 95/46/EC (1), and to more.\n(1) OJ No L 281, 23. 11. 1995, p. 31.",
])
def test_references_as_legislation_and_the_court_print_them(text):
    assert _mine(text, ("Directive 95/46/EC", "31995L0046")) == {("31995L0046", PAGE_31)}


@pytest.mark.parametrize("text", [
    # belongs to the amending act named first
    "Directive 2009/1/EC amending Directive 95/46/EC (OJ L 281, 23.11.1995, p. 31)",
    # belongs to the act named after it
    "Directive 95/46/EC and Regulation (EC) No 45/2001 (OJ L 281, 23.11.1995, p. 31)",
    "Directive 95/46/EC, as last amended by a later act (OJ L 281, 23.11.1995, p. 31)",
    # published years after adoption, or in the wrong series
    "Directive 95/46/EC (OJ L 281, 23.11.2005, p. 31)",
    "Directive 95/46/EC (OJ C 281, 23.11.1995, p. 31)",
    # a footnote number that restarts identifies nothing
    "Directive 95/46/EC (1).\n(1) OJ L 281, 23.11.1995, p. 31.\n(1) OJ L 3, 4.1.1995, p. 8.",
])
def test_a_reference_that_may_be_another_acts_is_left_alone(text):
    assert _mine(text, ("Directive 95/46/EC", "31995L0046")) == set()


OWN = {"series": "L", "issue": "281", "year": 1995, "page": 31}
WRONG = ("L", "281", 1995, 13)


def test_one_wrong_citation_among_fifty_does_not_matter():
    ref = decide(votes={PAGE_31: 50, WRONG: 1})
    assert ref["page"] == 31 and ref["cited_otherwise_by"] == 1


def test_an_even_split_is_contested_and_left_out_of_the_citation():
    ref = decide(votes={PAGE_31: 3, WRONG: 2})
    assert ref["status"] == "contested" and len(ref["candidates"]) == 2
    assert oscola_tail(ref) is None


def test_the_acts_own_record_outweighs_strays_but_not_a_consensus():
    assert decide(masthead=OWN, votes={WRONG: 2})["page"] == 31
    assert decide(masthead=OWN, votes={WRONG: 30})["status"] == "contested"
    assert decide(votes={}) is None
    # CELLAR breaks the tie: thirty citers of a different act with the same number
    assert decide(masthead=OWN, cellar=OWN, votes={WRONG: 30})["page"] == 31


def test_a_single_citation_is_recorded_but_not_cited():
    ref = decide(votes={PAGE_31: 1})
    assert (ref["status"], ref["page"]) == ("unconfirmed", 31)
    assert oscola_tail(ref) is None and oscola_tail(decide(votes={PAGE_31: 2}))


def test_oscola_and_biblatex_carry_the_page():
    doc = {"stable_id": "32016R0679", "source": "eu-legislation", "doc_type": "legislation",
           "title": "Regulation (EU) 2016/679 on data (Text with EEA relevance)"}
    ref = {"series": "L", "issue": "119", "year": 2016, "page": 1}
    assert cite(doc, {"oj_reference": ref})["text"] == \
        "Regulation (EU) 2016/679 on data [2016] OJ L119/1"
    assert cite(doc, {})["text"] == doc["title"]
    from raglex.citations.biblatex import _recorded_journal
    entry = export_entry(doc, {}, "European Union", journal=_recorded_journal(ref))
    assert "pages = {1}" in entry["bibtex"] and not entry["warnings"]


@pytest.fixture()
def corpus(tmp_path, monkeypatch):
    monkeypatch.setenv("RAGLEX_DATA_DIR", str(tmp_path))
    facade = Facade(Config.from_env())

    def add(sid, raw=b"x", ext="txt", **extra):
        path = tmp_path / f"{sid}.{ext}"
        path.write_bytes(raw)
        with facade._open() as (cat, _rs, _ts):
            cat.upsert_document(Record(
                source="eu-legislation", stable_id=sid, doc_type=DocType.LEGISLATION,
                title=f"Act {sid}", raw_bytes=raw, raw_ext=ext, extra=extra), raw_path=str(path))
    facade.add = add
    facade.meta = lambda sid: _meta(facade, sid)
    return facade


def _meta(facade, sid):
    with facade._open() as (cat, _rs, _ts):
        return cat.document_meta(sid)


def test_backfill_reads_offline_first_and_asks_cellar_only_about_the_rest(corpus, monkeypatch):
    corpus.add("31995L0046", DC_SOURCE, "html", format="eurlex-html")
    corpus.add("01995L0046-20031120", consolidation_of="31995L0046")
    corpus.add("32014R0910")
    asked = []
    monkeypatch.setattr(backfill, "cellar_references", lambda _c, ids: asked.extend(ids) or {
        "32014R0910": {"series": "L", "issue": "257", "year": 2014, "page": 73}})
    out = backfill.run_oj_reference_backfill(corpus, {})
    assert asked == ["32014R0910"]
    assert (out["from_masthead"], out["from_cellar"], out["written"]) == (1, 1, 3)
    assert corpus.meta("31995L0046")["oj_reference"]["page"] == 31
    assert corpus.meta("31995L0046")["format"] == "eurlex-html"
    assert corpus.meta("01995L0046-20031120")["oj_reference"]["page"] == 31
    assert backfill.run_oj_reference_backfill(corpus, {})["written"] == 0
    # a refetch must not lose it, and a later consolidation inherits it
    corpus.add("31995L0046", b"new", "html", format="formex-legislation")
    assert corpus.meta("31995L0046")["oj_reference"]["page"] == 31
    corpus.add("01995L0046-20180525", consolidation_of="31995L0046")
    assert corpus.meta("01995L0046-20180525")["oj_reference"]["page"] == 31


def test_a_cellar_failure_is_counted_and_offline_never_calls_it(corpus, monkeypatch):
    from raglex.core.errors import FetchError
    corpus.add("32014R0910")

    def fail(*_):
        raise FetchError("down")
    monkeypatch.setattr(backfill, "cellar_references", fail)
    assert backfill.run_oj_reference_backfill(corpus, {})["cellar_failures"] == 1
    assert backfill.run_oj_reference_backfill(corpus, {"offline": True})["cellar_failures"] == 0


def test_backfill_can_be_cancelled(corpus):
    corpus.add("31995L0046", DC_SOURCE, "html")
    assert backfill.run_oj_reference_backfill(corpus, {}, None, lambda: True)["cancelled"]


def test_cellar_pages_and_ids_are_joined(monkeypatch):
    replies = iter([[{"c": "32014R0910", "v": "0073"}],
                    [{"c": "32014R0910", "v": "oj:JOL_2014_257_R_0002"}]])
    monkeypatch.setattr(backfill, "_ask", lambda *_: next(replies))
    assert backfill.cellar_references(None, ["32014R0910"])["32014R0910"]["page"] == 73


def test_a_withheld_page_is_explained_to_the_reader_and_to_mcp(corpus):
    contested = decide(votes={PAGE_31: 3, WRONG: 2})
    corpus.add("31995L0046", oj_reference=contested)
    note = withheld_note(contested)
    assert "OJ L281/31 (1995), from 3 citing documents" in note and "L281/13" in note
    assert corpus.get_document("31995L0046")["oj_reference_note"] == note
    looked_up = corpus.lookup(citation="31995L0046")
    assert looked_up["oj_reference_note"] == note and "OJ" not in looked_up["oscola"]["text"]
    assert withheld_note(decide(votes={PAGE_31: 9})) is None
