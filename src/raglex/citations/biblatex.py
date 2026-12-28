"""Conservative biblatex-oscola export, using the publication's own masthead.

OJ references in recitals and footnotes belong to OTHER acts. Never search a whole
body for the first plausible reference, or use PDF page counts as journal pages.
"""
from __future__ import annotations

import hashlib
import io
from pathlib import Path
import re
import zipfile
import unicodedata
from urllib.parse import quote

from .courts import COURT_ISSUED, lookup
from .oscola import _celex_case_no, _clean_eu_title, _eu_case_celex
from ..adapters.bailii_corpus import slug_to_citation


def _escape(value: object) -> str:
    escapes = {"\\": r"\textbackslash{}", "&": r"\&", "%": r"\%", "$": r"\$",
               "#": r"\#", "_": r"\_", "{": r"\{", "}": r"\}",
               "~": r"\textasciitilde{}", "^": r"\textasciicircum{}"}
    return "".join(escapes.get(c, c) for c in str(value))


_DC_SOURCE_RE = re.compile(
    rb"""<meta\s+name=["']DC\.source["']\s+content=["']Official Journal\s+(?:No\s*)?([LC]?)\s*"""
    rb"""(\d+\s*I?)\s*,\s*\d{1,2}/\d{1,2}/(\d{4})\s*P\.\s*0*(\d+)""", re.I)


def journal_reference(raw: bytes) -> dict:
    """Read only own Formex BIB.INSTANCE or the HTML publication header."""
    from bs4 import BeautifulSoup
    if raw.startswith(b"%PDF"):
        return {}
    if raw.startswith(b"PK"):
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            # Wrapper files describe the OJ, while the act's BIB.INSTANCE gives its
            # starting page. Require both in the same instance, never mix members.
            found = [ref for name in archive.namelist() if name.lower().endswith(".xml")
                     if (ref := journal_reference(archive.read(name)))]
        # Each annex is a member with a first page of its own, and may be listed before
        # the act: Regulation 1223/2009 begins on page 59 but its first member on 83.
        paged = [ref for ref in found if str(ref.get("pages") or "").isdigit()]
        return min(paged, key=lambda ref: int(ref["pages"])) if paged else (found or [{}])[0]
    if b"<BIB.INSTANCE" in raw:
        from xml.etree import ElementTree as ET
        try:
            root = ET.fromstring(raw)
        except ET.ParseError:
            return {}
        instance = root.find("./BIB.INSTANCE")
        if instance is None:
            instance = root.find("./GENERAL/BIB.INSTANCE")
        if instance is None:
            return {}
        ref = instance.find("DOCUMENT.REF")
        if ref is None:
            return {}
        modern = ref.find("NO.DOC[@TYPE='OJ']")
        if modern is not None:
            year = modern.findtext("YEAR", "").strip()
            number = modern.findtext("NO.CURRENT", "").strip()
            series = ref.findtext("COLL", "").strip()
            if year.isdigit() and number.isdigit() and series in {"L", "C"}:
                eid = f"{year}/{int(number)}"
                return {"year": year, "series": series, "eid": eid,
                        "reference": f"OJ {series}, {eid}"}
        out = {field: ref.findtext(tag, "").strip() for field, tag in
               (("series", "COLL"), ("issue", "NO.OJ"), ("year", "YEAR"))}
        page = instance.findtext("PAGE.FIRST")
        if page and page.strip().isdigit():
            out["pages"] = str(int(page))
        if out.get("series") in {"L", "C"} and out.get("year"):
            if out["year"].isdigit() and (int(out["year"]) >= 2024
                    or (len(out.get("issue", "")) == 9 and out["issue"].startswith(out["year"]))):
                issue = out.get("issue", "")
                if not issue.isdigit():
                    return {}
                if issue.startswith(out["year"]) and len(issue) == 9:
                    issue = issue[4:]
                eid = f"{out['year']}/{int(issue)}"
                return {"year": out["year"], "series": out["series"], "eid": eid,
                        "reference": f"OJ {out['series']}, {eid}"}
            if out["year"] == "2023":
                out["ambiguous"] = True
            return out
        return {}
    # EUR-Lex's older pages state their own publication in the head, and nowhere in the
    # body: 88% of the stored HTML acts, Directive 95/46 among them. The tag describes the
    # page itself, so unlike an OJ reference in the text it cannot belong to another act.
    match = _DC_SOURCE_RE.search(raw[:20000])
    if match:
        series, issue, year, page = (g.decode() for g in match.groups())
        return dict(series=series, issue=issue.replace(" ", ""), year=year, pages=str(int(page)))
    soup = BeautifulSoup(raw, "html.parser")
    # The full-text rendition prints a masthead table rather than an OJ sentence:
    # "4.5.2016 | EN | Official Journal of the European Union | L 119/1".
    for row in soup.find_all("tr"):
        line = row.get_text(" ", strip=True)
        match = re.fullmatch(
            r"\d{1,2}\.\d{1,2}\.(\d{4})\s+EN\s+Official Journal of the European (?:Union|Communities)\s+([LC])\s*(\d+)\s*/\s*(\d+)", line)
        if match:
            year, series, issue, page = match.groups()
            return dict(year=year, series=series, issue=issue, pages=str(int(page)))
    # EUR-Lex's own publication line appears before the act title. Exclude the
    # title and everything after it to avoid exporting a cited predecessor's OJ.
    for node in soup.find_all(["p", "div"]):
        line = node.get_text(" ", strip=True)
        if len(line) > 250:
            continue
        if re.match(r"^(?:Council |Commission )?(?:Regulation|Directive|Decision)\b", line):
            break
        match = re.fullmatch(
            r"(?:Official Journal|OJ)\s+([LC])\s+(\d+)\s*,\s*"
            r"\d{1,2}[./]\d{1,2}[./](\d{4})\s*,?\s*[Pp]{1,2}\.\s*0*(\d+)"
            r"(?:\s*[–−-]\s*\d+)?\s*(?:\([A-Z, ]+\))?\s*", line)
        if match:
            return dict(zip(("series", "issue", "year", "pages"), match.groups()))
        match = re.fullmatch(r"OJ\s+([LC]),\s*(\d{4})/(\d+),\s*\d{1,2}\.\d{1,2}\.\d{4}.*", line)
        if match:
            return {"series": match[1], "year": match[2], "eid": f"{match[2]}/{match[3]}", "reference": line}
    return {}


