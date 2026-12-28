"""Where an EU act was published in the Official Journal: series, issue and first page.

Until 30 September 2023 an act was cited by its page: OJ L 119, 4.5.2016, p. 1. No
adapter kept that page, so every EU statute was cited without it. Three independent
witnesses can supply it, and this module reads each of them and weighs them:

* the act's own masthead, in the file we already store (``biblatex.journal_reference``);
* the acts, judgments and opinions we hold that cite it with its OJ reference;
* CELLAR, which records the page on the *manifestation* rather than on the work, which
  is why reading the work's own properties appears to show that it is not published.

From 1 October 2023 each act is its own issue and has no page. It is cited by series and
number (OJ L, 2023/2131, 11.10.2023), so a missing page there is correct, not a gap.
"""
from __future__ import annotations

import bisect
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping

#: The ``meta_json`` key. ``Catalogue.upsert_document`` carries it across a re-harvest.
META_KEY = "oj_reference"

#: One stray reference must not unseat fifty good ones, and two rival readings must not
#: be settled by a coin toss: below this share the page is withheld.
AGREEMENT = 0.9
#: Citing documents that must agree with each other before they can call into question
#: what the act's own publication record says.
CHALLENGE = 5
#: Measured against CELLAR on the live corpus: the page one document gives was right for 96%
#: of acts, and the page two or more agree on for 99%. One alone is kept but not cited.
CORROBORATED = 2

Ref = tuple[str, str, int, int]  # series, issue, year, page


# -- CELLAR -------------------------------------------------------------------

# oj:JOL_1995_281_R_0031_006 (page 31, sixth act), oj:JOP_1962_013_0204_005,
# oj:JOL_2016_119_R_0001, oj:JOL_2022_042_I_0005, oj:JOL_2006_400_R_NS002.
_JO_ID = re.compile(r"^oj:JO([A-Z])_(\d{4})_(\d+)(?:_([A-Z]))?(?:_[A-Z]{2})?_(?:NS)?(\d+)(?:_(\d+))?$")
_ACT_ID = re.compile(r"^oj:([LC])_(\d{4})(\d+)$")


def from_cellar(oj_id: str, page_first: str | None = None, date: str | None = None) -> dict | None:
    """A reference from CELLAR's ``work_id_document`` and the manifestation's first page.

    Only the older ids contain the page. From about 2010 the last number is the act's
    position in the issue: eIDAS is JOL_2014_257_R_0002 and begins on page 73. So a lone
    final number is never read as a page.
    """
    m = _ACT_ID.match(oj_id or "")
    if m:
        series, year, number = m.groups()
        ref = {"series": series, "year": int(year), "eid": f"{year}/{int(number)}"}
        return {**ref, "date": date[:10]} if date else ref
    m = _JO_ID.match(oj_id or "")
    if not m:
        return None
    series, year, issue, sub, last, sequence = m.groups()
    if page_first and page_first.strip().isdigit():
        page = int(page_first)
    elif sequence and "_NS" not in oj_id:
        page = int(last)
    else:
        return None
    if not page:
        return None
    # The Journal had no L and C series before 1968; CELLAR files those under P and A.
    series = series if series in "LC" else ""
    return {"series": series, "issue": f"{int(issue)}{'I' if sub == 'I' else ''}",
            "year": int(year), "page": page}


def from_masthead(journal: Mapping) -> dict | None:
    """``biblatex.journal_reference`` in this module's shape, or None if incomplete."""
    if journal.get("eid"):
        return {"series": journal["series"], "year": int(journal["year"]), "eid": journal["eid"]}
    if journal.get("ambiguous"):
        return None
    m = re.fullmatch(r"0*(\d+)\s*(I?)", str(journal.get("issue") or ""))
    if not (m and str(journal.get("year") or "").isdigit()
            and str(journal.get("pages") or "").isdigit()):
        return None
    return {"series": journal.get("series") or "", "issue": m[1] + m[2],
            "year": int(journal["year"]), "page": int(journal["pages"])}


# -- citations ----------------------------------------------------------------

