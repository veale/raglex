"""Mine parallel (co-referent) citations from judgment text (§5c).

No authoritative neutral-citation ↔ law-report table exists, so we recover it from the
corpus itself. Two textual signals, from strong to weak:

  1. **Adjacency** — within one judgment a case's parallel citations are printed together,
     separated only by ``;`` / ``,`` and pinpoints: "Pepper v Hart [1993] AC 593; [1992] 3
     WLR 1032; [1992] STC 898". Those are the *same case*, stated by the court.
  2. **Name + year coreference** — across judgments, two citations sharing a distinctive
     case name and the same/adjacent year are *putatively* the same case.

Adjacency runs are unioned into global clusters (transitively: "AC 593; WLR 1032" in one
judgment and "WLR 1032; All ER 42" in another give one cluster of three). Coreference adds
weaker links. Anchoring a cluster to a held document and aliasing every member to it means
a citation in *any* parallel form resolves to the one case.

The correctness invariant: **a cluster holds at most one distinct neutral citation** —
neutral citations are unique per judgment, so a merge that would put two in one cluster
(e.g. an appeal history "[2019] UKSC 1; [2019] EWCA Civ 5", which are *different*
documents) is vetoed. That single rule is what makes the putative rung safe to run.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..resolve.matchers import first_candidate
from .report_match import surnames
from .reporters import is_report_citation


@dataclass(frozen=True, slots=True)
class Occurrence:
    """One citation occurrence in a document's text (a row of the ``citations`` table).

    ``candidate`` is the case slug the extractor already resolved this occurrence to (from
    the ``citations`` table), when it is a neutral citation of a *case* — the authoritative
    signal, since the extractor's grammars recognise inline-division forms ("EWCA Civ 5")
    that the lighter :func:`first_candidate` does not."""

    raw: str
    char_start: int
    char_end: int
    candidate: str | None = None


def neutral_slug(raw: str) -> str | None:
    """The Find Case Law slug a citation string encodes if it's a *neutral* citation
    ("[2015] EWHC 100 (Ch)" → "ewhc/ch/2015/100"), else None. Law reports resolve to no
    slug. A string-only fallback for when the extractor's candidate isn't available."""
    c = first_candidate(raw)
    return c.value if (c and "/" in c.value) else None


def occ_neutral(o: Occurrence) -> str | None:
    """The neutral-citation slug for an occurrence — the extractor's stored ``candidate``
    when present, else derived from the raw string."""
    if o.candidate and "/" in o.candidate:
        return o.candidate
    return neutral_slug(o.raw)


# The text permitted *between* two parallel citations: separators (``;`` ``,``), a
# conjunction, and a pinpoint (page/paragraph numbers, "at 599", "pp 12-14"). Anything
# else — a new word, a name, "See", "In" — ends the run.
_ALLOWED_GAP_TOKEN = re.compile(r"\b(?:at|and|pp?|para|paras|paragraph|n)\b", re.IGNORECASE)


def _is_parallel_gap(gap: str) -> bool:
    """True when the text separating two adjacent citations is only punctuation, a
    conjunction and/or a pinpoint — i.e. they read as parallel citations of one case."""
    if len(gap) > 40:
        return False
    g = gap.strip()
    if not g or (";" not in g and "," not in g):
        return False  # parallels are list-separated; a bare space is just prose
    residue = _ALLOWED_GAP_TOKEN.sub(" ", g)
    residue = re.sub(r"[\d;,.\-–—()\[\]§¶\s]", " ", residue)
    return residue.strip() == ""


def _year_of(raw: str) -> int | None:
    m = re.search(r"[\[(](1[6-9]\d{2}|20\d{2})[\])]", raw or "")
    return int(m.group(1)) if m else None


def adjacency_groups(text: str, occs: list[Occurrence]) -> list[list[str]]:
    """Runs of parallel citations in one judgment's ``text``.

    ``occs`` need not be sorted. Returns each maximal adjacent run of ≥2 *distinct* raw
    citation strings whose separating text is a parallel gap. A run that names two or more
    different neutral citations is dropped (appeal history, not parallels — see the module
    invariant)."""
    ordered = sorted(occs, key=lambda o: (o.char_start if o.char_start is not None else 0))
    groups: list[list[str]] = []
    run: list[Occurrence] = []

    def flush() -> None:
        raws = list(dict.fromkeys(o.raw for o in run))
        neutrals = {n for o in run if (n := occ_neutral(o))}
        neutral_years = [_year_of(o.raw) for o in run if neutral_slug(o.raw)]
        report_years = [_year_of(o.raw) for o in run if is_report_citation(o.raw)]
        # An appeal can share parties and an adjacent citation list with the court
        # below. A report published before the neutral decision cannot report it.
        impossible_year = any(n and r and n > r for n in neutral_years for r in report_years)
        if len(raws) >= 2 and len(neutrals) <= 1 and not impossible_year:
            groups.append(raws)

    for o in ordered:
        if o.char_start is None or o.char_end is None:
            continue
        if run:
            prev = run[-1]
            gap = text[prev.char_end: o.char_start] if 0 <= prev.char_end <= o.char_start else "?"
            if _is_parallel_gap(gap):
                run.append(o)
                continue
            flush()
            run = []
        run = [o] if not run else run + [o]
    flush()
    return groups


class ClusterIndex:
    """Union-find over folded citation strings that enforces the one-neutral invariant:
    two clusters are merged only if they don't between them name two *different* neutral
    citations. ``union`` returns False when the merge is vetoed."""

    def __init__(self) -> None:
        self._parent: dict[str, str] = {}
        self._neutral: dict[str, str | None] = {}
        self._report_year: dict[str, int | None] = {}

    def add(self, key: str, *, neutral: str | None = None) -> None:
        if key not in self._parent:
            self._parent[key] = key
            self._neutral[key] = neutral
            # Keys have already been folded to lower case; reporter recognition is
            # case-sensitive. Non-neutral dated cluster members are report forms.
            self._report_year[key] = _year_of(key) if neutral is None else None

    def _find(self, x: str) -> str:
        root = x
        while self._parent[root] != root:
            root = self._parent[root]
        while self._parent[x] != root:  # path-compress
            self._parent[x], x = root, self._parent[x]
        return root

    def union(self, a: str, b: str) -> bool:
        self.add(a)
        self.add(b)
        ra, rb = self._find(a), self._find(b)
        if ra == rb:
            return True
        na, nb = self._neutral[ra], self._neutral[rb]
        if na and nb and na != nb:
            return False  # veto: two distinct neutral citations can't be one case
        report_years = [y for y in (self._report_year[ra], self._report_year[rb]) if y]
        neutral_year = re.search(r"/((?:19|20)\d{2})/", na or nb or "")
        if neutral_year and report_years and int(neutral_year[1]) > min(report_years):
            return False
        self._parent[rb] = ra
        self._neutral[ra] = na or nb
        self._report_year[ra] = min(report_years) if report_years else None
        return True

    def clusters(self) -> list[list[str]]:
        """Members grouped by root, only clusters with ≥2 members."""
        by_root: dict[str, list[str]] = {}
        for key in self._parent:
            by_root.setdefault(self._find(key), []).append(key)
        return [members for members in by_root.values() if len(members) > 1]

    def neutral_of(self, key: str) -> str | None:
        return self._neutral[self._find(key)] if key in self._parent else None


# A CJEU case-number citation resolves to a sector-6 CELEX ("61962CJ0016"). An old EU
# case's *report* is the European Court Reports ("[1962] ECR 471", "[2002] ECR II-3305") —
# candidate-less on its own, but in the text it follows the case number and name:
#   "Case 25/62 Plaumann v Commission [1963] ECR 95"
# so the ECR is an alternative reference for that case. We bind an ECR occurrence to the
# nearest preceding case-number occurrence within a bounded gap (the case name).
_CJEU_CELEX = re.compile(r"^6\d{4}[A-Z]{2}\d+")
_ECR_REPORT = re.compile(r"\bECR\b")
_EU_REPORT_MAX_GAP = 220  # chars between the case number and its ECR report (≈ the name)


def is_cjeu_case_candidate(candidate: str | None) -> bool:
    return bool(candidate and _CJEU_CELEX.match(candidate))


# The gap *between* two case numbers of a joined-cases run is only connectors — "and",
# commas, "Joined Cases" — never a case name. Used to extend an ECR link back over the
# whole run ("Joined Cases 83/76 and 94/76, 4/77, 15/77 and 40/77 HNL v Council [1978] ECR
# 1209" binds the ECR to all five).
_JOINED_GAP = re.compile(r"^(?:\s|,|and|joined|cases?|&)+$", re.IGNORECASE)


def link_eu_reports(text: str, occs: list[Occurrence]) -> list[tuple[str, str]]:
    """``(report_raw, case_candidate)`` links where a European Court Reports citation
    follows a CJEU case number within a bounded gap — so the ECR is recorded as an
    alternative form of reference for that case (§5c).

    Binds each ECR occurrence to the *nearest preceding* case-number occurrence (the gap
    to it being just the case name — no sentence break), then extends back over any joined
    -cases run ("… 83/76 and 94/76, 4/77 …") so every joined number gets the ECR as an
    alternative form."""
    ordered = sorted((o for o in occs if o.char_start is not None),
                     key=lambda o: o.char_start)
    out: list[tuple[str, str]] = []
    for i, o in enumerate(ordered):
        if not _ECR_REPORT.search(o.raw):
            continue
        anchor = None
        for j in range(i - 1, -1, -1):
            prev = ordered[j]
            gap_chars = o.char_start - prev.char_end
            if gap_chars > _EU_REPORT_MAX_GAP:
                break
            if gap_chars < 0:
                continue
            if is_cjeu_case_candidate(prev.candidate):
                if ". " in text[prev.char_end: o.char_start] or "\n\n" in text[prev.char_end: o.char_start]:
                    break  # a sentence boundary → not this case's report
                anchor = j
                break
        if anchor is None:
            continue
        # collect the joined-cases run ending at the anchor (walk back while the gap
        # between consecutive case numbers is only joined-case connectors)
        cands = [ordered[anchor].candidate]
        k = anchor
        while k - 1 >= 0 and is_cjeu_case_candidate(ordered[k - 1].candidate):
            between = text[ordered[k - 1].char_end: ordered[k].char_start].strip()
            if between and not _JOINED_GAP.match(between):
                break
            cands.append(ordered[k - 1].candidate)
            k -= 1
        for c in dict.fromkeys(cands):
            out.append((o.raw, c))
    return out


def coref_key(name: str | None, raw: str) -> tuple[frozenset[str], int] | None:
    """The ``(distinctive-surname-tokens, year)`` key that links a citation across
    judgments on the weaker name+year rung — or None when it's too thin to be safe
    (fewer than two distinctive surname tokens, or no year). ``name`` is the case name the
    citing text printed beside ``raw``; ``raw`` supplies the year."""
    year = _year_of(raw)
    if year is None:
        return None
    toks = frozenset(surnames(name))
    if len(toks) < 2:
        return None
    return toks, year
