"""Conservative identity of BAILII's CJEU renditions, never party-name matching."""
from __future__ import annotations

import re
from urllib.parse import urlparse


def bailii_case_identity(slug: str | None, *, text: str = "", html: str = "") -> dict:
    if not re.match(r"^euecj/", slug or "", re.I):
        return {}
    # Read the page's OWN ECLI metadata. An ECLI anywhere in the reasons can name
    # a cited judgment, especially in an AG opinion, and must never identify this page.
    ecli = None
    if html:
        from bs4 import BeautifulSoup
        for tag in BeautifulSoup(html, "html.parser").find_all("meta"):
            if str(tag.get("name", "")).upper() == "ECLI":
                raw = str(tag.get("content", "")).upper().strip()
                raw = raw if raw.startswith("ECLI:") else "ECLI:" + raw
                if re.fullmatch(r"ECLI:EU:[CTF]:\d{4}:\d+", raw):
                    ecli = raw
                    break
    match = re.fullmatch(r"euecj/(\d{4})/([ctf])(\d+)(\d{2})(?:_(o|co))?", slug or "", re.I)
    head_opinion = bool(re.search(
        r"^\s*(?:OPINION|VIEW)\s+OF\s+(?:(?:MR|MRS|MS)\s+)?ADVOCATE\s+GENERAL\b",
        text[:2000], re.I | re.M))
    opinion = head_opinion or bool(match and (match[5] or "").lower() == "o")
    result = {"ecli": ecli, "doc_type": "opinion" if opinion else "judgment", "celex": None}
    if match:
        delivered, family, number, year, suffix = match.groups()
        filing_year = int(delivered) // 100 * 100 + int(year)
        if filing_year > int(delivered):
            filing_year -= 100
        descriptor = "C" if opinion else "O" if (suffix or "").lower() == "co" else "J"
        result["celex"] = f"6{filing_year}{family.upper()}{descriptor}{int(number):04d}"
    return result


def is_bailii_copy(doc, meta: dict) -> bool:
    host = urlparse(str(doc["landing_url"] or "")).hostname or ""
    if host.lower() in {"eur-lex.europa.eu", "publications.europa.eu"}:
        return False
    meta = meta if isinstance(meta, dict) else {}
    return doc["source"] == "eu-cellar" and (
        host.lower() in {"bailii.org", "www.bailii.org"}
        or str(meta.get("imported") or "").startswith("bailii"))


def official_case_target(cat, identity: dict, *, excluding: str | None = None) -> str | None:
    """Only a readable official copy with matching judicial role can win."""
    for identifier in (identity.get("ecli"), identity.get("celex")):
        target = cat.find_document_id(identifier) if identifier else None
        if not target or target == excluding:
            continue
        row = cat.get_document(target)
        if row is None or not row["has_text"] or row["source"] != "eu-cellar":
            continue
        meta = cat.document_meta(target)
        if is_bailii_copy(row, meta) or row["doc_type"] != identity["doc_type"]:
            continue
        if identity.get("ecli") and row["ecli"] and identity["ecli"] != row["ecli"]:
            continue
        return target
    return None


def prefer_official_rendition(cat, old_id: str, official_id: str) -> bool:
    """Hide an identified alternate, preserving its text and offsets in place."""
    if old_id == official_id:
        return False
    old, official = cat.get_document(old_id), cat.get_document(official_id)
    if old is None or official is None or not official["has_text"]:
        return False
    meta = cat.document_meta(old_id)
    if not is_bailii_copy(old, meta) or is_bailii_copy(official, cat.document_meta(official_id)):
        return False
    from ..adapters.bailii_corpus import bailii_path_to_slug
    identity = bailii_case_identity(bailii_path_to_slug(old["landing_url"]) or old_id)
    if not identity:
        return False
    identity["ecli"] = old["ecli"] or (old_id if old_id.startswith("ECLI:") else None)
    if official_case_target(cat, identity, excluding=old_id) != official_id:
        return False
    meta["canonical_case_id"] = official_id
    ecli = official["ecli"] or (official_id if official_id.startswith("ECLI:") else None)
    cat.conn.execute("UPDATE documents SET search_excluded=1,ecli=COALESCE(?,ecli) WHERE stable_id=?",
                     (ecli, old_id))
    cat.set_document_meta(old_id, meta, commit=False)
    cat.put_alias(old_id.casefold(), official_id, source="official-eu-rendition", commit=False)
    for alias in meta.get("bailii_citations", []):
        cat.put_alias(str(alias).casefold(), official_id, source="official-eu-rendition", commit=False)
    return True