def _recorded_journal(ref: dict | None) -> dict | None:
    """The backfilled reference, for an act whose own stored file does not state one."""
    if not ref or ref.get("status"):
        return None
    if ref.get("eid"):
        return {"series": ref["series"], "year": str(ref["year"]), "eid": ref["eid"],
                "reference": f"OJ {ref['series']}, {ref['eid']}"}
    return {"series": ref["series"], "issue": ref["issue"], "year": str(ref["year"]),
            "pages": str(ref["page"])}


def citation_key(doc: dict, fields: dict, jurisdiction: str) -> str:
    """Short ASCII words plus the authority's own identifier; never Python's hash.

    Retain court/year/number (not just the title) so similarly named authorities
    stay distinct. Opinions and orders must not share their judgment's key.
    """
    def words(value: str) -> list[str]:
        ascii_text = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
        return re.findall(r"[A-Za-z0-9]+", ascii_text)

    stop = {"the", "a", "an", "of", "and", "in", "on", "for", "v", "vs"}
    name = [word for word in words(fields.get("title", ""))
            if word.lower() not in stop and not word.isdigit()][:3]
    prefix = "".join(word[:1].upper() + word[1:] for word in name)[:36] or "Authority"
    sid = doc["stable_id"]
    if jurisdiction == "European Union" and doc["doc_type"] != "legislation":
        # CELEX distinguishes the opinion, order and application in the same docket.
        role = re.match(r"6\d{4}(CJ|CC|CO|CN)", sid, re.I)
        suffix = "".join(words(fields.get("number") or fields.get("ecli") or sid))
        if len(suffix) > 32:
            # Joined cases can list dozens of dockets; retain the lead case and a
            # deterministic digest of the complete list rather than a giant key.
            lead = re.search(r"[CTF]-\d+/\d+", fields.get("number", ""))
            digest = hashlib.sha256(suffix.encode()).hexdigest()[:8]
            suffix = ("".join(words(lead[0])) if lead else suffix[:16]) + digest
        if not role and fields.get("number") and sid.startswith("ECLI:"):
            # An ECLI-only holding may be a later order in the same case. Its
            # publication year and sequence distinguish it without punctuation.
            publication_year, sequence = sid.rsplit(":", 2)[-2:]
            suffix += "E" + "".join(words(publication_year + sequence))
        suffix += {"CC": "Opinion", "CO": "Order", "CN": "Application"}.get(
            role[1].upper() if role else "", "Opinion" if doc["doc_type"] == "opinion" else "")
    else:
        suffix = "".join(words(sid))
    return prefix + suffix


