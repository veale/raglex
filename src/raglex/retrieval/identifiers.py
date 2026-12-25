"""Resolve narrow publisher identifiers before attempting a broad text search."""
from __future__ import annotations

from datetime import datetime
import json
import re


def publication_id(cat, candidate):
    """Prefer the readable instrument to an article stub or a similarly named series."""
    if re.fullmatch(r"edpb:[a-z-]+:\d{1,3}/20\d{2}", candidate):
        from ..citations.grammars import edpb_title_alias

        # This source is small. Verify the series too: EDPB and joint EDPB-EDPS
        # opinions have independent numbering, as do urgent and ordinary decisions.
        rows = cat.conn.execute(
            "SELECT stable_id,title,meta_json FROM documents WHERE source='edpb' "
            "AND search_excluded=0 AND has_text=1 AND lower(title) LIKE ?",
            ["%" + candidate.rsplit(":", 1)[-1] + "%"]).fetchall()
        matches = [r["stable_id"] for r in rows if edpb_title_alias(r["title"]) == candidate
                   and not (json.loads(r["meta_json"] or "{}") or {}).get("consultation_draft")]
        return matches[0] if len(matches) == 1 else None
    if re.fullmatch(r"san-20\d{2}-\d{3}", candidate, re.I):
        # The generic alias often belongs to a machine-translated summary.
        rows = cat.conn.execute(
            "SELECT stable_id,title FROM documents WHERE source='fr-dila' AND court='CNIL' "
            "AND search_excluded=0 AND has_text=1 AND lower(title) LIKE ?",
            ["%" + candidate.lower() + "%"]).fetchall()
        sanction = re.compile(r"^Délibération\s+(?:n[°o]\s*)?" + candidate + r"\b", re.I)
        matches = [r["stable_id"] for r in rows if sanction.match(r["title"])]
        if len(matches) == 1:
            return matches[0]
    if candidate.startswith("fr:text:"):
        number = candidate.removeprefix("fr:text:")
        if re.fullmatch(r"\d{2,4}-\d+", number):
            rows = cat.conn.execute(
                "SELECT stable_id,title FROM documents WHERE source='fr-legislation' "
                "AND doc_type='legislation' AND search_excluded=0 AND has_text=1 "
                "AND lower(title) LIKE ?", ["loi %" + number + "%"]).fetchall()
            title = re.compile(r"loi\s+(?:n[o°º]\s*)?" + re.escape(number) + r"\b", re.I)
            matches = [r["stable_id"] for r in rows if title.match(r["title"])
                       and not re.search(r"[—–-]\s*Article\s", r["title"], re.I)]
            if len(matches) == 1:
                return matches[0]
    return cat.find_document_id(candidate)


_DOCKET = re.compile(
    r"(?:(?P<court>BGH|BVerfG)[,\s]+)?"
    r"(?:(?P<date>\d{1,2}(?:\.\d{1,2}\.| [a-z]+ )\d{4})[,\s]+)?"
    r"(?P<docket>(?P<series>\d+\s+BvR|[IVX]+[a-z]?\s+ZR)\s+"
    r"(?P<number>\d{1,5})/(?P<year>\d{2}))"
    r"(?P<others>(?:,\s*\d+\s+BvR\s+\d{1,5}/\d{2})*)", re.I)


def german_docket(cat, raw, *, timeout_ms=15_000):
    """Return all verified official matches, or None outside these two registers.

    A docket is not unique across orders and judgments. Probe the indexed ECLI
    suffix, then require the requested date and every supplied docket in metadata.
    """
    match = _DOCKET.fullmatch(raw)
    if not match:
        return None
    series = "".join(match["series"].lower().split())
    court = "bverfg" if series.endswith("bvr") else "bgh"
    if match["court"] and match["court"].lower() != court:
        return None
    day = None
    if match["date"]:
        try:
            fmt = "%d.%m.%Y" if "." in match["date"] else "%d %B %Y"
            day = datetime.strptime(match["date"], fmt).date().isoformat()
        except ValueError:
            return []
    number, year = int(match["number"]), match["year"]
    suffix = (f"%.{series}{number:04d}{year}" if court == "bverfg"
              else f"%{series}{number}.{year}.%")
    sql = ("SELECT stable_id,title,source,doc_type,court,decision_date,meta_json FROM documents "
           "WHERE source='de-rii' AND search_excluded=0 AND lower(stable_id) LIKE ? "
           "ORDER BY decision_date DESC,stable_id")
    rows = (cat._fts_query(sql, [suffix], timeout_ms=timeout_ms) if cat.backend == "postgres"
            else cat.conn.execute(sql, [suffix]).fetchall())

    def numbers(value):
        return {"".join(d.lower().split()) for d in re.split("[,;]", value) if d.strip()}

    wanted = numbers(match["docket"] + match["others"])
    verified = []
    for row in rows:
        if not row["stable_id"].lower().startswith(f"ecli:de:{court}:"):
            continue
        if day and str(row["decision_date"] or "")[:10] != day:
            continue
        docket = (json.loads(row["meta_json"] or "{}") or {}).get("aktenzeichen") or ""
        if isinstance(docket, str) and wanted <= numbers(docket):
            verified.append(dict(row))
    return verified


_REPORT = re.compile(r"[\[(](\d{4})[\])]\s+(.+?)\s+(\d+)(?:\s+\([a-z]+\))?")


def conflicting_pages(aliases):
    """Hide mined page numbers where the same year, volume and series disagree.

    Keep human-confirmed and publisher aliases. The citation graph is unchanged
    pending a separate review of the first-page evidence.
    """
    pages = {}
    mined = {}
    for row in aliases:
        alias = row["alias"]
        m = _REPORT.fullmatch(alias.casefold())
        if not m:
            continue
        group = m[1], m[2]
        pages.setdefault(group, set()).add(m[3])
        if (row["source"] or "").startswith("parallel:"):
            mined[alias] = group
    return {alias for alias, group in mined.items() if len(pages[group]) > 1}
