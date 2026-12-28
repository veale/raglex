from __future__ import annotations

from datetime import date

import pytest

from raglex.citations import extract_citations, extract_document
from raglex.core.models import (
    DocType,
    ExtractedVia,
    Record,
    RelationshipType,
    ResolutionStatus,
    TypedRelation,
)
from raglex.resolve import Resolver
from raglex.storage import TextStore


# -- extraction (entity-level + pinpoints) ----------------------------------
def test_extracts_eu_regulation_with_article_pinpoint():
    cites = extract_citations("breach of Article 17 of Regulation (EU) 2016/679 occurred")
    c = next(c for c in cites if c.candidate_id == "32016R0679")
    assert c.entity_kind == "regulation" and c.pinpoint == "Article 17"


def test_extracts_gdpr_by_name_and_directive():
    cites = {c.candidate_id: c for c in extract_citations("under Article 22 GDPR and Directive 2002/58/EC")}
    assert cites["32016R0679"].pinpoint == "Article 22"
    assert "32002L0058" in cites  # directive → CELEX


def test_lowercase_article_keeps_pinpoint_on_acronym():
    # the acronym stays uppercase-only, but a lowercase "article" prefix must still
    # attach the pinpoint (previously "article 17 GDPR" dropped Article 17).
    c = next(c for c in extract_citations("a breach of article 17 GDPR") if c.candidate_id == "32016R0679")
    assert c.pinpoint == "Article 17"
    c = next(c for c in extract_citations("art. 6 of the DMA") if c.candidate_id == "32022R1925")
    assert c.pinpoint == "Article 6"


def test_eprivacy_regulation_does_not_map_to_the_directive():
    # "ePrivacy Regulation" is the withdrawn proposal, not Directive 2002/58 — it must
    # not mint a confidently-wrong edge to the existing Directive.
    assert not any(c.candidate_id == "32002L0058"
                   for c in extract_citations("the proposed ePrivacy Regulation"))


def test_old_style_eu_case_numbers_and_ecr_reports():
    # pre-1989 bare number (no court letter) → Court of Justice CELEX
    assert any(c.candidate_id == "61983CJ0240"
               for c in extract_citations("Case 240/83 Procureur de la Republique v ADBHU [1985] ECR 531."))
    # spaced dash, General Court (T) and Court of Justice (C)
    assert any(c.candidate_id == "61999TJ0344"
               for c in extract_citations("Case T - 344/99 Arne Mathisen AS v Council [2002] ECR II-2905."))
    assert any(c.candidate_id == "62003CJ0176"
               for c in extract_citations("Case C - 176/03 Commission v Council [2005] ECR I-7879, paras 47-48."))
    # ECR report citations (incl. OCR-garbled volume) → candidate-less "maybe" to dispose
    for s in ["[2002] ECR II-2905", "[2005] ECR I-7879", "[2002] ECR 11-2905", "[2001] ECR 1-1234"]:
        cs = extract_citations(s)
        assert cs and all(c.candidate_id is None for c in cs), s
    # a bare number with no "Case" cue must NOT be mistaken for a case (it's a ratio etc.)
    assert not any(c.method == "cjeu_case_number_old" for c in extract_citations("a 240/83 split"))
    # pre-1960 bare-number cases are 19xx, not 20xx: the bracketless form only existed
    # 1952–1989, so Case 9/56 (Meroni) is 1956 → 61956CJ0009, never 62056CJ0009.
    assert any(c.candidate_id == "61956CJ0009"
               for c in extract_citations("Case 9/56 Meroni v High Authority [1958] ECR 133."))
    assert any(c.candidate_id == "61955CJ0008"
               for c in extract_citations("Case 8/55 Fédéchar v High Authority [1956] ECR 245."))


def test_cjeu_case_number_accepts_various_pdf_dashes():
    for dash in ["-", "‑", "–", "—", "−"]:  # hyphen, non-breaking, en, em, minus
        cites = extract_citations(f"Case C{dash}311/18")
        assert any(c.candidate_id == "62018CJ0311" for c in cites), dash


def test_bare_eu_ecli_without_prefix_is_recognised():
    # PDF-stripped / OSCOLA style: "EU:C:2020:559" → the full ECLI
    assert any(c.candidate_id == "ECLI:EU:C:2020:559"
               for c in extract_citations("as held in EU:C:2020:559"))
    assert any(c.candidate_id == "ECLI:EU:T:2019:114"
               for c in extract_citations("EU:T:2019:114"))
    # the full prefixed form still works
    assert any(c.candidate_id == "ECLI:EU:C:2020:559"
               for c in extract_citations("ECLI:EU:C:2020:559"))
    # guards: not inside another word, and bare non-EU ECLIs stay ambiguous (no match)
    assert not extract_citations("xDEU:C:2020:1")
    assert not [c for c in extract_citations("NL:HR:2021:123") if c.candidate_id]


def test_bare_echr_ecli_is_recognised():
    # CJEU opinions cite the ECtHR in bare-ECLI form; the corpus holds those
    # judgments under exactly this ECLI, so it must link, not dangle
    assert any(c.candidate_id == "ECLI:CE:ECHR:2008:1202JUD000287202"
               for c in extract_citations(
                   "K.U. v. Finland (CE:ECHR:2008:1202JUD000287202, para 48)"))
    assert any(c.candidate_id == "ECLI:CE:ECHR:1998:1028JUD002345294"
               for c in extract_citations(
                   "Osman v. the United Kingdom (CE:ECHR:1998:1028JUD002345294)"))
    # the prefixed form still works, and it isn't swallowed mid-word
    assert any(c.candidate_id == "ECLI:CE:ECHR:2008:1202JUD000287202"
               for c in extract_citations("see ECLI:CE:ECHR:2008:1202JUD000287202"))


def test_eur_typecode_classifies_as_assimilated_uk_legislation():
    from raglex.citations.snowball import _classify
    from raglex.resolve.matchers import assimilated_celex
    assert _classify("eur/2008/1272", "eu_instrument") == ("Assimilated EU law (UK)", "GB", "uk-legislation")
    assert _classify("eudr/2000/60", "eu_instrument")[2] == "uk-legislation"
    assert assimilated_celex("eur/2008/1272") == "32008R1272"
    assert assimilated_celex("eudr/2000/60") == "32000L0060"


def test_bracketless_grammar_ignores_statute_abbreviations():
    # tax-statute abbreviations and report series must not mint fake neutral citations
    assert not [c for c in extract_citations("liability under 2009 CTA 2010") if c.candidate_id]
    assert not [c for c in extract_citations("reported at [1998] NI 9") if c.candidate_id]
    # a genuine bracketless citation still resolves
    assert any(c.candidate_id == "scc/2024/1" for c in extract_citations("see 2024 SCC 1"))


def test_statute_gazetteer_resolves_by_title_and_year_exactly():
    from raglex.citations.statute_gazetteer import resolve

    assert resolve("Freedom of Information Act", "2000") == "ukpga/2000/36"
    assert resolve("the Equality Act", "2010") == "ukpga/2010/15"
    assert resolve("AIDS (Control) Act", "1987") == "ukpga/1987/33"  # brackets normalised
    # the same title across years must match exactly — never a wrong-year guess
    assert resolve("Data Protection Act", "1998") == "ukpga/1998/29"
    assert resolve("Data Protection Act", None) is None  # ambiguous (1984/1998) → no guess
    assert resolve("Totally Made Up Act", "2099") is None


def test_named_statute_grammar_resolves_arbitrary_acts():
    # not in the curated handful — resolved purely via the vendored gazetteer
    cites = {c.candidate_id: c for c in extract_citations(
        "an order under section 31 of the Senior Courts Act 1981 and the Equality Act 2010")}
    assert cites["ukpga/2010/15"].entity_kind == "act"
    eq = next(c for c in extract_citations("breach of section 7 of the Data Protection Act 1998")
              if c.candidate_id == "ukpga/1998/29")
    assert eq.pinpoint == "s. 7"


def test_section_with_subsection_keeps_pinpoint():
    # the bracketed subsection must not break the pinpoint capture (it used to)
    cites = {c.candidate_id: c for c in extract_citations(
        "a breach of Section 166(2) of the Data Protection Act 2018")}
    assert cites["ukpga/2018/12"].pinpoint == "s. 166(2)"


def test_carry_forward_attaches_bare_provision_to_last_statute():
    t = ("Section 166 of the Data Protection Act 2018 applies. "
         "The tribunal also considered section 167 and Article 5.")
    by_pin = {c.pinpoint: c for c in extract_citations(t)}
    s167 = by_pin["s. 167"]
    assert s167.candidate_id == "ukpga/2018/12"  # carried forward to the DPA
    assert s167.method == "carry_forward" and s167.confidence < 1.0


def test_carry_forward_keeps_hierarchical_application_paragraph_pinpoint():
    text = ("Article 4 of Regulation (EC) No 1049/2001 applies. The Commission failed "
            "to carry out the assessment described in paragraph 13.1(a) of the application.")
    cite = next(c for c in extract_citations(text)
                if c.method == "carry_forward" and c.raw.startswith("paragraph"))
    assert cite.candidate_id == "32001R1049"
    assert cite.pinpoint == "para 13.1(a)"


def test_carry_forward_needs_a_legislation_antecedent():
    # no statute mentioned → a bare "section 5" is left alone (no false edge)
    cites = extract_citations("The judge said section 5 was decisive.")
    assert not [c for c in cites if c.method == "carry_forward"]


def test_carry_forward_ignores_dependency_clause_and_honours_anaphoric_kind():
    text = (
        "Regulation (EU) 2016/679 repealing Directive 95/46/EC must be interpreted "
        "as meaning that Article 22(1) of that regulation applies. Directive "
        "2016/943 protects secrets, but the right of access under Article 15 of that "
        "regulation remains."
    )
    carried = {c.pinpoint: c.candidate_id for c in extract_citations(text)
               if c.method == "carry_forward"}
    assert carried["Article 22(1)"] == "32016R0679"
    assert carried["Article 15"] == "32016R0679"


def test_recital_named_through_preamble_wording_beats_carry_forward():
    text = ("Directive 2016/943 protects secrets. Recital 63 of the preamble to the GDPR "
            "and recital 71 of the recitals of the GDPR qualify that protection.")
    recitals = [c for c in extract_citations(text) if (c.pinpoint or "").startswith("Recital")]
    assert {(c.pinpoint, c.candidate_id, c.method) for c in recitals} == {
        ("Recital 63", "32016R0679", "recital_eu_named"),
        ("Recital 71", "32016R0679", "recital_eu_named"),
    }


def test_self_citation_in_header_never_becomes_an_edge(catalogue, tmp_path):
    # a judgment's header prints its OWN neutral citation — that must not become
    # an outgoing edge (it used to resolve into a silent self-loop)
    ts = TextStore(tmp_path / "text")
    t = ("Neutral Citation Number: [2024] UKSC 12\n\nThe court considered "
         "Case C-311/18 and section 5 of the Data Protection Act 2018.")
    _doc(catalogue, ts, "uksc/2024/12", t, source="uk-caselaw")
    extract_document(catalogue, ts, "uksc/2024/12")
    edges = catalogue.relations_for("uksc/2024/12")
    assert not [e for e in edges if e["dst_id"] == "uksc/2024/12"]  # no self-loop
    assert {e["dst_id"] for e in edges} >= {"62018CJ0311", "ukpga/2018/12"}  # real cites kept
    # the observation row survives for the reader; only the edge is dropped
    assert any(c["candidate_id"] == "uksc/2024/12"
               for c in catalogue.citations_for("uksc/2024/12"))


