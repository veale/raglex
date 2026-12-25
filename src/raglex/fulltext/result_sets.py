"""Short-lived MCP search snapshots shared by API and background workers."""
from __future__ import annotations

from collections import Counter
import json
import re
import secrets
import time
import zlib

TTL_SECONDS = 900
_MAX_SNAPSHOTS = 48
_MAX_COMPRESSED_BYTES = 8 * 1024 * 1024

_HUDOC_FIELDS = {
    "hudoc_respondent": "respondent",
    "hudoc_branch": "doctypebranch",
    "hudoc_type": "doctype",
    "hudoc_importance": "importance",
    "hudoc_article": "article",
    "hudoc_violation": "violation",
    "hudoc_nonviolation": "nonviolation",
}
_GERMAN_OPEN_DATA = {
    "court_branch": "court_jurisdiction", "court_level": "court_level",
    "decision_form": "document_type",
}
_FRENCH_JUDILIBRE = {
    "formation": "formation", "outcome": "solution",
    "publication": "publication", "case_category": "nac",
}
_FRENCH_DILA = {"formation": "formation", "outcome": "solution", "collection": "fond"}
_RIS = {
    "formation": "panel", "court_region": "bundesland",
    "decision_form": "document_type",
}
_SWEDISH = {
    "legal_area": "legal_areas", "publication": "publication_form",
    "precedential_weight": "precedential_weight",
}
_FINLEX_COURTS = {"collection": "series", "decision_form": "document_type"}
# These are adapter metadata fields, with their source meanings intact. A
# publisher's decision form and an outcome answer different questions.
_SOURCE_FIELDS = {
    "eu-cellar": {"eu_referring_court": "referring_courts", "eu_advocate_general": "advocate_general"},
    "nl-rechtspraak": {"legal_area": "rechtsgebied"},
    "de-openlegaldata": _GERMAN_OPEN_DATA,
    "de-rii": {"formation": "court_body", "decision_form": "doktyp", "court_region": "region"},
    "de-neuris": {"decision_form": "document_type"},
    "fr-judilibre": _FRENCH_JUDILIBRE, "fr-judilibre-ca": _FRENCH_JUDILIBRE,
    "fr-judilibre-tj": _FRENCH_JUDILIBRE,
    "fr-dila": _FRENCH_DILA, "fr-dila-jade": _FRENCH_DILA, "fr-dila-constit": _FRENCH_DILA,
    "fr-conseil-etat": {"formation": "formation", "outcome": "solution"},
    "at-justiz": _RIS, "at-vwgh": _RIS, "at-vfgh": _RIS, "at-bvwg": _RIS, "at-lvwg": _RIS,
    "at-ris": _RIS,
    "be-rvsce": {"case_category": "subject"},
    "be-const-court": {"case_category": "subject", "procedure": "procedure"},
    "dk-domsdatabasen": {"decision_form": "document_type"},
    "ee-lahend": {"procedure": "procedure", "case_category": "category", "decision_form": "case_kind"},
    **{source: _FINLEX_COURTS for source in
       ("fi-kko", "fi-kho", "fi-hovioikeus", "fi-hao", "fi-mao", "fi-tt", "fi-vako")},
    "se-domstol": _SWEDISH, "se-domstol-bulk": _SWEDISH,
    "sk-ress": {"decision_form": "forma_rozhodnutia", "legal_area": "oblast"},
}
METADATA_SOURCES = ("echr", *sorted(_SOURCE_FIELDS))
DIMENSIONS = (
    "jurisdiction", "source", "doc_type", "court", "decade", "language",
    "legal_area", "court_branch", "court_level", "court_region", "formation",
    "decision_form", "outcome", "publication", "case_category", "collection",
    "procedure", "precedential_weight", "eu_version", "eu_referring_court",
    "eu_advocate_general", *_HUDOC_FIELDS,
)
_CONSOLIDATED_CELEX = re.compile(r"0\d{4}[RLD]\d{4}-\d{8}", re.I)
_BASE_CELEX = re.compile(r"3\d{4}[RLD]\d{4}", re.I)


