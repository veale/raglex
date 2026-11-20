import io
import re
import zipfile
from contextlib import contextmanager

from raglex.citations.biblatex import document_biblatex, export_entry, journal_reference


def doc(sid, title, kind="legislation", **kwargs):
    return dict(stable_id=sid, title=title, doc_type=kind, **kwargs)


def test_gdpr_and_oj_issue_not_annual_volume():
    raw = b'''<ACT><BIB.INSTANCE><DOCUMENT.REF><COLL>L</COLL><NO.OJ>119</NO.OJ><YEAR>2016</YEAR></DOCUMENT.REF><PAGE.FIRST>0001</PAGE.FIRST></BIB.INSTANCE><ARTICLE><P>OJ L 281, 23.11.1995, p. 31</P></ARTICLE></ACT>'''
    oj = journal_reference(raw)
    result = export_entry(doc("32016R0679", "Regulation (EU) 2016/679 on data (Text with EEA relevance)"), {}, "European Union", journal=oj)
    bib = result["bibtex"]
    assert "@legislation" in bib and "Text with EEA" not in bib
    assert "issue = {119}" in bib and "pages = {1}" in bib and "series = {L}" in bib
    assert "volume" not in bib and not result["warnings"]


def test_html_header_and_c_series():
    oj = journal_reference(b'<p>Official Journal C 202 , 07/06/2016 P. 0047 - 0200</p><p>Consolidated version of the Treaty</p>')
    assert oj == dict(series="C", issue="202", year="2016", pages="47")


def test_no_oj_from_citations_or_annexes():
    assert journal_reference(b'<p>Regulation (EU) 2016/679</p><p>OJ L 281, 23.11.1995, p. 31</p>') == {}
    assert journal_reference(b'<ACT><BIB.INSTANCE/><ANNEX><BIB.INSTANCE><DOCUMENT.REF><COLL>L</COLL><YEAR>2000</YEAR></DOCUMENT.REF><PAGE.FIRST>9</PAGE.FIRST></BIB.INSTANCE></ANNEX></ACT>') == {}


def test_missing_page_is_explicit_and_not_assumed_one():
    result = export_entry(doc("32016R0679", "Regulation (EU) 2016/679"), {}, "European Union")
    assert result["warnings"] and result["bibtex"].startswith("% ")
    assert "pages =" not in result["bibtex"]


def test_new_oj_has_no_invented_issue_or_page():
    oj = journal_reference(b'<p>OJ L, 2024/1689, 12.7.2024</p>')
    result = export_entry(doc("32024R1689", "Regulation (EU) 2024/1689"), {}, "European Union", journal=oj)
    assert not result["warnings"]
    assert "pages =" not in result["bibtex"] and "issue =" not in result["bibtex"]
    assert "2024/1689" in result["bibtex"]


def test_uk_neutral_and_tex_escaping():
    result = export_entry(doc("ewca/civ/2017/121", "A & B_#% {Ltd}", "judgment"), {}, "United Kingdom")
    assert "number = {[2017] EWCA Civ 121}" in result["bibtex"]
    assert r"A \& B\_\#\% \{Ltd\}" in result["bibtex"]
    assert export_entry(doc("ukhl/1990/1", "Old case", "judgment"), {}, "United Kingdom") is None


def test_uk_primary_and_secondary():
    primary = export_entry(doc("ukpga/2018/12", "Data Protection Act 2018"), {}, "United Kingdom")["bibtex"]
    assert "title = {{Data Protection Act}}" in primary and "date = {2018}" in primary
    secondary = export_entry(doc("uksi/2017/172", "Gender Pay Gap Regulations 2017"), {}, "United Kingdom")["bibtex"]
    assert "entrysubtype = {secondary}" in secondary and "number = {SI 2017/172}" in secondary


def test_eu_joined_cases_and_unsupported_jurisdiction():
    case = doc("62018CJ0311", "A v B (Joined Cases C-311/18 and C-312/18)", "judgment", ecli="ECLI:EU:C:2020:559")
    bib = export_entry(case, {}, "European Union")["bibtex"]
    assert "number = {C-311/18 and C-312/18}" in bib
    assert "ecli = {ECLI:EU:C:2020:559}" in bib
    assert export_entry(case, {}, "France") is None
    assert export_entry(doc("guidance", "Guide", "guidance"), {}, "United Kingdom") is None


def test_zip_reads_instance_not_wrapper():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("wrapper.xml", '<PUBLICATION><BIB.OJ><COLL>L</COLL></BIB.OJ></PUBLICATION>')
        z.writestr("act.xml", '<ACT><BIB.INSTANCE><DOCUMENT.REF><COLL>L</COLL><NO.OJ>119</NO.OJ><YEAR>2016</YEAR></DOCUMENT.REF><PAGE.FIRST>1</PAGE.FIRST></BIB.INSTANCE></ACT>')
    assert journal_reference(buf.getvalue())["pages"] == "1"


def test_consolidation_exports_original():
    rows = {"02016R0679-20250101": doc("02016R0679-20250101", "Consolidated", source="eu-legislation"),
            "32016R0679": doc("32016R0679", "Regulation (EU) 2016/679", source="eu-legislation", landing_url="https://eur-lex.europa.eu/eli/reg/2016/679/oj")}
    class Cat:
        def get_document(self, sid): return rows.get(sid)
    class Facade:
        @contextmanager
        def _open(self): yield Cat(), None, None
        def _doc_bucket(self, source, court): return "European Union"
    result = document_biblatex(Facade(), "02016R0679-20250101")
    assert result["stable_id"] == "32016R0679"
    assert "url = {https://eur-lex.europa.eu/eli/reg/2016/679/oj}" in result["bibtex"]
    assert "date = {2016}" in result["bibtex"]
    del rows["32016R0679"]
    assert document_biblatex(Facade(), "02016R0679-20250101")["error"]