def test_self_citation_via_alias_also_dropped(catalogue, tmp_path):
    # the report citation a case was published at aliases to the case itself —
    # the case's own header mention of it must not become an edge either
    ts = TextStore(tmp_path / "text")
    catalogue.put_alias("(1884) 12 qbd 271", "ewhc/qb/1884/1", source="bailii-self-report")
    _doc(catalogue, ts, "ewhc/qb/1884/1", "(1884) 12 QBD 271\n\nBRADLAUGH v. GOSSETT.",
         source="uk-caselaw")
    extract_document(catalogue, ts, "ewhc/qb/1884/1")
    assert not [e for e in catalogue.relations_for("ewhc/qb/1884/1")
                if (e["raw_citation_string"] or "").lower().find("qbd") >= 0]


def test_bare_article_inside_legislation_means_that_instrument(catalogue, tmp_path):
    # Inside an act/directive, a bare "Article 3" is the instrument referring to
    # ITSELF. It used to link to whatever the recitals mentioned last (a reader
    # flagged "Article 8" in the GDPR resolving to Article 8 of Directive 2009/22),
    # and was then suppressed outright; now it resolves home, which is the answer.
    ts = TextStore(tmp_path / "text")
    t = ("This Directive complements Directive 2011/83/EU. "
         "Article 3 shall apply to any contract.")
    _doc(catalogue, ts, "32019L0770", t, doc_type=DocType.LEGISLATION)
    extract_document(catalogue, ts, "32019L0770")
    cf = [c for c in catalogue.citations_for("32019L0770") if c["method"] == "carry_forward"]
    assert [(c["candidate_id"], c["pinpoint"]) for c in cf] == [("32019L0770", "Article 3")]

    # …but a cross-reference still governs its own sentence
    t2 = ("Providers designated under Article 33(4) of Regulation (EU) 2022/2065 "
          "and Article 35 thereof shall report annually.")
    _doc(catalogue, ts, "32019L0771", t2, doc_type=DocType.LEGISLATION)
    extract_document(catalogue, ts, "32019L0771")
    assert [c["candidate_id"] for c in catalogue.citations_for("32019L0771")
            if c["method"] == "carry_forward"] == ["32022R2065"]

    # the same text in a JUDGMENT keeps the heuristic (it's built for judgments)
    _doc(catalogue, ts, "uksc/2024/9", t)
    extract_document(catalogue, ts, "uksc/2024/9")
    assert [c for c in catalogue.citations_for("uksc/2024/9")
            if c["method"] == "carry_forward"]


def test_named_alias_rule_links_phrase_to_target():
    # a user shorthand rule ("UK GDPR" → a document) links every occurrence
    aliases = {"UK GDPR": "european/regulation/2016/0679"}
    cites = {c.candidate_id: c for c in extract_citations(
        "processing under the UK GDPR was unlawful", aliases=aliases)}
    c = cites["european/regulation/2016/0679"]
    assert c.method == "named_alias" and c.entity_kind == "named"


def test_named_alias_longer_phrase_wins():
    aliases = {"GDPR": "a", "UK GDPR": "b"}
    cites = extract_citations("the UK GDPR applies", aliases=aliases)
    named = [c for c in cites if c.method == "named_alias"]
    assert {c.candidate_id for c in named} == {"b"}  # not the shorter "GDPR" → a


def test_named_alias_matches_phrase_with_non_word_edges():
    # a phrase beginning/ending in a non-word char ("(UK) GDPR") must still match —
    # a bare \b at those edges demands an impossible boundary and never fires.
    aliases = {"(UK) GDPR": "european/regulation/2016/0679"}
    cites = [c for c in extract_citations("processing under the (UK) GDPR regime", aliases=aliases)
             if c.method == "named_alias"]
    assert cites and cites[0].candidate_id == "european/regulation/2016/0679"


def test_act_abbreviation_not_matched_inside_longer_word():
    # "FOIA" must not match inside "FOIAs"/"FOIAble" (word-boundary after the name).
    assert not any(c.method == "uk_act_section"
                   for c in extract_citations("multiple FOIAs were filed"))
    # but the standalone abbreviation still resolves
    assert any(c.candidate_id == "ukpga/2000/36"
               for c in extract_citations("a request under FOIA was refused"))


def test_directive_two_digit_year_resolves_to_celex():
    # old EU instruments use 2-digit years ("Directive 95/46" = the 1995 Data
    # Protection Directive); directives are year/number, regulations number/year.
    by = {c.candidate_id for c in extract_citations(
        "the Directive 95/46 was repealed; see also Regulation (EEC) No 1612/68")}
    assert "31995L0046" in by   # Directive 95/46/EC
    assert "31968R1612" in by   # Regulation 1612/68


def test_extracts_cases_ecli_ncn_and_cjeu_number():
    cites = {c.candidate_id for c in extract_citations(
        "see Case C-311/18, ECLI:EU:C:2020:559 and [2024] UKSC 12")}
    assert "62018CJ0311" in cites  # CJEU case number → CELEX
    assert "ECLI:EU:C:2020:559" in cites and "uksc/2024/12" in cites


def test_extracts_uk_act_section_and_uri():
    cites = extract_citations(
        "refused under section 14 of the Freedom of Information Act 2000; "
        "see legislation.gov.uk/ukpga/2000/36/section/40")
    by = {(c.candidate_id, c.pinpoint) for c in cites}
    assert ("ukpga/2000/36", "s. 14") in by and ("ukpga/2000/36", "s. 40") in by


def test_overlapping_match_keeps_most_specific():
    # "Article 17 of Regulation (EU) 2016/679" should win over the bare CELEX-less
    # number; the article-scoped citation carries the pinpoint
    cites = extract_citations("Article 17 of Regulation (EU) 2016/679")
    assert len(cites) == 1 and cites[0].pinpoint == "Article 17"


# -- stage: hanging edges that resolve later --------------------------------
def _doc(catalogue, ts, stable_id, text, **kw):
    rec = Record(source=kw.get("source", "x"), stable_id=stable_id,
                 ecli=kw.get("ecli"), doc_type=kw.get("doc_type", DocType.JUDGMENT),
                 title=kw.get("title"),
                 decision_date=kw.get("decision_date", date(2024, 1, 1)),
                 text=text, raw_bytes=text.encode(),
                 relations=kw.get("relations", []),
                 extracted_via=ExtractedVia.STRUCTURED)
    rec.ensure_payload_hash()
    catalogue.upsert_document(rec, text_path=str(ts.put(rec.payload_hash, text)))


def _law_version(catalogue, stable_id, base_id):
    rec = Record(
        source="eu-legislation",
        stable_id=stable_id,
        doc_type=DocType.LEGISLATION,
        text="Article 5",
        raw_bytes=stable_id.encode(),
        extracted_via=ExtractedVia.STRUCTURED,
        relations=[
            TypedRelation(
                relationship_type=RelationshipType.CONSOLIDATES,
                raw_citation_string=stable_id,
                dst_id=base_id,
                extracted_via=ExtractedVia.STRUCTURED,
                resolution_status=ResolutionStatus.PENDING,
            )
        ],
    )
    rec.ensure_payload_hash()
    catalogue.upsert_document(rec)


def test_citation_also_links_temporally_applicable_consolidation(catalogue, tmp_path):
    ts = TextStore(tmp_path / "text")
    base = "32005L0029"
    _law_version(catalogue, "02005L0029-20050612", base)
    _law_version(catalogue, "02005L0029-20220528", base)
    _law_version(catalogue, "02005L0029-20990101", base)

    text = "Article 5 of Directive 2005/29/EC applies."
    _doc(catalogue, ts, "case/2021", text, decision_date=date(2021, 3, 1))
    _doc(catalogue, ts, "case/2024", text, decision_date=date(2024, 3, 1))
    extract_document(catalogue, ts, "case/2021")
    extract_document(catalogue, ts, "case/2024")

    def version_edge(src_id):
        return next(
            row for row in catalogue.relations_for(src_id)
            if row["relationship_type"] == "applicable_version"
        )

    old = version_edge("case/2021")
    current = version_edge("case/2024")
    assert old["dst_id"] == "02005L0029-20050612"
    assert current["dst_id"] == "02005L0029-20220528"
    assert current["dst_anchor"] == "Article 5"
    assert current["raw_citation_string"] == "Article 5 of Directive 2005/29/EC"
    assert current["extracted_via"] == "inferred"
    assert current["resolution_status"] == "resolved"
    assert "applicable on 2024-03-01" in current["src_anchor"]

    # Structured adapter links receive the temporal companion too, and a rerun is
    # idempotent even though no regex citation exists in the body.
    _doc(
        catalogue, ts, "structured/2024", "No printed instrument number.",
        decision_date=date(2024, 6, 1),
        relations=[TypedRelation(
            relationship_type=RelationshipType.INTERPRETS,
            raw_citation_string="UCPD",
            dst_id=base,
            extracted_via=ExtractedVia.STRUCTURED,
            resolution_status=ResolutionStatus.PENDING,
        )],
    )
    extract_document(catalogue, ts, "structured/2024")
    extract_document(catalogue, ts, "structured/2024")
    structured_versions = [
        row for row in catalogue.relations_for("structured/2024")
        if row["relationship_type"] == "applicable_version"
    ]
    assert len(structured_versions) == 1
    assert structured_versions[0]["dst_id"] == "02005L0029-20220528"


def _prelim_edge(catalogue, stable_id, ref_text):
    from raglex.core.models import ExtractedVia, RelationshipType, ResolutionStatus, TypedRelation
    catalogue.add_relations(stable_id, [TypedRelation(
        relationship_type=RelationshipType.PRELIMINARY_REFERENCE,
        raw_citation_string=ref_text, extracted_via=ExtractedVia.STRUCTURED,
        resolution_status=ResolutionStatus.PENDING)])


def test_cjeu_uk_statute_only_resolves_for_uk_referred_preliminary_ruling(catalogue, tmp_path):
    ts = TextStore(tmp_path / "text")
    txt = "The Court considered the Equality Act 2010 in its reasoning."

    # 1) CJEU case referred by a German court → the UK-statute name must NOT resolve
    _doc(catalogue, ts, "ECLI:EU:C:2020:001", txt, source="eu-cellar", ecli="ECLI:EU:C:2020:001")
    _prelim_edge(catalogue, "ECLI:EU:C:2020:001", "Bundesgerichtshof | country: Germany")
    extract_document(catalogue, ts, "ECLI:EU:C:2020:001")
    named = [c for c in catalogue.citations_for("ECLI:EU:C:2020:001") if c["method"] == "uk_statute_named"]
    assert named and all(c["candidate_id"] is None for c in named)  # suppressed → name-only

    # 2) CJEU case referred by a UK court → it resolves normally
    _doc(catalogue, ts, "ECLI:EU:C:2020:002", txt, source="eu-cellar", ecli="ECLI:EU:C:2020:002")
    _prelim_edge(catalogue, "ECLI:EU:C:2020:002", "Upper Tribunal | country: United Kingdom")
    extract_document(catalogue, ts, "ECLI:EU:C:2020:002")
    named2 = [c for c in catalogue.citations_for("ECLI:EU:C:2020:002") if c["method"] == "uk_statute_named"]
    assert any(c["candidate_id"] == "ukpga/2010/15" for c in named2)

    # 3) an ordinary UK judgment (not CJEU) is never gated
    _doc(catalogue, ts, "uksc/2024/1", txt, source="uk-caselaw")
    extract_document(catalogue, ts, "uksc/2024/1")
    named3 = [c for c in catalogue.citations_for("uksc/2024/1") if c["method"] == "uk_statute_named"]
    assert any(c["candidate_id"] == "ukpga/2010/15" for c in named3)