_OJ = (
    # OJ L 281, 23.11.1995, p. 31 / OJ No L 378, 31. 12. 1982, p. 58
    r"OJ\s*(?:No\.?\s*)?(?P<s1>[LC])\s*(?P<n1>\d{1,3}\s?I?)\s*,\s*\d{1,2}\s*\.\s*\d{1,2}\s*\.\s*"
    r"(?P<y1>\d{4})\s*,\s*pp?\s*\.?\s*(?P<p1>\d{1,4})(?!\d)"
    # OJ 1995 L 281, p. 31, the Court's own order
    r"|OJ\s+(?P<y2>\d{4})\s+(?P<s2>[LC])\s*(?P<n2>\d{1,3}\s?I?)\s*,\s*pp?\s*\.?\s*(?P<p2>\d{1,4})(?!\d)")
_OJ_RE = re.compile(_OJ)
_FOOTNOTE_RE = re.compile(r"(?<!\w)\(\s*(\d{1,3})\s*\)\s*(?=OJ\b)")
_MARKER_RE = re.compile(r"\(\s*(\d{1,3})\s*\)")
# The next instrument named after this one. A reference beyond it may be that one's.
_NEXT_ACT_RE = re.compile(
    r"\b(?:Regulation|Directive|Decision|Recommendation|Agreement|Joint Action|"
    r"Common Position)s?\b[^.;]{0,30}?\d+/\d+", re.I)
# "Regulation A amending Directive B (OJ …)" gives A's reference, printed after B.
_OBJECT_OF_RE = re.compile(
    r"(?:amending|repealing|replacing|supplementing|implementing|correcting|extending|"
    r"derogating from|application of|implementation of)\s+(?:[\w()]+\s+){0,6}$", re.I)
_CHANGED_BY_RE = re.compile(r"\b(?:amended|repealed|replaced|corrected|supplemented)\b", re.I)
_REACH = 700


def _ref(m: re.Match) -> Ref:
    g = m.groupdict()
    return (g["s1"] or g["s2"], re.sub(r"\s", "", g["n1"] or g["n2"]),
            int(g["y1"] or g["y2"]), int(g["p1"] or g["p2"]))


def mine_citations(text: str, edges: Iterable[tuple[int, int, str]]) -> set[tuple[str, Ref]]:
    """(cited act, reference) pairs one document states, from its citations' offsets.

    ``edges`` are (start, end, CELEX). A set, because a document that repeats a wrong
    reference ten times is still one witness.
    """
    if "OJ" not in text:
        return set()
    found: set[tuple[str, Ref]] = set()
    refs = list(_OJ_RE.finditer(text))
    starts = [m.start() for m in refs]
    notes: dict[str, list[re.Match]] = defaultdict(list)
    for note in _FOOTNOTE_RE.finditer(text):
        ref = _OJ_RE.match(text, note.end())
        if ref:
            notes[note[1]].append(ref)
    for start, end, celex in edges:
        # The bare "(3)" of an article reference resolves to an act too; only a
        # citation that names the instrument by number introduces its OJ reference.
        if not re.search(r"\d+/\d+", text[start:end]):
            continue
        if _OBJECT_OF_RE.search(text[max(0, start - 90):start]):
            continue
        window = text[end:end + _REACH]
        following = _NEXT_ACT_RE.search(window)
        limit = following.start() if following else len(window)
        i = bisect.bisect_left(starts, end)
        inline = refs[i] if i < len(refs) and starts[i] - end < limit else None
        marker = _MARKER_RE.search(window)
        if inline and not _FOOTNOTE_RE.search(text, end, inline.start() + 2):
            hit, gap = inline, text[end:inline.start()]
        elif marker and marker.start() < limit and len(notes.get(marker[1], ())) == 1:
            # Old acts restart their footnotes on every page, so a number that
            # introduces two references identifies neither.
            hit, gap = notes[marker[1]][0], window[:marker.start()]
        else:
            continue
        if _CHANGED_BY_RE.search(gap):
            continue
        ref = _ref(hit)
        # An act is published in the year it is adopted or the next. Legislation proper
        # is in the L series; a C reference beside it is its proposal or an opinion.
        if ref[2] - int(celex[1:5]) not in (0, 1) or (celex[5] in "RLD" and ref[0] != "L"):
            continue
        found.add((celex, ref))
    return found


# -- the decision -------------------------------------------------------------

def _key(ref: Mapping) -> Ref:
    return (ref["series"], ref["issue"], ref["year"], ref["page"])


def _as_dict(ref: Ref) -> dict:
    return dict(zip(("series", "issue", "year", "page"), ref))


