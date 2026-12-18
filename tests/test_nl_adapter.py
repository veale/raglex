from __future__ import annotations

from datetime import date

import pytest

from raglex.adapters.nl_rechtspraak import NLRechtspraakAdapter, parse_content, parse_index
from raglex.core.errors import FetchError
from raglex.core.models import RelationshipType
from raglex.resolve import Resolver

INDEX = b"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title type="text">Rechtspraak Open Data (Uitspraken)</title>
  <subtitle type="text">Aantal gevonden ECLI's: 936765</subtitle>
  <entry>
    <id>ECLI:NL:HR:2021:1303</id>
    <title type="text">ECLI:NL:HR:2021:1303, Hoge Raad, 17-09-2021, 21/00400</title>
    <updated>2021-09-17T10:00:00Z</updated>
    <link rel="alternate" type="text/html" href="https://uitspraken.rechtspraak.nl/details?id=ECLI:NL:HR:2021:1303"/>
  </entry>
</feed>
"""

CONTENT = b"""<?xml version="1.0" encoding="utf-8"?>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
         xmlns:dcterms="http://purl.org/dc/terms/"
         xmlns:rdfs="http://www.w3.org/2000/01/rdf-schema#"
         xmlns:ecli="https://e-justice.europa.eu/ecli"
         xmlns:psi="http://psi.rechtspraak.nl/">
  <rdf:Description>
    <dcterms:identifier>ECLI:NL:HR:2021:1303</dcterms:identifier>
    <dcterms:creator rdfs:label="Instantie">Hoge Raad</dcterms:creator>
    <dcterms:date rdfs:label="Uitspraakdatum">2021-09-17</dcterms:date>
    <dcterms:title>ECLI:NL:HR:2021:1303 Hoge Raad</dcterms:title>
    <dcterms:subject rdfs:label="Rechtsgebied">Bestuursrecht; Belastingrecht</dcterms:subject>
    <dcterms:relation rdfs:label="Formele relatie"
        ecli:resourceIdentifier="ECLI:NL:GHSHE:2020:4113"
        psi:gevolg="http://psi.rechtspraak.nl/gevolg#bekrachtiging/bevestiging">In cassatie op : ECLI:NL:GHSHE:2020:4113, Bekrachtiging/bevestiging</dcterms:relation>
  </rdf:Description>
  <uitspraak>
    <p>Het beroep betreft de verwerking van persoonsgegevens onder de AVG.</p>
  </uitspraak>