def test_extracted_citation_hangs_then_resolves_on_harvest(catalogue, tmp_path):
    ts = TextStore(tmp_path / "text")
    _doc(catalogue, ts, "case-1", "The court applied Article 17 of Regulation (EU) 2016/679.")

    n = extract_document(catalogue, ts, "case-1")
    assert n >= 1
    edge = catalogue.relations_for("case-1")[0]
    assert edge["dst_id"] == "32016R0679" and edge["dst_anchor"] == "Article 17"
    assert edge["resolution_status"] == "pending"  # GDPR not in corpus yet

    # harvest the GDPR; resolution turns the pinpoint citation into a live edge
    _doc(catalogue, ts, "32016R0679", "Article 17 Right to erasure.", doc_type=DocType.LEGISLATION)
    Resolver(catalogue).run()
    edge = catalogue.relations_for("case-1")[0]
    assert edge["resolution_status"] == "resolved" and edge["dst_anchor"] == "Article 17"


def test_celex_to_ecli_alias_resolves_case_number(catalogue, tmp_path):
    """A 'C-311/18' citation (candidate = CELEX) resolves to the ECLI-keyed
    judgment once the CELEX→ECLI alias is known (registered on harvest)."""
    ts = TextStore(tmp_path / "text")
    _doc(catalogue, ts, "citing", "following Case C-311/18 the court held")
    # the judgment is keyed by ECLI; register the CELEX→ECLI alias (as the pipeline does)
    _doc(catalogue, ts, "ECLI:EU:C:2020:559", "judgment text", ecli="ECLI:EU:C:2020:559")
    catalogue.put_alias("62018cj0311", "ECLI:EU:C:2020:559", source="celex-ecli")

    extract_document(catalogue, ts, "citing")
    Resolver(catalogue).run()
    edge = next(e for e in catalogue.relations_for("citing") if e["raw_citation_string"].startswith("Case C-311"))
    assert edge["resolution_status"] == "resolved" and edge["dst_id"] == "ECLI:EU:C:2020:559"


def test_idempotent_reextraction(catalogue, tmp_path):
    ts = TextStore(tmp_path / "text")
    _doc(catalogue, ts, "case-1", "Article 22 GDPR applies.")
    extract_document(catalogue, ts, "case-1")
    extract_document(catalogue, ts, "case-1")  # re-run clears prior regex edges
    regex_edges = [e for e in catalogue.relations_for("case-1") if e["extracted_via"] == "regex"]
    assert len(regex_edges) == 1


# -- CJEU procedure suffixes + generic neutral citations --------------------
def test_cjeu_case_number_with_procedure_suffix():
    # "C-11/26 P" (appeal), "C-619/18 PPU" (urgent), "T-1/24 R" (interim) must
    # parse (suffix consumed, not breaking the match) → CELEX candidates.
    cites = {c.candidate_id: c.raw for c in extract_citations(
        "the appeal C-11/26 P, the order T-1/24 R and the urgent reference C-619/18 PPU")}
    assert "62026CJ0011" in cites and "P" in cites["62026CJ0011"]
    assert "62024TJ0001" in cites and "62018CJ0619" in cites


def test_generic_neutral_citation_detects_unknown_courts():
    # The detector recognises the *shape* even for a court we don't know — the
    # snowball signal. Divisions ("EWCA Civ") fold into the slug.
    cites = {c.candidate_id for c in extract_citations(
        "[2023] EWCA Civ 1631, 2024 SCC 9, [2022] NZSC 3 and [2021] ZZTOP 5")}
    assert "ewca/civ/2023/1631" in cites  # division captured
    assert "scc/2024/9" in cites          # bracketless (Canada)
    assert "nzsc/2022/3" in cites
    assert "zztop/2021/5" in cites          # unknown court still detected


def test_law_report_citations_are_candidate_less_maybes():
    # report-series citations look like neutral citations but have no neutral cite —
    # they must NOT mint a wrong candidate; a real neutral citation still resolves.
    by = {c.raw: c for c in extract_citations(
        "see [2023] 1 WLR 1327 and [2022] AACR 4, cf [2021] UKUT 299 (AAC)")}
    assert by["[2023] 1 WLR 1327"].candidate_id is None        # law report → maybe
    assert by["[2023] 1 WLR 1327"].method == "law_report"
    assert by["[2022] AACR 4"].candidate_id is None            # report series, not a court
    assert by["[2021] UKUT 299 (AAC)"].candidate_id == "ukut/aac/2021/299"  # real neutral cite


def test_neutral_citation_recovers_chamber_from_parenthetical():
    # the chamber/division is in the citation (in parens after the number) and must
    # fold into the slug so it matches the Find Case Law URI (not 404).
    cites = {c.candidate_id for c in extract_citations(
        "[2012] UKUT 440 (AAC), [2024] EWHC 22 (Admin) and [2024] UKFTT 100 (GRC)")}
    assert "ukut/aac/2012/440" in cites
    assert "ewhc/admin/2024/22" in cites
    assert "ukftt/grc/2024/100" in cites


def test_ecli_matches_any_jurisdiction():
    cites = {c.candidate_id for c in extract_citations(
        "ECLI:NL:HR:2021:1234, ECLI:DE:BGH:2019:abc and ECLI:EU:C:2020:559")}
    assert {"ECLI:NL:HR:2021:1234", "ECLI:DE:BGH:2019:ABC", "ECLI:EU:C:2020:559"} <= cites


# -- citation frontier ------------------------------------------------------
def test_frontier_classifies_and_flags_missing_adapter(catalogue, tmp_path):
    from raglex.citations import citation_frontier as snowball

    ts = TextStore(tmp_path / "text")
    _doc(catalogue, ts, "case-1",
         "applying Article 17 of Regulation (EU) 2016/679, following Case C-311/18, "
         "see also [2024] EWHC 5 and the foreign [2021] ZZTOP 9")
    extract_document(catalogue, ts, "case-1")  # writes the citations audit rows

    rows = snowball(catalogue, limit=50)
    forms = {r["form"]: r for r in rows}
    # EU regulation + CJEU judgment are harvestable; the unknown ZZTOP court is not
    assert forms["EU regulation"]["adapter"] == "eu-legislation"
    assert forms["CJEU judgment"]["adapter"] == "eu-cellar"
    zz = next(r for r in rows if "ZZTOP" in r["form"])
    assert zz["adapter"] is None and zz["harvestable"] is False

    needs = snowball(catalogue, limit=50, only_unharvestable=True)
    assert all(not r["harvestable"] for r in needs)
    assert any("ZZTOP" in r["form"] for r in needs)


def test_echr_convention_article_not_carried_forward_to_eu_instrument():
    # "Article 10 of the Convention" after an EU directive must resolve to the ECHR,
    # NOT carry forward to the directive
    cites = extract_citations("breach of Directive 2002/58/EC; Article 10 of the Convention engaged")
    by = {c.candidate_id: c for c in cites}
    assert "32002L0058" in by
    conv = by.get("echr/convention")
    assert conv and conv.pinpoint == "Article 10" and conv.method == "echr_convention_article"


def test_first_protocol_citations_resolve_to_the_protocol():
    for text in ("Article 1 of Protocol No. 1", "Article 1 of Protocol No. 1 to the ECHR",
                 "Article 1 of the First Protocol to the European Convention on Human Rights"):
        cites = extract_citations(text)
        assert [(c.candidate_id, c.pinpoint) for c in cites] == [("coe/treaty/009", "Article 1")]
    assert all(c.candidate_id != "coe/treaty/009" for c in
               extract_citations("Article 1 of Protocol No. 1 to the Convention on Road Traffic"))
    # the bare "Article 10" was NOT also carried forward to the directive
    assert not any(c.method == "carry_forward" and c.candidate_id == "32002L0058"
                   and c.pinpoint == "Article 10" for c in cites)
    assert any(c.candidate_id == "echr/convention" for c in extract_citations("Article 8 ECHR"))
    # a *named* convention (Geneva) is not the ECHR
    assert not any(c.candidate_id == "echr/convention"
                   for c in extract_citations("Article 33 of the Geneva Convention"))


def test_carry_forward_respects_cue_kind_section_not_eu_directive():
    # A bare "section N" must attach to a UK Act, never an EU directive (which has Articles),
    # even when the directive is the nearer antecedent — the Environmental-Information bug.
    txt = ("The Communications Act 2003 is in point. It gave effect to Directive 2003/4. "
           "Ofcom relied on section 66 in this appeal, and on Article 4 of the measure.")
    cf = {c.raw.lower(): c.candidate_id for c in extract_citations(txt) if c.method == "carry_forward"}
    assert cf.get("section 66") == "ukpga/2003/21"     # → Communications Act, not the directive
    assert cf.get("article 4") == "32003L0004"          # → the directive, not the Act


def test_statute_names_bind_to_held_irish_law_inside_irish_judgments(catalogue, tmp_path):
    # "<X> Act 2018" inside an IRISH judgment is an Act of the Oireachtas — the UK
    # candidate must be replaced by the held Oireachtas Act, while EU instruments and
    # case citations of any jurisdiction resolve normally.
    ts = TextStore(tmp_path / "text")
    _doc(catalogue, ts, "ie/2018/act/7@2024-01-01", "Number 7 of 2018",
         source="ie-revised", doc_type=DocType.LEGISLATION,
         title="Data Protection Act 2018 (revised to 2024-01-01)")
    t = ("Section 5 of the Data Protection Act 2018 applies; see Article 17 of "
         "Regulation (EU) 2016/679, Smith v Jones [2020] EWCA Civ 99 and [2019] IESC 4.")
    _doc(catalogue, ts, "iehc/2024/1", t, source="ie-caselaw")
    extract_document(catalogue, ts, "iehc/2024/1")
    by_method = {}
    for c in catalogue.citations_for("iehc/2024/1"):
        by_method.setdefault(c["method"], []).append(c["candidate_id"])
    assert by_method["uk_act_section"] == ["ie/2018/act/7@2024-01-01"]
    dsts = {e["dst_id"] for e in catalogue.relations_for("iehc/2024/1") if e["dst_id"]}
    assert {"ie/2018/act/7@2024-01-01", "32016R0679",
            "ewca/civ/2020/99", "iesc/2019/4"} <= dsts