def test_eurlex_fulltext_masthead_table():
    raw = b'''<table><tr><td>4.5.2016</td><td>EN</td><td>Official Journal of the European Union</td><td>L 119/1</td></tr></table><p>REGULATION (EU) 2016/679</p><p>OJ L 281, 23.11.1995, p. 31</p>'''
    assert journal_reference(raw) == dict(year="2016", series="L", issue="119", pages="1")


def test_annex_instance_cannot_replace_missing_masthead():
    assert journal_reference(b'<ACT><ANNEX><BIB.INSTANCE><DOCUMENT.REF><COLL>L</COLL><YEAR>2000</YEAR></DOCUMENT.REF><PAGE.FIRST>9</PAGE.FIRST></BIB.INSTANCE></ANNEX></ACT>') == {}


def test_modern_formex_does_not_export_document_page_one_as_oj_page():
    raw = b'<ACT><BIB.INSTANCE><DOCUMENT.REF><COLL>L</COLL><NO.OJ>202401689</NO.OJ><YEAR>2024</YEAR></DOCUMENT.REF><PAGE.FIRST>1</PAGE.FIRST></BIB.INSTANCE></ACT>'
    oj = journal_reference(raw)
    assert oj["eid"] == "2024/1689"
    assert "pages" not in oj and "issue" not in oj


def test_regulator_decision_slug_is_not_a_neutral_citation():
    assert export_entry(doc("ico/2024/123", "A regulatory decision", "decision"), {}, "United Kingdom") is None


def test_export_always_includes_source_url():
    samples = [
        (doc("ukpga/2018/12", "Data Protection Act 2018"), "United Kingdom",
         "https://www.legislation.gov.uk/ukpga/2018/12"),
        (doc("uksc/2021/12", "A v B", "judgment"), "United Kingdom",
         "https://caselaw.nationalarchives.gov.uk/uksc/2021/12"),
        (doc("32016R0679", "Regulation (EU) 2016/679"), "European Union",
         "https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:32016R0679"),
        (doc("ECLI:EU:C:2020:559", "A v B", "judgment"), "European Union",
         "https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=ECLI:EU:C:2020:559"),
    ]
    for document, jurisdiction, expected in samples:
        assert f"url = {{{expected}}}" in export_entry(document, {}, jurisdiction)["bibtex"]


def test_stored_url_is_preserved_without_tex_escaping():
    url = "https://www.bailii.org/case_name?x=some_value&y=10%20words#para_2"
    result = export_entry(doc("ewca/civ/2017/121", "A v B", "judgment", landing_url=url), {}, "United Kingdom")
    assert f"url = {{{url}}}" in result["bibtex"]


def test_modern_formex_no_doc_oj_identifier_from_live_ai_act():
    raw = b'<ACT><BIB.INSTANCE><DOCUMENT.REF><COLL>L</COLL><NO.DOC FORMAT="YN" TYPE="OJ"><YEAR>2024</YEAR><NO.CURRENT>1689</NO.CURRENT></NO.DOC></DOCUMENT.REF><PAGE.FIRST>1</PAGE.FIRST><PAGE.LAST>123</PAGE.LAST></BIB.INSTANCE></ACT>'
    oj = journal_reference(raw)
    result = export_entry(doc("32024R1689", "Regulation (EU) 2024/1689"), {}, "European Union", journal=oj)
    assert oj["eid"] == "2024/1689"
    assert not result["warnings"] and "pages =" not in result["bibtex"]
    assert "journaltitle = {OJ L, 2024/1689}" in result["bibtex"]


def test_readable_punctuation_free_keys():
    def key(document, jurisdiction):
        bib = export_entry(document, {}, jurisdiction)["bibtex"]
        return re.search(r"@\w+\{([^,]+),", bib)[1]
    case = doc("62024CJ0012", "École & Commission (Case C-12/24)", "judgment")
    assert key(case, "European Union") == "EcoleCommissionC1224"
    opinion = {**case, "stable_id": "62024CC0012", "doc_type": "opinion"}
    assert key(opinion, "European Union") == "EcoleCommissionC1224Opinion"
    for document, jurisdiction in [
        (case, "European Union"), (opinion, "European Union"),
        (doc("uksc/2021/12", "O'Brien v Secretary of State", "judgment"), "United Kingdom"),
        (doc("32022R2065", "Regulation (EU) 2022/2065"), "European Union"),
    ]:
        assert re.fullmatch(r"[A-Za-z][A-Za-z0-9]*", key(document, jurisdiction))


def test_citation_keys_distinguish_orders_ecli_publications_and_bound_joined_cases():
    from raglex.citations.biblatex import citation_key
    fields = {"title": "Alpha v Beta", "number": "C-12/24"}
    judgment = citation_key(doc("62024CJ0012", "", "judgment"), fields, "European Union")
    order = citation_key(doc("62024CO0012", "", "judgment"), fields, "European Union")
    assert judgment == "AlphaBetaC1224"
    assert order == "AlphaBetaC1224Order"
    ecli_keys = [citation_key(doc(f"ECLI:EU:C:2025:{n}", "", "judgment"), fields, "European Union")
                 for n in (1, 2)]
    assert len(set(ecli_keys)) == 2
    fields["number"] = " and ".join(f"C-{n}/24" for n in range(1, 50))
    joined = citation_key(doc("62024CJ0001", "", "judgment"), fields, "European Union")
    assert len(joined) < 40
    assert joined == citation_key(doc("62024CJ0001", "", "judgment"), fields, "European Union")