</rdf:RDF>
"""


def test_parse_index_yields_ecli_stubs():
    page = parse_index(INDEX)
    assert page.count == 1
    stub = page.stubs[0]
    assert stub.stable_id == "ECLI:NL:HR:2021:1303"
    assert stub.court == "Hoge Raad"
    assert stub.hint_date == date(2021, 9, 17)
    assert stub.hints["watermark"] == "2021-09-17T10:00:00+00:00"
    assert stub.raw_url.endswith("?id=ECLI:NL:HR:2021:1303")


def test_discovery_resume_offset_is_applied_and_advanced():
    class Client:
        def __init__(self):
            self.params = []

        def get(self, _url, *, params):
            self.params.append(params)
            # One page followed by the empty terminator.
            if len(self.params) > 1:
                return type("Empty", (), {"content": b"<feed xmlns='http://www.w3.org/2005/Atom'/>"})()
            return type("Page", (), {"content": INDEX.replace(b"936765", b"929001")})()

    client = Client()
    stubs = list(NLRechtspraakAdapter(
        start_offset=930_000, client=client,
    ).discover(None))
    assert client.params[0]["from"] == 929_000
    assert stubs[0].hints["resume_offset"] == 929_001


def test_incremental_query_preserves_seconds_and_detects_missing_page():
    class Client:
        def get(self, _url, *, params):
            assert params["modified"] == ["2026-12-17T05:31:01", "2026-12-18T00:00:00"]
            assert params["sort"] == "ASC"
            raw = INDEX.split(b"  <entry>")[0] + b"</feed>"
            return type("Response", (), {"content": raw})()

    adapter = NLRechtspraakAdapter(client=Client(), modified_until="2026-12-18")
    with pytest.raises(FetchError, match="empty page"):
        list(adapter.discover("2026-12-17T04:31:01+00:00"))


def test_dated_harvest_does_not_scan_the_entire_extraction_backlog(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from raglex.adapters import registry
    from raglex.config import Config
    from raglex.facade import Facade
    from raglex.storage import Catalogue

    class Client:
        def get(self, url, **kwargs):
            return SimpleNamespace(content=INDEX if "zoeken" in url else CONTENT)

    adapter = NLRechtspraakAdapter(client=Client())
    monkeypatch.setattr(registry, "get_adapter", lambda *args, **kwargs: adapter)
    monkeypatch.setattr(Catalogue, "text_document_ids",
                        lambda *args, **kwargs: pytest.fail("dated harvest must use the listed IDs"))
    monkeypatch.setenv("RAGLEX_DATA_DIR", str(tmp_path))
    result = Facade(Config.from_env()).harvest(
        "nl-rechtspraak", backfill=True, since="2021-09-17", max_pages=1, resolve=False)
    assert result["stored"] == 1


def test_parse_content_extracts_metadata_typed_edge_and_body():
    parsed = parse_content(CONTENT)
    assert parsed.ecli == "ECLI:NL:HR:2021:1303"
    assert parsed.court == "Hoge Raad"
    assert parsed.decision_date == date(2021, 9, 17)
    assert parsed.rechtsgebied == "Bestuursrecht; Belastingrecht"
    assert "persoonsgegevens" in parsed.text
    # the <p> in <uitspraak> becomes a structural segment (§6b)
    assert parsed.segments and parsed.text[parsed.segments[0].char_start:parsed.segments[0].char_end].strip()

    assert len(parsed.relations) == 1
    rel = parsed.relations[0]
    # gevolg 'bekrachtiging/bevestiging' (affirmed) maps to a typed treatment edge
    assert rel.relationship_type == RelationshipType.APPLIES
    assert rel.dst_id == "ECLI:NL:GHSHE:2020:4113"
    assert "Bekrachtiging" in rel.raw_citation_string


def test_unknown_gevolg_falls_back_to_mentions():
    xml = CONTENT.replace(b"gevolg#bekrachtiging/bevestiging", b"gevolg#onbekend")
    rel = parse_content(xml).relations[0]
    assert rel.relationship_type == RelationshipType.MENTIONS


def test_cross_jurisdiction_resolution_uk_and_nl(catalogue):
    """The whole point of the ECLI spine: NL formal relations resolve once the
    target is in the corpus, in the same catalogue as UK docs (§1.1, §5b)."""
    from raglex.core.models import DocType, Record

    # the NL target (lower court) and a UK doc coexist in one catalogue
    for sid in ("ECLI:NL:GHSHE:2020:4113", "ukftt/grc/2026/904"):
        r = Record(source="x", stable_id=sid, ecli=sid if sid.startswith("ECLI") else None,
                   doc_type=DocType.JUDGMENT, raw_bytes=sid.encode())
        r.ensure_payload_hash()
        catalogue.upsert_document(r)

    # the citing NL decision with its typed formal-relation edge
    rec = parse_content(CONTENT)
    nl = Record(
        source="nl-rechtspraak",
        stable_id=rec.ecli,
        ecli=rec.ecli,
        doc_type=DocType.JUDGMENT,
        raw_bytes=CONTENT,
        relations=rec.relations,
    )
    nl.ensure_payload_hash()
    catalogue.upsert_document(nl)

    stats = Resolver(catalogue).run()
    assert stats.resolved == 1
    edge = catalogue.relations_for("ECLI:NL:HR:2021:1303")[0]
    assert edge["resolution_status"] == "resolved"
    assert edge["dst_id"] == "ECLI:NL:GHSHE:2020:4113"
    assert edge["relationship_type"] == "applies"