def test_a_learned_shorthand_cannot_smuggle_a_uk_act_into_an_irish_judgment(
    catalogue, tmp_path
):
    """The guard has to run AFTER the corpus-wide shorthand store, not only before it.

    Ireland's Data Protection Act 2018 and the UK's share a name, a year and a subject.
    "the 2018 Act", learned from an English judgment, bound ukpga/2018/12 into 487 Irish
    judgments in a 4,000-row sample of the live corpus — every one of them arriving by a
    route with no uk_* method name on it, so the old grammar-keyed guard never saw them,
    and bare "s. 50A" pinpoints then carried forward off the phantom antecedent.
    """
    ts = TextStore(tmp_path / "text")
    catalogue.add_learned_shorthands(
        [{"shorthand": "the 2018 Act", "candidate_id": "ukpga/2018/12",
          "entity_kind": "act", "needs_pincite": False}],
        doc_id="ewhc/admin/2020/1")
    t = ("The Data Protection Act 2018 governs. Under the 2018 Act the respondent "
         "must comply; see s. 50A and section 117 thereof. Contrast Article 17 of "
         "Regulation (EU) 2016/679 and Smith v Jones [2020] EWCA Civ 99.")
    _doc(catalogue, ts, "iehc/2024/2", t, source="ie-caselaw")
    extract_document(catalogue, ts, "iehc/2024/2")

    dsts = {e["dst_id"] for e in catalogue.relations_for("iehc/2024/2") if e["dst_id"]}
    assert "ukpga/2018/12" not in dsts        # by any route: name, shorthand, carry-forward
    assert not [c for c in catalogue.citations_for("iehc/2024/2")
                if c["candidate_id"] == "ukpga/2018/12"]
    # …and the citations that are unambiguous still resolve.
    assert {"32016R0679", "ewca/civ/2020/99"} <= dsts


def test_global_uk_title_alias_cannot_rebind_unheld_irish_act(catalogue, tmp_path):
    """Raw-title aliases are global, but the meaning of an Act name is jurisdictional."""
    ts = TextStore(tmp_path / "text")
    _doc(catalogue, ts, "ukpga/2018/12", "UK Act", source="uk-legislation",
         doc_type=DocType.LEGISLATION, title="Data Protection Act 2018")
    catalogue.put_alias("the data protection act 2018", "ukpga/2018/12",
                        source="legislation-name")
    _doc(catalogue, ts, "iehc/2024/3",
         "The Data Protection Act 2018 applies.", source="ie-caselaw")

    extract_document(catalogue, ts, "iehc/2024/3")
    Resolver(catalogue).run()

    edges = catalogue.relations_for("iehc/2024/3")
    assert edges and all(e["dst_id"] != "ukpga/2018/12" for e in edges)
    assert any(e["resolution_status"] == "unresolvable" for e in edges)


def _irish_dp_acts(catalogue, ts):
    """The three Acts of Ireland's "Data Protection Acts 1988 to 2018" collective."""
    for sid, title in (
        ("ie/1988/act/25@2025-11-10", "Data Protection Act 1988 (revised to 2025-11-10)"),
        ("ie/2003/act/6@2018-05-25",
         "Data Protection (Amendment) Act 2003 (revised to 2018-05-25)"),
        ("ie/2018/act/7@2026-06-25", "Data Protection Act 2018 (revised to 2026-06-25)"),
    ):
        _doc(catalogue, ts, sid, title, source="ie-revised",
             doc_type=DocType.LEGISLATION, title=title)


def test_the_irish_collective_citation_links_every_member_act(catalogue, tmp_path):
    """Section 1(2) of the 2018 Act makes "the Data Protection Acts" cite all three.

    An Irish judgment says it far more often than it names any single Act, and the
    (Amendment) Act 2003 is a member despite its bracketed qualifier.
    """
    ts = TextStore(tmp_path / "text")
    _irish_dp_acts(catalogue, ts)
    _doc(catalogue, ts, "iehc/2024/10",
         "The plaintiff sues under the Data Protection Acts 1988 to 2018.",
         source="ie-caselaw", decision_date=date(2024, 5, 1))

    extract_document(catalogue, ts, "iehc/2024/10")

    dsts = {e["dst_id"] for e in catalogue.relations_for("iehc/2024/10") if e["dst_id"]}
    assert dsts == {"ie/1988/act/25@2025-11-10", "ie/2003/act/6@2018-05-25",
                    "ie/2018/act/7@2026-06-25"}


def test_a_collective_citation_carries_no_pinpoint_and_no_act_from_the_future(
    catalogue, tmp_path
):
    """Two things the collective form must not invent.

    Section 4 of "the Data Protection Acts" is the 1988 Act's right of access; the 2018
    Act's section 4 is its expenses provision. The mention belongs on every member the
    court could have meant — the PINPOINT belongs on none of them. And a 2015 judgment
    cannot be citing an Act passed in 2018.
    """
    ts = TextStore(tmp_path / "text")
    _irish_dp_acts(catalogue, ts)
    _doc(catalogue, ts, "iehc/2015/11",
         "The applicant relies on section 4 of the Data Protection Acts.",
         source="ie-caselaw", decision_date=date(2015, 6, 1))

    extract_document(catalogue, ts, "iehc/2015/11")

    edges = [e for e in catalogue.relations_for("iehc/2015/11") if e["dst_id"]]
    assert {e["dst_id"] for e in edges} == {"ie/1988/act/25@2025-11-10",
                                            "ie/2003/act/6@2018-05-25"}
    assert all(e["dst_anchor"] is None for e in edges)


def test_a_yearless_act_name_binds_only_to_the_act_the_document_named(
    catalogue, tmp_path
):
    """"section 117 of the Data Protection Act" keeps its pinpoint — but only because
    this judgment named the 2018 Act in full. Where the year is genuinely ambiguous the
    reference stays name-only rather than guessing one."""
    ts = TextStore(tmp_path / "text")
    _irish_dp_acts(catalogue, ts)
    _doc(catalogue, ts, "iehc/2024/12",
         "This is a claim under the Data Protection Act 2018. The plaintiff invokes "
         "section 117 of the Data Protection Act.",
         source="ie-caselaw", decision_date=date(2024, 5, 1))
    _doc(catalogue, ts, "iehc/2024/13",
         "The plaintiff invokes section 117 of the Data Protection Act.",
         source="ie-caselaw", decision_date=date(2024, 5, 1))

    extract_document(catalogue, ts, "iehc/2024/12")
    extract_document(catalogue, ts, "iehc/2024/13")

    named = [e for e in catalogue.relations_for("iehc/2024/12")
             if e["dst_anchor"] == "s. 117"]
    assert [e["dst_id"] for e in named] == ["ie/2018/act/7@2026-06-25"]
    assert all(not e["dst_id"] for e in catalogue.relations_for("iehc/2024/13"))


def test_an_irish_statutory_instrument_binds_by_the_name_it_is_cited_by(
    catalogue, tmp_path
):
    """The eISB prints an older instrument's series number in front of its title and a
    full stop after it. Neither is part of the name: Ireland's ePrivacy transposition is
    cited as "regulation 5 of the European Communities (…) Regulations 2011", never as
    "S.I. No. 336/2011 - …", so the stored title has to be reduced to the name before it
    can be matched — and the provision prefix has to be stripped off the citation, which
    for an instrument is a REGULATION rather than a section."""
    ts = TextStore(tmp_path / "text")
    _doc(catalogue, ts, "ie/2011/si/336", "Regulation 1. Citation.",
         source="ie-legislation", doc_type=DocType.LEGISLATION,
         title="S.I. No. 336/2011 - European Communities (Electronic Communications "
               "Networks and Services) (Privacy and Electronic Communications) "
               "Regulations 2011.")
    _doc(catalogue, ts, "iehc/2024/20",
         "The defendant relies on regulation 5 of the European Communities (Electronic "
         "Communications Networks and Services) (Privacy and Electronic Communications) "
         "Regulations 2011.",
         source="ie-caselaw", decision_date=date(2024, 5, 1))

    extract_document(catalogue, ts, "iehc/2024/20")

    assert "ie/2011/si/336" in {e["dst_id"] for e in
                                catalogue.relations_for("iehc/2024/20") if e["dst_id"]}


def test_a_yearless_statute_title_never_becomes_a_corpus_wide_shorthand(catalogue):
    """"Data Protection Act" had been learned four ways over — as the GDPR (from a
    French CNIL page), as FOIA 2000, as an English judgment — and the GDPR reading was
    then applied to "section 117 of the Data Protection Act" in Irish judgments, where
    the GDPR has no sections at all. The year is what identifies an Act; a title without
    one is not a name the store may carry between documents."""
    from raglex.citations.extractor import is_statute_family_name, shorthand_defs

    assert is_statute_family_name("the Data Protection Acts")
    assert is_statute_family_name("Data Protection Act")
    assert not is_statute_family_name("Data Protection Act 2018")
    assert not is_statute_family_name("the 2018 Act")
    assert not is_statute_family_name("Vienna Convention")
    # An EU instrument's nickname is year-less too, but it names exactly one act.
    assert not is_statute_family_name("the Dublin III Regulation")

    text = ('under Regulation (EU) 2016/679 ("the Data Protection Act") the '
            'controller must act')
    assert not [d for d in shorthand_defs(text, extract_citations(text))
                if "Data Protection Act" in d["shorthand"]]


def test_recitals_pinpoint_to_the_instrument():
    by = {c.raw: c for c in extract_citations(
        "See Recital 47 of the GDPR, recital 65 of Regulation (EU) 2016/679, "
        "Recitals 26 and 27 of the GDPR, and recital (11) of the Digital Markets Act.")}
    assert by["Recital 47 of the GDPR"].candidate_id == "32016R0679"
    assert by["Recital 47 of the GDPR"].pinpoint == "Recital 47"
    assert by["recital 65 of Regulation (EU) 2016/679"].pinpoint == "Recital 65"
    assert by["Recitals 26 and 27 of the GDPR"].pinpoint == "Recitals 26 and 27"
    assert by["recital (11) of the Digital Markets Act"].candidate_id == "32022R1925"


def test_bare_recital_carries_forward_to_named_instrument():
    cites = extract_citations("The GDPR is central. Recital 47 explains consent.")
    rec = next(c for c in cites if c.raw == "Recital 47")
    assert rec.candidate_id == "32016R0679" and rec.pinpoint == "Recital 47"
    assert rec.method == "carry_forward"


def test_uk_gdpr_maps_to_the_assimilated_instrument_not_the_eu_original():
    # "the UK GDPR" is the domestic assimilated regulation (eur/2016/679), distinct from
    # the EU original (32016R0679) — and the article/recital must survive.
    by = {c.raw: c for c in extract_citations(
        "Article 20 of the UK GDPR and recital (26) of the UK GDPR apply.")}
    assert by["Article 20 of the UK GDPR"].candidate_id == "european/regulation/2016/0679"
    assert by["Article 20 of the UK GDPR"].pinpoint == "Article 20"
    assert by["recital (26) of the UK GDPR"].candidate_id == "european/regulation/2016/0679"
    assert by["recital (26) of the UK GDPR"].pinpoint == "Recital 26"


def test_uk_gdpr_full_name_is_one_complete_link():
    cites = extract_citations(
        "A request pursuant to Article 15 of the UK General Data Protection Regulation."
    )
    assert [(c.raw, c.candidate_id, c.pinpoint) for c in cites] == [(
        "Article 15 of the UK General Data Protection Regulation",
        "european/regulation/2016/0679", "Article 15",
    )]


def test_digital_regulation_names_resolve_with_subsection_pinpoints():
    by = {c.candidate_id: c for c in extract_citations(
        "Article 8(2) of the DMA and Article 5 of the DSA and the Law Enforcement Directive.")}
    assert by["32022R1925"].pinpoint == "Article 8(2)"   # DMA, subsection kept
    assert by["32022R2065"].pinpoint == "Article 5"      # DSA
    assert "32016L0680" in by                             # LED full name
    # the common word "led" (lower-case) must NOT resolve to the Law Enforcement Directive
    assert all(c.candidate_id != "32016L0680" for c in extract_citations("she led the team"))