def export_entry(doc: dict, meta: dict, jurisdiction: str, *, journal: dict | None = None) -> dict | None:
    sid = doc["stable_id"]
    kind = doc["doc_type"]
    title = re.sub(r"\s*\(\s*Text with EEA relevance\.?\s*\)", "", doc.get("title") or "", flags=re.I).strip()
    fields = {"title": title}
    warnings: list[str] = []
    year = str(doc.get("decision_date") or meta.get("year") or "")
    if jurisdiction == "United Kingdom":
        if kind == "legislation":
            match = re.fullmatch(r"([a-z]+)/([0-9]{4})/(\d+)(?:/.*)?", sid)
            if not match:
                return None
            typ, year, number = match.groups()
            primary = typ in {"ukpga", "asp", "anaw", "asc", "nia", "aep", "aosp", "apgb", "apni", "mwa"}
            secondary = typ in {"uksi", "ssi", "wsi", "nisr"}
            if not primary and not secondary:
                return None
            fields.update(title=re.sub(rf"\s+{year}$", "", title), entrysubtype="primary" if primary else "secondary",
                          keywords="gb", date=year, pagination="section" if primary else "regulation")
            if secondary:
                prefix = {"uksi": "SI", "ssi": "SSI", "wsi": "SI", "nisr": "SR"}[typ]
                fields["number"] = f"{prefix} {year}/{number}"
        elif kind in {"judgment", "decision"}:
            neutral = meta.get("neutral_citation") or slug_to_citation(sid)
            match = re.match(r"\[(20\d{2})\]\s+([A-Z]+)\s+", str(neutral or ""))
            court = lookup(match[2], bracketed=True) if match else None
            if (not match or int(match[1]) < 2001 or court is None
                    or court.jurisdiction != "GB" or court.authority != COURT_ISSUED):
                return None
            fields.update(number=neutral, keywords="gb", date=neutral[1:5])
        else:
            return None
    elif jurisdiction == "European Union":
        if kind == "legislation":
            if not re.match(r"^[13]\d{4}", sid):
                return None
            typ = re.search(r"\b(regulation|directive|decision|treaty|protocol|charter)\b", title, re.I)
            if not typ:
                return None
            typ = typ[1].lower()
            fields.update(entrysubtype=f"eu-{'treaty' if typ == 'charter' else typ}", type=typ, keywords="eu", pagination="article")
            number = re.search(r"\b(?:Regulation|Directive|Decision)\s*(?:\([A-Z, ]+\))?\s*(?:No\s*)?(\d+/\d+(?:/(?:EU|EC|EEC|JHA|Euratom))?)", title, re.I)
            if number:
                fields["number"] = number[1]
            oj = journal or {}
            fields["journaltitle"] = "OJ"
            for key in ("series", "issue", "pages", "eid"):
                if oj.get(key):
                    fields[key] = oj[key]
            if oj.get("eid"):
                # oscola 1.7 unconditionally prints issue/pages for journals named
                # exactly OJ. A literal act-by-act reference bypasses that legacy
                # branch, retaining the real identifier without inventing pagination.
                fields["journaltitle"] = oj["reference"]
                fields.pop("series", None)
                fields["options"] = "year-essential=true"
            year = oj.get("year") or sid[1:5]
            if oj.get("ambiguous"):
                warnings.append("Verify this 2023 OJ reference: publication changed to act-by-act in October 2023.")
            if not oj.get("eid") and not all(oj.get(k) for k in ("series", "issue", "pages")):
                warnings.append("Official Journal reference is incomplete: verify series, issue and starting page against EUR-Lex.")
        elif kind in {"judgment", "decision", "opinion"}:
            title, docket = _clean_eu_title(title)
            number = re.sub(r"^(?:Joined Cases|Cases|Case)\s+", "", docket or "") or _celex_case_no(_eu_case_celex(doc, meta))
            ecli = doc.get("ecli") or (sid if sid.startswith("ECLI:") else None)
            if not number and not ecli:
                return None
            fields.update(title=title, keywords="eu")
            if number:
                fields["number"] = number
            if ecli:
                fields["ecli"] = ecli
            if kind == "opinion":
                fields["type"] = "Opinion of Advocate General" + (" " + meta["advocate_general"] if meta.get("advocate_general") else "")
        else:
            return None
    else:
        return None
    url = doc.get("landing_url") or meta.get("bailii_url")
    if not url:
        if jurisdiction == "European Union":
            celex = _eu_case_celex(doc, meta) if kind != "legislation" else sid
            identifier = f"CELEX:{celex}" if celex else str(doc.get("ecli") or sid)
            url = f"https://eur-lex.europa.eu/legal-content/EN/TXT/?uri={identifier}"
        elif kind == "legislation":
            url = f"https://www.legislation.gov.uk/{sid}"
        else:
            url = f"https://caselaw.nationalarchives.gov.uk/{sid}"
    # biblatex treats URL fields verbatim. TeX-escaping &, _ or % changes the
    # address; only encode characters that cannot safely occur in a braced value.
    fields["url"] = quote(str(url), safe=":/?#[]@!$&'()*+,;=%~")
    if year:
        fields.setdefault("date", year)
    key = citation_key(doc, fields, jurisdiction)
    entrytype = "legislation" if kind == "legislation" else "jurisdiction"
    bib = f"@{entrytype}{{{key},\n" + "".join(
        f"  {k} = {{{'{' + _escape(v) + '}' if k == 'title' else v if k == 'url' else _escape(v)}}},\n"
        for k, v in fields.items() if v) + "}\n"
    # Comments travel with the clipboard, so incomplete data cannot silently look verified.
    bib = "".join(f"% {warning}\n" for warning in warnings) + bib
    return {"bibtex": bib, "warnings": warnings, "stable_id": sid}