def decide(*, masthead: dict | None = None, cellar: dict | None = None,
           votes: Mapping[Ref, int] | None = None) -> dict | None:
    """Weigh the witnesses: a reference, one with a ``status`` that keeps it out of
    citations (``contested`` or ``unconfirmed``), or None for no evidence."""
    counts = Counter(votes or {})
    total = sum(counts.values())
    top, top_n = counts.most_common(1)[0] if counts else (None, 0)
    published = {name: ref for name, ref in (("masthead", masthead), ("cellar", cellar)) if ref}
    if any(ref.get("eid") for ref in published.values()):
        # Act-by-act publication: there is no page to be right or wrong about.
        merged: dict = {}
        for ref in published.values():
            if ref.get("eid"):
                merged.update(ref)
        return {**merged, "basis": [n for n, r in published.items() if r.get("eid")]}
    keys = {name: _key(ref) for name, ref in published.items()}
    rival = bool(top and top_n >= CHALLENGE and top_n >= AGREEMENT * total)
    if len(set(keys.values())) == 1:
        value = next(iter(keys.values()))
        # Citations agreeing on something else usually means their number is shared (there
        # are many a Decision 1/2012), so a second publication record settles it.
        if rival and top != value and len(keys) == 1:
            return _contested(keys, counts)
        return _settled(value, list(keys), counts, total)
    if keys:  # the act's two publication records disagree: only citations can settle it
        if top in keys.values() and top_n >= AGREEMENT * total:
            return _settled(top, [n for n, k in keys.items() if k == top], counts, total)
        return _contested(keys, counts)
    if top is None:
        return None
    if top_n >= AGREEMENT * total:
        settled = _settled(top, [], counts, total)
        return settled if top_n >= CORROBORATED else {"status": "unconfirmed", **settled}
    return _contested(keys, counts)


def _settled(value: Ref, basis: list[str], counts: Counter, total: int) -> dict:
    out = {**_as_dict(value), "basis": basis + (["citations"] if counts[value] else [])}
    if total:
        out["cited_so_by"] = counts[value]
        if total > counts[value]:
            out["cited_otherwise_by"] = total - counts[value]
    return out


def _contested(keys: Mapping[str, Ref], counts: Counter) -> dict:
    candidates: dict[Ref, dict] = {}
    for ref, n in counts.most_common(4):
        candidates[ref] = {**_as_dict(ref), "cited_so_by": n}
    for name, ref in keys.items():
        candidates.setdefault(ref, _as_dict(ref)).setdefault("basis", []).append(name)
    return {"status": "contested", "candidates": list(candidates.values())}


def oscola_tail(ref: Mapping | None) -> str | None:
    """`` [2016] OJ L119/1``, or the official act-by-act form, or None.

    A contested or unconfirmed one is left out: a citation has nowhere to put a caveat.
    """
    if not ref or ref.get("status"):
        return None
    if ref.get("eid"):
        y, m, d = (str(ref.get("date") or "").split("-") + ["", ""])[:3]
        when = f", {int(d)}.{int(m)}.{y}" if y and m and d else ""
        return f", OJ {ref['series']}, {ref['eid']}{when}"
    if not (ref.get("issue") and ref.get("page") and ref.get("year")):
        return None
    return f" [{ref['year']}] OJ {ref['series']}{ref['issue']}/{ref['page']}"


def withheld_note(ref: Mapping | None) -> str | None:
    """Why a citation has no Official Journal page, where we hold evidence of one."""
    status = (ref or {}).get("status")
    if not status:
        return None

    def place(r: Mapping) -> str:
        return f"OJ {r['series']}{r['issue']}/{r['page']} ({r['year']})"
    if status == "unconfirmed":
        return (f"Official Journal reference left out: only one document we hold gives it, "
                f"as {place(ref)}. Check it against EUR-Lex.")
    readings = []
    for r in ref["candidates"]:
        n = r.get("cited_so_by")
        by = [f"{n} citing document{'' if n == 1 else 's'}"] if n else []
        by += ["the act's own publication record"] if r.get("basis") else []
        readings.append(f"{place(r)}, from {' and '.join(by)}")
    return ("Official Journal reference left out because sources disagree: "
            + "; ".join(readings) + ". Check it against EUR-Lex.")