def test_bare_dsa_needs_legal_context_not_a_duty_solicitor_scheme():
    assert not any(
        citation.candidate_id == "32022R2065"
        for citation in extract_citations(
            "The detainee obtained advice under a Duty Solicitor Advice (DSA) scheme; "
            "both the DSA scheme and the DSA surgery were available.",
            # A durable alias may predate the ambiguity gate; it must not bypass it.
            aliases={"DSA": "32022R2065"},
        )
    )
    assert any(
        citation.candidate_id == "32022R2065"
        for citation in extract_citations(
            "Article 34 DSA applies, as does the DSA."
        )
    )


def test_eu_guidance_links_eu_law_and_case_law_but_not_domestic_statute(catalogue, tmp_path):
    # An EDPB guidance document links EU legislation (CELEX), CJEU + ECHR case law
    # (ECLI) and English/Irish case-law neutral citations — all unambiguous — but a
    # bare domestic statute NAME is a cross-jurisdiction collision, kept as name-only.
    ts = TextStore(tmp_path / "text")
    t = ("This guidance concerns Article 17 of Regulation (EU) 2016/679; see "
         "ECLI:EU:C:2014:317, Smith v Jones [2020] EWCA Civ 99 and [2019] IESC 4. "
         "Section 5 of the Data Protection Act 2018 is mentioned in passing.")
    _doc(catalogue, ts, "edpb/guidelines-x", t, source="edpb", doc_type=DocType.GUIDANCE)
    extract_document(catalogue, ts, "edpb/guidelines-x")
    by_method = {}
    for c in catalogue.citations_for("edpb/guidelines-x"):
        by_method.setdefault(c["method"], []).append(c["candidate_id"])
    assert by_method["uk_act_section"] == [None]          # domestic statute name suppressed
    dsts = {e["dst_id"] for e in catalogue.relations_for("edpb/guidelines-x") if e["dst_id"]}
    # EU law, CJEU ECLI, and both English + Irish case-law citations DO link
    assert {"32016R0679", "ECLI:EU:C:2014:317", "ewca/civ/2020/99", "iesc/2019/4"} <= dsts


def test_irish_neutral_citations_mint_candidates_and_reporters_stay_maybe():
    by = {c.raw: c for c in extract_citations(
        "see [2008] IEHC 56, [2004] IESC 1, [1999] 1 IR 12 and [2001] 1 ILRM 22")}
    assert by["[2008] IEHC 56"].candidate_id == "iehc/2008/56"
    assert by["[2004] IESC 1"].candidate_id == "iesc/2004/1"
    assert by["[1999] 1 IR 12"].candidate_id is None      # Irish Reports: lookup-only
    assert by["[2001] 1 ILRM 22"].candidate_id is None    # ILRM: lookup-only


def test_commonwealth_neutral_citations_classified_by_jurisdiction():
    # CA/AU/NZ (and NI/Scotland) citations are understood BEFORE any import route
    # exists: candidates mint, and they bucket as pending case-law from their place.
    from raglex.adapters.bailii import external_link
    from raglex.citations.taxonomy import classify_candidate

    by = {c.raw: c for c in extract_citations(
        "see [2020] NZSC 12, 2019 SCC 65, [2020] HCA 5, [2020] NICA 5 and [2021] CSOH 100")}
    assert by["[2020] NZSC 12"].candidate_id == "nzsc/2020/12"
    assert by["2019 SCC 65"].candidate_id == "scc/2019/65"      # Canada is bracketless
    assert by["[2020] HCA 5"].candidate_id == "hca/2020/5"
    assert classify_candidate("nzsc/2020/12").category == "nz-caselaw"
    assert classify_candidate("scc/2019/65").category == "ca-caselaw"
    assert classify_candidate("hca/2020/5").category == "au-caselaw"
    # NI + Scotland are UK case-law with their court sub-type, never "other"
    assert classify_candidate("nica/2020/5").category == "uk-caselaw"
    assert classify_candidate("csoh/2021/100").subtype_label.startswith("Court of Session")
    # and each jurisdiction links to ITS institute, not a BAILII search that can't hit
    assert "canlii" in external_link("scc/2019/65", None)["url"]
    assert "austlii" in external_link("hca/2020/5", None)["url"]
    assert "nzlii" in external_link("nzsc/2020/12", None)["url"]


def test_external_link_prefers_direct_lii_pages_over_search():
    from raglex.adapters.bailii import external_link

    # A neutral-citation slug → a DIRECT judgment page on the right institute, not a search,
    # and now for Hong Kong / South Africa too (not just CA/AU/NZ).
    hk = external_link("hkcfa/2003/46", "[2003] HKCFA 46")
    assert hk["kind"] == "lii" and "hklii" in hk["url"] and "/HKCFA/2003/46" in hk["url"]
    za = external_link("zasca/2011/73", "[2011] ZASCA 73")
    assert za["kind"] == "lii" and "saflii" in za["url"]
    ca = external_link("scc/2011/10", "2011 SCC 10")
    assert ca["kind"] == "lii" and "canlii" in ca["url"] and "2011scc10" in ca["url"]
    # A UK neutral slug keeps its one-click BAILII RTF (upload imports under the slug).
    uk = external_link("ewca/civ/2005/324", "[2005] EWCA Civ 324")
    assert uk["kind"] == "rtf" and uk["url"].endswith(".rtf")
    # A classic report with no constructible page → a BAILII search fallback.
    ac = external_link(None, "[1982] AC 510")
    assert ac["kind"] == "search" and "bailii" in ac["url"]


def test_commonwealth_and_scots_reporters_stay_candidate_less():
    # ordinal Canadian series, Australian reports, and Scots bare-year reports are
    # recognised as report citations (lookup-only) — never fake court slugs
    for t in ["(1990) 70 DLR (4th) 385", "(1976) 60 CCC (2d) 30", "[1992] 175 CLR 1",
              "[1990] 2 SCR 217", "(1985) 17 A Crim R 1", "[1971] NZLR 1041",
              "2012 SC 1", "2011 SLT 651"]:
        cs = extract_citations(t)
        assert cs and all(c.candidate_id is None for c in cs), t
        assert all(c.entity_kind == "case" for c in cs), t


def test_eu_treaty_and_charter_articles_are_recognised():
    # TEU/TFEU/Charter were unrecognised, so the reference vanished and a bare
    # "Article 6" then carried forward to the last-named directive (the flagged
    # Charter-vs-Directive mix-up). Sub-article pinpoints ride along.
    def cand(text, want):
        cs = extract_citations(text)
        return any(c.candidate_id == want for c in cs)

    assert cand("as guaranteed by Article 4(2) TEU", "12016M")
    assert cand("Article 267 of the Treaty on the Functioning of the European Union", "12016E")
    assert cand("Article 52(1) of the Charter of Fundamental Rights", "12012P")
    # the sub-article is the pinpoint
    c = next(c for c in extract_citations("Article 4(2) TEU") if c.candidate_id == "12016M")
    assert c.pinpoint == "Article 4(2)"


def test_multi_article_lists_link_every_article_to_the_instrument():
    # "Articles 7, 8 and 11 and Article 52(1) of the Charter" — all four to the
    # Charter, not just the one adjacent to the name (flags 5, 6)
    cs = extract_citations(
        "Articles 7, 8 and 11 and Article 52(1) of the Charter of Fundamental Rights")
    charter = {c.pinpoint for c in cs if c.candidate_id == "12012P"}
    assert charter == {"Article 7", "Article 8", "Article 11", "Article 52(1)"}

    # a numbered instrument, where the grammar previously lost the whole article list
    cs = extract_citations("Articles 7 and 8 of Directive 2002/58")
    pins = {c.pinpoint for c in cs if c.candidate_id == "32002L0058" and c.pinpoint}
    assert {"Article 7", "Article 8"} <= pins

    # "Articles 4 and 6 of the Charter" — nothing reached the single-article grammar,
    # so the list pass must resolve the Charter itself
    cs = extract_citations("Articles 4 and 6 of the Charter of Fundamental Rights")
    assert {c.pinpoint for c in cs if c.candidate_id == "12012P"} == {"Article 4", "Article 6"}

    # Nested points and an Oxford comma occur in amending acts and GDPR judgments.
    cs = extract_citations(
        "Article 50(7), Article 56(6), and Article 72(3) "
        "of Regulation (EU) 2024/1689"
    )
    assert {c.pinpoint for c in cs if c.candidate_id == "32024R1689"} == {
        "Article 50(7)", "Article 56(6)", "Article 72(3)",
    }
    cs = extract_citations("Articles 6(1)(c), 6(1)(e) and 9(2)(h) of the GDPR")
    assert {c.pinpoint for c in cs
            if c.candidate_id == "32016R0679" and c.pinpoint} == {
        "Article 6(1)(c)", "Article 6(1)(e)", "Article 9(2)(h)",
    }


def test_that_act_carry_forward_keeps_nested_pinpoint():
    cs = extract_citations(
        "The Data Protection Act 2018 applies (see section 3(9) of that Act)."
    )
    assert any(c.candidate_id == "ukpga/2018/12" and c.pinpoint == "s. 3(9)"
               for c in cs)


def test_single_instrument_guidance_title_supplies_default_for_orphan_articles():
    from raglex.citations.stage import _home_of

    doc = {
        "doc_type": "guidance",
        "title": "Guidelines on transparency obligations under Article 50 of the AI Act",
        "meta_json": "{}",
    }
    assert _home_of(doc) == ("32024R1689", "regulation")
    cs = extract_citations(
        "Regulation (EU) 2024/1689 is the governing law. Directive 2011/83/EU is "
        "relevant to consumers. Article 50(2) requires a disclosure.",
        home_id="32024R1689", home_kind="regulation",
    )
    pin = next(c for c in cs if c.raw == "Article 50(2)")
    assert pin.candidate_id == "32024R1689"


def test_eu_directive_suffix_is_preserved_and_that_directive_range_expands():
    text = ("Directive 2000/31/EC applies. Articles 12 to 15 of that Directive "
            "provide the relevant safeguards.")
    cs = extract_citations(text)
    numeric = next(c for c in cs if c.method == "eu_instrument_numeric")
    assert numeric.raw == "Directive 2000/31/EC"
    assert {c.pinpoint for c in cs if c.candidate_id == "32000L0031"} >= {
        "Article 12", "Article 13", "Article 14", "Article 15"}


def test_named_statute_keeps_spaced_nested_pinpoint():
    c = next(c for c in extract_citations(
        "section 28(6) (b) of the Crime (Sentences) Act 1997")
        if c.method == "uk_statute_named")
    assert c.pinpoint == "s. 28(6)(b)"


def test_case_shortnames_handle_lowercase_accents_and_parenthesised_parties():
    text = ("Mouvement laïque québécois v. Saguenay (City), 2015 SCC 16; "
            "Tervita Corp. v. Canada (Commissioner of Competition), 2015 SCC 3. "
            "Saguenay, at para. 46; Tervita, at para. 35.")
    sh = [c for c in extract_citations(text) if c.method == "shorthand"]
    assert {(c.raw.split(",")[0], c.candidate_id, c.pinpoint) for c in sh} >= {
        ("Saguenay", "scc/2015/16", "para 46"),
        ("Tervita", "scc/2015/3", "para 35"),
    }