def save(cat, owner, snapshot):
    packed = zlib.compress(json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")).encode(), 1)
    if len(packed) > _MAX_COMPRESSED_BYTES:
        return None
    result_id = secrets.token_urlsafe(24)
    now = int(time.time())
    with cat._atomic():
        if cat.backend == "postgres":
            # Serialize insert and pruning across API workers and the scheduler.
            cat.conn.execute("SELECT pg_advisory_xact_lock(hashtext('raglex-mcp-search-result-sets'))")
        cat.conn.execute("DELETE FROM mcp_search_result_sets WHERE expires_at<=?", [now])
        cat.conn.execute(
            "DELETE FROM mcp_search_result_sets WHERE result_id NOT IN ("
            "SELECT result_id FROM mcp_search_result_sets ORDER BY expires_at DESC,result_id LIMIT ?)",
            [_MAX_SNAPSHOTS - 1],
        )
        cat.conn.execute(
            "INSERT INTO mcp_search_result_sets VALUES (?,?,?,?)",
            [result_id, owner, now + TTL_SECONDS, packed],
        )
    return result_id


def load(cat, owner, result_id):
    row = cat.conn.execute(
        "SELECT snapshot,expires_at FROM mcp_search_result_sets WHERE result_id=? AND owner=? AND expires_at>?",
        [result_id, owner, int(time.time())],
    ).fetchone()
    return {**json.loads(zlib.decompress(row["snapshot"])), "expires_at": row["expires_at"]} if row else None


def document_dimensions(row):
    fields = {}
    source = row.get("source")
    meta = {}
    if row.get("source_meta"):
        try:
            meta = json.loads(row["source_meta"])
        except (TypeError, ValueError):
            pass
    if source == "echr" and isinstance(meta, dict):
        for name, key in _HUDOC_FIELDS.items():
            values = meta.get(key)
            items = values if isinstance(values, list) else [values]
            fields[name] = sorted({value.strip().upper()
                                   for item in items if isinstance(item, (str, int))
                                   for value in str(item).split(";") if value.strip()})
    if isinstance(meta, dict):
        for dimension, key in _SOURCE_FIELDS.get(source, {}).items():
            values = meta.get(key)
            items = values if isinstance(values, list) else [values]
            if source == "nl-rechtspraak" and isinstance(values, str):
                # Rechtspraak serializes more than one area in this field.
                items = values.split(";")
            fields[dimension] = sorted({item.strip() for item in items if isinstance(item, str) and item.strip()})
    if row.get("doc_type") == "legislation" and source in {"eu-cellar", "eu-legislation"}:
        sid = row["stable_id"]
        if _CONSOLIDATED_CELEX.fullmatch(sid):
            fields["eu_version"] = ["consolidation"]
        elif _BASE_CELEX.fullmatch(sid):
            fields["eu_version"] = ["base_act"]
    return fields


def build_rows(facade, ordered_ids, metadata, evidence):
    by_id = {row["stable_id"]: row for row in metadata}
    rows = []
    for sid in ordered_ids:
        m = by_id.get(sid)
        if not m or not m.get("payload_hash"):
            return []
        match = evidence.get(sid)
        if match and match[0] != m["payload_hash"]:
            return []
        rows.append({
            "id": sid,
            "payload_hash": m["payload_hash"],
            "evidence": match[1:] if match else None,
            "source": m["source"],
            "court": m.get("court"),
            "court_label": facade.court_label(m.get("court"), m["source"]) if m.get("court") else None,
            "doc_type": m.get("doc_type"),
            "jurisdiction": facade._doc_bucket(m["source"], m.get("court")),
            "language": m.get("language"),
            "date": m.get("effective_date") or m.get("decision_date"),
            "date_provenance": m.get("date_provenance"),
            "cited_by": m.get("cited_by") or 0,
            **document_dimensions(m),
        })
    return rows


def _year(row):
    year = (row.get("date") or "")[:4]
    return int(year) if len(year) == 4 and year.isascii() and year.isdigit() else None


def filter_rows(rows, filters):
    for key, value in filters.items():
        if key in ("cites", "cites_pinpoint"):
            continue
        if key in ("year_from", "year_to"):
            if key == "year_from":
                rows = [r for r in rows if (year := _year(r)) is not None and year >= value]
            else:
                rows = [r for r in rows if (year := _year(r)) is not None and year <= value]
        else:
            values = value if isinstance(value, list) else [value]
            wanted = {entry.casefold() for entry in values}
            if key == "court":
                from html import unescape
                wanted.update(unescape(entry).casefold() for entry in values)
            rows = [row for row in rows if wanted.intersection(
                entry.casefold() for entry in _values(row, key))]
    return rows


def _values(row, dimension):
    if dimension == "decade":
        year = _year(row)
        return [str(year // 10 * 10)] if year is not None else []
    value = row.get(dimension)
    if isinstance(value, list):
        return value
    return [value] if value else []


def breakdown(rows, dimension, *, limit=6, offset=0):
    counts = Counter()
    labels = {}
    missing = 0
    for row in rows:
        values = _values(row, dimension)
        if not values:
            missing += 1
        for value in values:
            key = (row["source"], value) if dimension == "court" else (None, value)
            counts[key] += 1
            labels[key] = (row.get("court_label") or value) if dimension == "court" else value

    entries = []
    if dimension == "decade":
        keys = sorted(counts, reverse=True)
    else:
        keys = sorted(counts, key=lambda key: (-counts[key], labels[key], key))
    for source, value in keys[offset:offset + limit]:
        key = source, value
        label = labels[key]
        filters = {dimension: value}
        if dimension == "hudoc_type":
            label = {"HEJUD": "Judgment (HEJUD)", "HEDEC": "Decision (HEDEC)",
                     "HFDEC": "Commission decision (HFDEC)"}.get(value, value)
        if source:
            filters["source"] = source
        if dimension == "decade":
            label = f"{value}s"
            filters = {"year_from": int(value), "year_to": int(value) + 9}
        entries.append({"label": label, "count": counts[key], "filters": filters})
    return {"values": entries, "missing": missing,
            "next_offset": offset + limit if offset + limit < len(keys) else None}


def order_rows(rows, sort, ranking_status):
    if sort == "relevance" and ranking_status == "ranked":
        return rows, sort
    if sort == "relevance":
        sort = "most_cited" if any(row["cited_by"] for row in rows) else "newest"
    dated = sorted(rows, key=lambda row: (row.get("date") or "", row["id"]), reverse=sort != "oldest")
    if sort == "oldest":
        dated.sort(key=lambda row: not row.get("date"))
    if sort == "most_cited":
        dated.sort(key=lambda row: -row["cited_by"])
    if sort == "newest" and not any(row.get("date") for row in rows):
        return sorted(rows, key=lambda row: row["id"]), "stable_id"
    return dated, sort


def shortlist(rows, ranking_status):
    picks = {}

    def add(row, reason):
        if row:
            picks.setdefault(row["id"], []).append(reason)

    if rows and ranking_status == "ranked":
        add(rows[0], "relevance")
    if rows:
        cited = max(rows, key=lambda row: row["cited_by"])
        if cited["cited_by"]:
            add(cited, "most_cited")
        newest = max(rows, key=lambda row: row.get("date") or "")
        if newest.get("date"):
            add(newest, "recent")
        courts = Counter((r["source"], r["court"]) for r in rows if r.get("court"))
        if len(picks) < 3 and courts:
            seen = {(r["source"], r["court"]) for r in rows if r["id"] in picks}
            for (source, court), _ in courts.most_common():
                if (source, court) not in seen:
                    add(next(r for r in rows if r["source"] == source and r["court"] == court),
                        "court_example")
                    break
        if not picks:
            add(rows[0], "matching_example")
    return picks


def citation_pinpoints(cat, ids, target):
    """Count citing documents per stored pinpoint for one resolved authority."""
    from ..storage.catalogue import ANCHOR_NORM_SQL

    counts = Counter()
    labels = {}
    for start in range(0, len(ids), 900):
        chunk = ids[start:start + 900]
        rows = cat.conn.execute(
            f"SELECT {ANCHOR_NORM_SQL} AS key, min(dst_anchor) AS label, count(DISTINCT src_id) AS n FROM relations "
            "WHERE dst_id=? AND resolution_status='resolved' AND dst_anchor<>'' "
            f"AND src_id IN ({','.join('?' * len(chunk))}) GROUP BY {ANCHOR_NORM_SQL}",
            [target, *chunk],
        ).fetchall()
        for row in rows:
            if row["key"]:
                counts[row["key"]] += row["n"]
                labels.setdefault(row["key"], row["label"])
    return [(labels[key], n) for key, n in sorted(counts.items(), key=lambda entry: (-entry[1], entry[0]))[:8]]