def document_biblatex(facade, stable_id: str) -> dict:
    with facade._open() as (cat, _rs, _ts):
        row = cat.get_document(stable_id)
        if row is None:
            return {"supported": False}
        doc = dict(row)
        from ..facade import _row_meta
        meta = _row_meta(doc)
        original_id = None
        # Sector-0 consolidations are display texts, not new OJ publications. Treaties
        # in sector 1 are different: their published consolidated edition is citable.
        if re.fullmatch(r"0\d{4}[A-Z]\d{4}-\d{8}", stable_id):
            original_id = "3" + stable_id[1:10]
            original = cat.get_document(original_id)
            if original is None:
                return {"supported": True, "error": "The original act is not held; its publication reference cannot be exported reliably."}
            doc = dict(original)
            meta = _row_meta(doc)
        journal = {}
        if doc["doc_type"] == "legislation" and facade._doc_bucket(doc["source"], doc.get("court")) == "European Union":
            try:
                if doc.get("raw_path"):
                    journal = journal_reference(Path(doc["raw_path"]).read_bytes())
            except (OSError, ValueError, zipfile.BadZipFile):
                pass
            if not journal.get("eid") and not all(journal.get(k) for k in ("series", "issue", "pages")):
                journal = _recorded_journal(meta.get("oj_reference")) or journal
        result = export_entry(doc, meta, facade._doc_bucket(doc["source"], doc.get("court")), journal=journal)
        if result is None:
            return {"supported": False}
        if original_id:
            result["bibtex"] = "% Citation refers to the original act; the displayed text is consolidated.\n" + result["bibtex"]
        return {"supported": True, **result}