def test_line_initial_colon_statute_shorthands_carry_provision_pinpoints():
    text = (
        "“the 1967 Act”: Leasehold Reform Act 1967.\n"
        "LRA: Land Registration Act 2002.\n"
        "Section 1(2) of the 1967 Act applies, with s. 3 of LRA."
    )
    sh = [c for c in extract_citations(text) if c.method == "shorthand"]
    assert {(c.candidate_id, c.pinpoint) for c in sh} >= {
        ("ukpga/1967/88", "s. 1(2)"),
        ("ukpga/2002/9", "s. 3"),
    }


def test_line_initial_colon_si_shorthands_resolve_series_numbers():
    text = (
        "GPSR: General Product Safety Regulations 2005, SI No 1803.\n"
        "BPRs: Business Protection from Misleading Marketing Regulations 2008, "
        "SI No 1276.\n"
        "Regulation 7 of GPSR and regulation 4 of BPRs apply."
    )
    sh = [c for c in extract_citations(text) if c.method == "shorthand"]
    assert {(c.candidate_id, c.pinpoint) for c in sh} >= {
        ("uksi/2005/1803", "reg. 7"),
        ("uksi/2008/1276", "reg. 4"),
    }


def test_lawcom_si_series_variants_and_inline_acronyms():
    text = (
        "GPSR: General Product Safety Regulations 2005 SI 2005/1803.\n"
        "The General Product Safety Regulations SI 2005 No 1803 (GPSR).\n"
        "Business Protection from Misleading Marketing Regulations 2008 "
        "(BPRs) (SI 2008/1276), reg 15. "
        "GPSR, reg 5. BPRs, regs 3, 13(1) and 13(4)."
    )
    cites = extract_citations(text)
    assert any(
        c.method == "uk_si_named" and c.candidate_id == "uksi/2005/1803"
        for c in cites
    )
    assert any(
        c.method == "uk_si_named" and c.candidate_id == "uksi/2008/1276"
        for c in cites
    )
    sh = [c for c in cites if c.method == "shorthand"]
    assert {(c.candidate_id, c.pinpoint) for c in sh} >= {
        ("uksi/2005/1803", "reg. 5"),
        ("uksi/2008/1276", "reg. 3, 13(1) and 13(4)"),
    }


def test_colon_shorthand_requires_a_short_paragraph_initial_label():
    text = (
        "This prose mentions “LRA”: Land Registration Act 2002.\n"
        "A label far beyond fifteen characters: Leasehold Reform Act 1967.\n"
        "Section 3 of LRA and section 1 of the 1967 Act."
    )
    assert not any(c.method == "shorthand" for c in extract_citations(text))


def test_cfreu_is_an_unambiguous_charter_name():
    c = next(c for c in extract_citations("Article 47 CFREU") if c.candidate_id == "12012P")
    assert c.pinpoint == "Article 47"


def test_bare_statutory_instrument_series_form_resolves_on_its_own():
    """`SI 2003/2426` with no short title in front of it.

    The same citation inside a longer sentence resolved to uksi/2003/2426 all along, so
    a lookup of it alone answered "not held, not routable" about an instrument the
    corpus already had.
    """
    from raglex.citations import extract_citations, grammar_citations

    for text in ("SI 2003/2426", "S.I. 2003 No. 2426", "S.I. 2003/2426"):
        found = grammar_citations(text)
        assert [c.candidate_id for c in found] == ["uksi/2003/2426"], text

    # A stray "SI" is not a citation, and the named form still wins the overlap.
    assert grammar_citations("SI units are used throughout") == []
    named = extract_citations(
        "the Privacy and Electronic Communications (EC Directive) Regulations 2003, "
        "SI 2003/2426 applies.")
    assert [c.candidate_id for c in named] == ["uksi/2003/2426"]


def test_framework_decisions_take_the_f_descriptor_not_d():
    """"Council Framework Decision 2008/977/JHA" is CELEX 32008F0977, not …D0977.

    Matching only the word "Decision" built an id that does not exist. On the live
    corpus 659 citations resolved to the resulting empty stub while the real act,
    harvested correctly under 32008F0977, held three.
    """
    by = {c.candidate_id: c for c in extract_citations(
        "Council Framework Decision 2008/977/JHA of 27 November 2008 on the protection "
        "of personal data, and Council Decision 2008/615/JHA on cross-border cooperation.")}
    assert "32008F0977" in by                 # framework decision → F
    assert "32008D0615" in by                 # an ordinary Council Decision stays D
    assert "32008D0977" not in by


def test_an_issuing_body_before_the_instrument_keeps_the_pinpoint():
    """"Article 3 of COUNCIL Directive 93/13/EEC" silently lost its Article.

    The pattern allowed "of the" before the instrument kind but not the body that
    issued it, so the pinpoint fell outside the match and the edge landed on the whole
    directive — for one of the commonest citation forms in EU and UK material.
    """
    by = {c.raw: c for c in extract_citations(
        "Article 3 of Council Directive 93/13/EEC, Article 5 of Commission Implementing "
        "Regulation (EU) 2015/1998, and recital 12 of Council Directive 93/13/EEC.")}
    pinpoints = {(c.candidate_id, c.pinpoint) for c in by.values()}
    assert ("31993L0013", "Article 3") in pinpoints
    assert ("32015R1998", "Article 5") in pinpoints
    assert ("31993L0013", "Recital 12") in pinpoints


def test_pecr_is_reachable_by_its_name_and_acronym():
    """An SI was unreachable by name — only by its series number.

    `uk_statute_named` matches "<Title> Act|Measure <year>" and the gazetteer holds
    Acts, so an instrument called "… Regulations 2003" was invisible to both; the only
    route was `uk_si_named`, which needs "SI 2003/2426" written out. A judgment saying
    "regulation 6 of PECR" resolved to nothing, which is why an instrument at the centre
    of UK e-privacy law held 91 edges. SIs are pinpointed by REGULATION, so the pinpoint
    has to meet the segment labels ("reg. 6"), not an Act's "s. 6".
    """
    for text, pinpoint in (
        ("a breach of PECR", None),
        ("regulation 6 of PECR", "reg. 6"),
        ("reg 6 PECR", "reg. 6"),
        ("PECR reg 21(1)(b)", "reg. 21(1)(b)"),
        ("regulation 6 of the Privacy and Electronic Communications "
         "(EC Directive) Regulations 2003", "reg. 6"),
        ("THE PRIVACY AND ELECTRONIC COMMUNICATIONS REGULATIONS 2003", None),
    ):
        got = [(c.candidate_id, c.pinpoint) for c in extract_citations(text)]
        assert got == [("uksi/2003/2426", pinpoint)], text

    # The bare acronym is upper-case only, and never inside a longer word.
    for text in ("specification pecr values", "the PECRs were amended",
                 "Pecr is not a word here"):
        assert not extract_citations(text), text


def test_one_reference_written_two_ways_is_one_citation():
    """"the X Regulations 2003, SI 2003/2426" is a name and its series number, not two
    citations. Two grammars matched it in spans that merely OVERLAPPED — neither
    containing the other — so containment-based dedupe let both through."""
    cites = extract_citations(
        "the Privacy and Electronic Communications (EC Directive) Regulations 2003, "
        "SI 2003/2426 applies.")
    assert [c.candidate_id for c in cites] == ["uksi/2003/2426"]

    # …but two genuinely different pinpoints of one instrument remain two citations.
    pins = {c.pinpoint for c in extract_citations(
        "Article 5 and Article 17 of Regulation (EU) 2016/679")}
    assert pins == {"Article 5", "Article 17"}


def test_every_irish_source_is_gated_not_just_the_case_law_feed(catalogue, tmp_path):
    """A Data Protection Commission inquiry is as Irish as a High Court judgment.

    The gate named ie-caselaw and the Irish court codes, which missed six sources —
    ie-dpc, ie-dpc-guidance, ie-ccpc-mergers, ie-revenue-tdm, ie-tax-appeals and
    ie-legislation. So a DPC inquiry citing "section 133 of the Data Protection Act
    2018", meaning the Oireachtas Act in an Irish statutory inquiry, linked to the UK
    Act — and survived a repair that reported success.
    """
    from raglex.citations.stage import _is_irish_host

    class _Doc(dict):
        def __getitem__(self, key):
            return super().get(key)

    for source, stable_id, court in (
        ("ie-dpc", "ie/dpc/inquiry-limerick-city-and-county-council", "dpa-ie"),
        ("ie-dpc-guidance", "ie/dpc-guidance/1", None),
        ("ie-ccpc-mergers", "ie/ccpc/m-24-001", None),
        ("ie-revenue-tdm", "ie/revenue/tdm-01", None),
        ("ie-tax-appeals", "ie/tax/2024-01", None),
        ("ie-legislation", "ie/act/2018/7", None),
        ("ie-caselaw", "iehc/2024/1", "iehc"),
    ):
        assert _is_irish_host(_Doc(source=source, stable_id=stable_id, court=court)), source

    # …and nothing else is swept in.
    for source, stable_id, court in (
        ("uk-caselaw", "ewhc/admin/2024/1", "ewhc"),
        ("edpb", "edpb/guidelines/1", None),
        ("ie2-not-a-source", "iexx/1", None),
    ):
        assert not _is_irish_host(_Doc(source=source, stable_id=stable_id, court=court))

    # End to end: the UK Act is refused inside a DPC inquiry.
    ts = TextStore(tmp_path / "text")
    text = ("The Commission relied on section 133 of the Data Protection Act 2018 and "
            "Article 5 of Regulation (EU) 2016/679.")
    _doc(catalogue, ts, "ie/dpc/inquiry-x", text, source="ie-dpc")
    extract_document(catalogue, ts, "ie/dpc/inquiry-x")
    dsts = {e["dst_id"] for e in catalogue.relations_for("ie/dpc/inquiry-x") if e["dst_id"]}
    assert "ukpga/2018/12" not in dsts
    assert "32016R0679" in dsts          # the EU citation is unambiguous and survives


# -- EU short-name pinpoints: annexes, letter-points, and the "point (a)" forms -----
# Found on three EU codes of practice: every "Annex XII AI Act" and every
# "Article 53(1)(a) AI Act" collapsed to a bare "AI Act" with no pinpoint at all —
# and an unparsed prefix is worse than a lost pinpoint, because the orphaned
# "Article 53(1)(a)" then falls to carry-forward and lands on the last instrument named.
def _pin(text: str):
    """The pinpoint of the longest citation found in ``text``."""
    from raglex.citations import extract_citations

    cites = [c for c in extract_citations(text) if c.candidate_id]
    if not cites:
        return None, None
    best = max(cites, key=lambda c: len(c.raw or ""))
    return best.candidate_id, best.pinpoint


@pytest.mark.parametrize("text,celex,pinpoint", [
    # annexes — where these instruments put their substantive obligations
    ("Annex XII AI Act", "32024R1689", "Annex XII"),
    ("Annex IV of the AI Act", "32024R1689", "Annex IV"),
    ("Annex XI, Section 1 AI Act", "32024R1689", "Annex XI, Section 1"),
    # the letter-point form EU drafting actually uses
    ("Article 53(2)(a) AI Act", "32024R1689", "Article 53(2)(a)"),
    ("Article 3(1)(b) of the DSA", "32022R2065", "Article 3(1)(b)"),
    ("Article 6(1)(iii) GDPR", "32016R0679", "Article 6(1)(iii)"),
    # written long, folded to the same anchor — one provision, one anchor
    ("Article 53(2), point (a) AI Act", "32024R1689", "Article 53(2)(a)"),
    ("Article 53, paragraph 2 AI Act", "32024R1689", "Article 53(2)"),
    # what already worked, and must keep working
    ("Article 53(2) AI Act", "32024R1689", "Article 53(2)"),
    ("Art. 17 GDPR", "32016R0679", "Article 17"),
    ("Recital 12 of the AI Act", "32024R1689", "Recital 12"),
])
def test_eu_short_name_pinpoint_forms(text, celex, pinpoint):
    assert _pin(text) == (celex, pinpoint)


@pytest.mark.parametrize("text", [
    "EVIDENCE LED AT TRIAL",          # ALL-CAPS prose, not the Law Enforcement Directive
    "both the DSA scheme applies",    # Duty Solicitor Advice, not the Digital Services Act
    "ASU AVG Ltd",                    # a company name, not the Dutch GDPR
])
def test_ambiguous_acronym_guards_survive_the_wider_pinpoint(text):
    """The wider prefix must not weaken the context these acronyms need to resolve."""
    assert _pin(text) == (None, None)


# -- ECtHR OSCOLA: the case's OWN application number, not every one in its text ----
def test_echr_oscola_prefers_the_assigned_application_number():
    """HUDOC has two fields and only one is identity. `extractedappno` is scraped from
    the JUDGMENT TEXT, so a Grand Chamber judgment's is every authority it cites — and
    the extractor cannot tell an ECtHR application number from a CJEU case number. Delfi
    carried ~70, including Google France (236/08) and Google Spain (131/12)."""
    from raglex.citations.oscola import cite

    doc = {"title": "CASE OF DELFI AS v. ESTONIA", "source": "echr", "court": "ECHR",
           "doc_type": "judgment", "decision_date": "2015-06-16",
           "stable_id": "ECLI:CE:ECHR:2015:0616JUD006456909"}
    meta = {"appno": "64569/09", "doctypebranch": "GRANDCHAMBER", "kpdate": "2015-06-16",
            "extractedappno": "64569/09;236/08;238/08;131/12;291/13;3111/10;3002/03"}
    text = cite(doc, meta)["text"]
    assert "App No 64569/09" in text
    for cjeu in ("236/08", "131/12", "291/13"):
        assert cjeu not in text


def test_echr_oscola_caps_the_fallback_and_says_so():
    """With no assigned number the extracted list is all there is — but it is a text
    scrape, so it is capped and marked rather than printed entire."""
    from raglex.citations.oscola import cite

    doc = {"title": "CASE OF X v Y", "source": "echr", "court": "ECHR",
           "doc_type": "judgment", "stable_id": "x"}
    text = cite(doc, {"appno": "", "extractedappno": "1/11;2/22;3/33;4/44;5/55"})["text"]
    assert "App Nos 1/11; 2/22; 3/33 and others" in text


def test_echr_oscola_keeps_genuinely_joined_applications():
    from raglex.citations.oscola import cite

    doc = {"title": "CASE OF X v Y", "source": "echr", "court": "ECHR",
           "doc_type": "judgment", "stable_id": "x"}
    assert "App Nos 123/45; 678/90" in cite(doc, {"appno": "123/45; 678/90"})["text"]


def _pins(text: str) -> set[tuple[str, str | None]]:
    from raglex.citations import extract_citations

    return {(c.candidate_id, c.pinpoint) for c in extract_citations(text)}


def test_annex_points_are_pinpoints_in_both_orders():
    """An annex is pinned to a POINT as often as an article is to a paragraph.

    Wind Tre (C-54/17) turns entirely on Annex I, point 29 of the UCPD and says so
    fourteen times, including in the operative ruling — and every one of those was
    recorded as a bare reference to the directive, because the grammar knew "Article N"
    and "Recital N" and nothing else. Both orders occur in ordinary drafting and mean the
    same provision, so both must fold to one anchor or the citations scatter.
    """
    assert ("32005L0029", "Annex I, point 29") in _pins(
        "the practice in Annex I, point 29 to Directive 2005/29 is unfair")
    assert ("32005L0029", "Annex I, point 29") in _pins(
        "point 29 of Annex I to the Unfair Commercial Practices Directive")
    assert ("32005L0029", "Annex I, point 14") in _pins("Annex I, point 14 UCPD")
    # "to", not only "of": an annex is cited "Annex I TO Directive 2005/29/EC", and that
    # connector was rejected, so the reference degraded to the bare instrument.
    assert ("32005L0029", "Annex I") in _pins("Annex I to Directive 2005/29/EC")
    # unchanged forms
    assert ("32024R1689", "Annex XI, Section 1") in _pins("Annex XI, Section 1 AI Act")
    assert ("32016R0679", "Article 17") in _pins("Article 17 of Regulation (EU) 2016/679")


def test_instrument_cited_by_number_keeps_the_pinpoints_the_named_form_keeps():
    """eu_instrument_numeric carried its own "Article N"-only prefix.

    So an instrument cited by NUMBER lost every annex and letter-point pinpoint that the
    same instrument cited by NAME kept. The citation still resolved, which is what made
    the loss invisible — it just arrived pinned to nothing in particular.
    """
    assert ("32024R1689", "Article 53(2)(a)") in _pins(
        "Article 53(2)(a) of Regulation (EU) 2024/1689")
    assert ("32005L0029", "Annex I") in _pins("Annex I to Directive 2005/29/EC")


def test_bare_annex_and_schedule_points_carry_forward():
    """The two-level bare forms, which the single-cue pattern could not express.

    An annex is numbered in ROMAN, so the bare scanner's arabic ``num`` never matched it
    and "Annex I" was invisible to carry-forward entirely; and a point WITHIN an annex or
    schedule had nowhere to attach.
    """
    eu = ("The dispute concerns Directive 2005/29/EC. The Court holds that the practice "
          "falls within Annex I, point 29. It follows from point 29 of Annex I that "
          "inertia selling is unfair. See also Annex II.")
    assert _pins(eu) >= {
        ("32005L0029", "Annex I, point 29"), ("32005L0029", "Annex II")}

    uk = ("The claim arises under the Data Protection Act 2018. The judge considered "
          "paragraph 27 of Schedule 1 and also Schedule 1, paragraph 31. Nothing turns "
          "on Schedule 2. Section 45 applies.")
    assert _pins(uk) >= {
        ("ukpga/2018/12", "Sch. 1, para 27"),
        ("ukpga/2018/12", "Sch. 1, para 31"),
        ("ukpga/2018/12", "Sch. 2"),          # the bare form still resolves as before
        ("ukpga/2018/12", "s. 45"),
    }
    # and the compound must not ALSO leave the poorer bare citation behind
    assert ("ukpga/2018/12", "para 27") not in _pins(uk)


def test_annex_anchor_keys_fold_roman_numerals():
    """Every annex anchor and annex segment label used to fold to no key at all.

    ``_anchor_key`` only understood arabic numbers, so "Annex I" produced nothing — the
    citations existed but could never join the annex segment they were about, which is
    why an anchor-scoped query for an annex returned zero however many edges there were.
    """
    from raglex.facade import _anchor_key, _anchor_sql_prefixes

    assert _anchor_key("Annex I") == "annex:1"
    assert _anchor_key("Annexe II") == "annex:2"           # the French spelling
    # Once the annex has native point segments, the point stays independently citable.
    assert _anchor_key("Annex I, point 29") == "annex:1:pt:29"
    assert _anchor_key("point 29 of Annex I") == "annex:1:pt:29"
    # the segment label carries the annex's TITLE and must still meet the bare anchor
    assert _anchor_key(
        "ANNEX I COMMERCIAL PRACTICES WHICH ARE IN ALL CIRCUMSTANCES CONSIDERED UNFAIR"
    ) == "annex:1"
    # Roman and arabic fold together — Wind Tre writes "Annex I, point 29" twelve times
    # and "Annex 1, point 29" once, for the same provision of the same directive.
    assert _anchor_key("Annex 1, point 29") == _anchor_key("Annex I, point 29")
    # ...but the SQL guard must still look for what the corpus actually STORES, which for
    # an annex is the roman spelling. Guarding on arabic alone would match nothing.
    assert _anchor_sql_prefixes("Annex I") == ["annex1", "annexi"]
    assert _anchor_sql_prefixes("Annex I, point 29") == [
        "annex1point29", "annexipoint29", "point29ofannex1", "point29ofannexi"]
    # a roman numeral must not be read out of a word ("Annex Introduction")
    assert _anchor_key("Annex Introduction") is None


def test_annex_cue_does_not_cross_a_line_break():
    """A CJEU judgment numbers its paragraphs at the start of a line.

    "…by point 29 of that annex.\\n\\n42 Annex I, point 29 of Directive 2005/29…" offered
    the word "annex" and the paragraph number "42" to a newline-crossing gap, and minted
    a citation to a non-existent Annex 42.
    """
    text = ("Directive 2005/29/EC applies. The practice is covered by those listed in "
            "Annex I and, particularly, by point 29 of that annex.\n\n"
            "42 Annex I, point 29 of Directive 2005/29 provides that demands are unfair.")
    pins = _pins(text)
    assert ("32005L0029", "Annex 42") not in pins
    assert ("32005L0029", "Annex I, point 29") in pins


def test_annex_guards_reject_the_sentence_end_and_named_host_forms():
    """The three false positives a sample of the live corpus threw up.

    "Annex" is never abbreviated with a full stop (unlike "Sch." and "para."), so a dot
    after it always ends a sentence and the number that follows belongs to the NEXT one.
    And an annex that names its own host — "Annex 9 to the Convention on International
    Civil Aviation" — is not an annex of whatever instrument happens to have been named
    last, which is the only thing carry-forward could attach it to.
    """
    def annex_pins(text):
        return {p for _, p in _pins(text) if (p or "").startswith(("Annex", "Sch."))}

    # a clause number after a sentence-final "Annex."
    assert not annex_pins(
        "Directive 72/245/EEC applies. It shall be deemed to comply with paragraph 6.9 "
        "of this Annex. 8.6. The loss of function of receivers during the test.")
    # a CJEU paragraph number after a sentence-final "annex."
    assert not annex_pins(
        "Directive 2005/29/EC applies. In accordance with point 8 of that annex. "
        "24. The referring court considers that the practice is unfair.")
    # the annex belongs to a treaty the text names, not to the last EU instrument
    assert not annex_pins(
        "Regulation (EU) 2016/679 applies. A transit visa by way of exception from the "
        "principle laid down in Annex 9 to the Convention on International Civil Aviation.")
    assert not annex_pins(
        "Regulation (EU) 2016/679 applies. The Understanding is in Annex 2 to the WTO "
        "Agreement.")
    # an instrument referring to its OWN annex
    assert not annex_pins(
        "Regulation (EU) 2016/679 applies. The variables are identified in this Annex 1.")

    # ...and none of that costs the real ones
    assert annex_pins(
        "Directive 2005/29/EC applies. The practice falls within Annex I, point 29."
    ) == {"Annex I, point 29"}


def test_extraction_budget_scales_with_document_length():
    """The guard must kill RUNAWAY extraction, not merely large documents.

    A flat 90s wall-clock could not tell catastrophic backtracking (super-linear, never
    finishes) from a document that is simply enormous, so it silently dropped the biggest
    documents in the corpus — a CMA market investigation whose text is 19 MB, where the
    grammar pass alone measures 48s, the Communications Act at 2 MB, and most of the Law
    Commission's reports. Those documents cite the most, and they were the ones ending up
    with no citations at all.
    """
    from raglex.citations.stage import _ExtractionGuard

    base = _ExtractionGuard.timeout_s()
    assert _ExtractionGuard.budget_for("x" * 50_000) == base + 0.5      # ordinary: as before
    assert _ExtractionGuard.budget_for("x" * 2_000_000) > base * 1.2    # the Communications Act
    assert _ExtractionGuard.budget_for("x" * 19_000_000) > 250          # the CMA investigation
    # ...but still bounded, so a pathological document dies rather than hanging the pool
    assert _ExtractionGuard.budget_for("x" * 10_000_000_000) <= 900
    assert _ExtractionGuard.budget_for(None) == base


def test_party_lookback_stops_at_a_field_label():
    """Traced from the flagged table: the top entries in the corpus-wide shorthand
    store were not nouns anyone forgot to blocklist — they were report HEADERS.

    Australian and Canadian case reports are field-labelled documents, and the label
    sits immediately before the party name::

        Medium Neutral Citation:  Ratewave Pty Limited v BJ Illingby [2017] NSWCA 103
        Library Sheet - R. v. Paul
        Cases cited: Foo Ltd v Bar Ltd

    The lookback ran straight through the separator, so the first party read as "Medium
    Neutral Citation: Ratewave Pty Limited" and its short form as "Medium Neutral" —
    which the store then carried into 18,692 documents. "Cases cited:", "Library Sheet"
    and "Citation: R" (4,969 and 4,597 more) arrived by the identical route. No case name
    has ever contained a colon, so the boundary costs nothing.
    """
    from raglex.citations.extractor import _CASE_NAME_BEFORE, _party_short_form

    def parties(text):
        m = _CASE_NAME_BEFORE.search(text)
        return (None, None) if not m else (
            _party_short_form(m.group("p1")), _party_short_form(m.group("p2")))

    # the label is dropped and the REAL party is found instead of being missed
    assert parties("Medium Neutral Citation:  Ratewave Pty Limited v BJ Illingby, ") == (
        "Ratewave Pty", "BJ Illingby")
    assert parties("Cases cited: Foo Ltd v Bar Ltd, ") == ("Foo", "Bar")
    assert parties("Library Sheet - R. v. Paul, ")[1] == "Paul"

    # ...and ordinary party names are untouched
    assert parties("Dunsmuir v. New Brunswick, ") == ("Dunsmuir", "New Brunswick")
    assert parties("See Suncor Energy Inc v Alberta, ") == ("Suncor Energy", "Alberta")
    assert parties("Mouvement laïque québécois v. Saguenay (City), ")[0] == "Mouvement laïque"


def test_a_colon_bearing_name_is_never_a_shorthand():
    """The read-side half, which retires stored entries without waiting for a purge."""
    from raglex.citations.extractor import valid_shorthand

    assert valid_shorthand("Cases cited:") is False
    assert valid_shorthand("CITATION :") is False
    assert valid_shorthand("Citation: R") is False
    # real names keep working
    assert valid_shorthand("Dunsmuir") is True
    assert valid_shorthand("CPIA") is True
    assert valid_shorthand("the Vienna Convention") is True


def test_a_judge_and_a_foreign_party_label_are_never_shorthands():
    """Both found by auditing what the ≥3-document gate actually let through on the live
    store: "Nicklin J" (60 documents) stood for the judgment he wrote, so every later
    mention of the judge linked to it; VERZOEKSTER / EISER / Klaagster are the party
    labels printed in every Dutch judgment's header, learned as names for whichever
    statute the judgment cites. The generic-role list was English-only."""
    from raglex.citations.extractor import valid_shorthand

    for junk in ("Nicklin J", "Smith LJ", "Denning MR", "Lord Reed PSC",
                 "VERZOEKSTER", "EISER", "Klaagster", "Kläger", "requérante",
                 "de Staat"):
        assert valid_shorthand(junk) is False, junk
    for good in ("Vavilov", "Haida Nation", "CJA 1988", "the 1996 Act", "TFEU",
                 "Federal Courts Act", "MR Smith Ltd"):
        assert valid_shorthand(good) is True, good


def test_truncating_an_office_cannot_manufacture_a_generic_party():
    """_party_short_form tested the FULL party against the generic list and only then
    truncated it to its leading words, so the truncation MADE the generic party the list
    exists to stop::

        "Secretary of State"                          -> blocked (exact match)
        "Secretary of State for the Home Department"  -> not blocked -> 'Secretary'
        "Commissioners for Her Majesty's Revenue…"    -> 'Commissioners'
        "Supreme Court of Canada"                     -> 'Supreme Court'

    Each of those then stood for whichever case the store had filed it under, in every
    document that cites that case — and every jurisdiction has thousands of them."""
    from raglex.citations.extractor import _party_short_form

    for party in ("Secretary of State for the Home Department",
                  "Secretary of State for Work and Pensions",
                  "Commissioners for Her Majesty's Revenue and Customs",
                  "Supreme Court of Canada",
                  "Attorney General for Northern Ireland",
                  "Director of Public Prosecutions for England"):
        assert _party_short_form(party) is None, party

    # a one-word generic prefix must NOT take a real name down with it
    assert _party_short_form("State Street Bank") == "State Street"
    assert _party_short_form("Crown Holdings Inc") == "Crown Holdings"
    assert _party_short_form("Dunsmuir") == "Dunsmuir"
    assert _party_short_form("Suncor Energy Inc") == "Suncor Energy"


def test_a_bracketed_short_name_belongs_to_the_nearest_antecedent():
    """From O'Connor v Bar Standards Board (uksc/2017/78)::

        "…claims damages under the Human Rights Act 1998 against the respondent, the Bar
         Standards Board ("the BSB"), alleging discrimination…"

    The bracket sits 55 characters after the Act and no intervening word reaches the
    12-letter guard, so "the BSB" was filed as a shorthand for the Human Rights Act —
    and rendered 54 links to it in one document. The answer was in the gap: B-S-B are
    the initials of the body named there, not of the statute.

    The gap is also what keeps the ordinary forms working: an EMPTY one
    (``Act 1998 ("HRA")``) and an APPOSITIVE name that is part of the citation's own
    reference (``Case C-131/12 Google Spain SL v AEPD ("Google Spain")``)."""
    from raglex.citations.extractor import _antecedent_owns_definition as owns

    # a body introduced by prose owns its own abbreviation
    assert owns(" against the respondent, the Bar Standards Board ",
                "the BSB", "Human Rights Act 1998")
    assert owns(". The Government of the United Kingdom ",
                "the Government", "Article 6 of the Convention")
    assert owns(" the Information Commissioner ",
                "The Commissioner", "Freedom of Information Act 2000")
    # …but a name the CITATION yields is the citation's, wherever the body stands
    assert not owns(", on which the respondent, the Bar Standards Board, relies ",
                    "the HRA", "Human Rights Act 1998")
    # …and the ordinary shapes are untouched
    assert not owns("", "HRA", "Human Rights Act 1998")
    assert not owns(" at para 64 ", "Suncor", "2021 FC 138")
    assert not owns(" Google Spain SL v AEPD [2014] ECR I-317 ",
                    "Google Spain", "C-131/12")
    assert not owns(" Tele2 Sverige AB v Post- och telestyrelsen ",
                    "Tele2", "Cases C-203/15")


def test_the_bsb_definition_is_not_learned_end_to_end():
    """The same case through the real extractor: the Act is still cited, and the
    document's own later "the BSB" mentions link to nothing."""
    from raglex.citations import extract_citations
    from raglex.citations.extractor import shorthand_defs

    text = ("The appellant claims damages under the Human Rights Act 1998 against the "
            "respondent, the Bar Standards Board (\"the BSB\"), alleging discrimination. "
            "The BSB submits that the claim is out of time. The BSB relies on delay.")
    cites = extract_citations(text)
    assert any(c.candidate_id == "ukpga/1998/42" for c in cites)
    assert not [d for d in shorthand_defs(text, cites) if "BSB" in d["shorthand"]]
    assert not [c for c in cites if c.method == "shorthand"]


def test_pleading_pinpoints_that_read_as_written_law_resolve():
    """Four defects reported from live OJ application notices, all in one sentence
    shape a pleading uses constantly. Each previously either vanished or, worse,
    carried forward onto whatever instrument was named last."""
    from raglex.citations import extract_citations

    def links(text):
        return {(c.candidate_id, c.pinpoint) for c in extract_citations(text)}

    # A sub-point is LETTERED under a numbered paragraph. Requiring digits threw the
    # whole citation away rather than degrading to "Article 41(2)".
    assert ("12012P", "Article 41(2)(c)") in links(
        "in breach of Article 41(2)(c) of the Charter of Fundamental Rights of the "
        "European Union")
    # The paragraph may be spelled out, in English. This resolved to nothing, so a
    # bare "Article 296" then carried forward to the last-named regulation.
    tfeu = links("failed to state reasons, in breach of Article 8(1) of Regulation (EU) "
                 "1049/2001 and Article 296, paragraph 2, TFEU.")
    assert ("12016E", "Article 296(2)") in tfeu
    assert ("32001R1049", "Article 296") not in tfeu
    # A pleading argues in the alternative: "or" joins a list exactly as "and" does,
    # and "thereof" names the instrument the sentence opened with.
    assert links("Regulation (EC) No 1049/2001 requires an institution to assess whether "
                 "the exceptions in Article 4(1) or 4(2) thereof apply.") >= {
        ("32001R1049", "Article 4(1)"), ("32001R1049", "Article 4(2)")}
    # Every notice ends by asking for costs under the Rules of Procedure, which no
    # numeric grammar could reach — it is neither a Regulation nor a Directive.
    assert links("Order the defendant to pay the costs pursuant to Articles 133 and 134 "
                 "of the Rules of Procedure of the General Court.") >= {
        ("32015Q0423(01)", "Article 133"), ("32015Q0423(01)", "Article 134")}


def test_ukut_aac_number_match_survives_a_non_numeric_id_tail(tmp_path):
    """``ukut/aac/2019/b1`` is a real id shape, and the zero-pad fallback ran
    ``int()`` over every id under that year — so one such sibling raised ValueError
    out of find_existing and took the citing document's whole guard pass with it
    ("failed in guards"), losing its re-extraction entirely."""
    from datetime import date

    from raglex.core.models import DocType, ExtractedVia, Record
    from raglex.storage import Catalogue

    cat = Catalogue(tmp_path / "c.sqlite")
    for sid in ("ukut/aac/2019/b1", "ukut/aac/2019/0310"):
        rec = Record(source="x", stable_id=sid, doc_type=DocType.JUDGMENT,
                     decision_date=date(2019, 1, 1), text="t", raw_bytes=b"t",
                     extracted_via=ExtractedVia.STRUCTURED)
        rec.ensure_payload_hash()
        cat.upsert_document(rec)
    # the zero-padded sibling still resolves, and "b1" is simply not a match
    assert cat.find_document_id("ukut/aac/2019/310") == "ukut/aac/2019/0310"
