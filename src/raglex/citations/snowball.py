"""The citation snowball (§5, §5a) — turn what the corpus *cites* into what to
*harvest* next.

Every extraction pass writes hanging edges to references the corpus doesn't yet
hold. Resolution links the ones whose targets have been harvested; the rest sit
pending. Read those pending candidates back through the *form* that produced them
and a picture of the frontier emerges:

- **CELEX** ``32016R0679`` → an EU regulation; harvestable via ``eu-legislation``.
- **CJEU CELEX** ``62018CJ0311`` → a CJEU judgment; harvestable via ``eu-cellar``.
- **ECLI** ``ECLI:NL:HR:2021:1234`` → a national judgment; the country code says
  *which* jurisdiction (NL → ``nl-rechtspraak``), even before an adapter exists.
- **Neutral citation** ``ewhc/2024/1`` → a common-law judgment; the court token
  (``EWHC``) is looked up in the court registry (``citations.courts``).

So a candidate is classified into ``(form, jurisdiction, adapter)`` *without
knowing the specific case* — which is exactly the snowball: detect a citation's
shape, infer where it lives, and either queue it against an existing adapter or
flag it as "a body we cite often but can't harvest yet — build an adapter". The
result ranks by how often the corpus reaches for each frontier so the highest-
value harvest (or new-adapter) work floats up.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass

from ..storage.catalogue import Catalogue
from .courts import classify

# CELEX sector/descriptor → human form + the adapter that fetches it. The number
# part is variable-width (treaty articles like 12008E267 = Art 267 TFEU, Charter
# 12007P008) and may carry a "(01)" suffix — so match 1–4 digits + optional suffix,
# not a fixed 4-digit block.
_CELEX_RE = re.compile(r"^(?P<sector>[1-9])\d{4}(?P<desc>[A-Z]{1,2})\d{1,4}(?:\(\d+\))?$", re.IGNORECASE)
_CELEX_DESC = {"R": "EU regulation", "L": "EU directive", "D": "EU decision"}
_ECLI_RE = re.compile(r"^ECLI:(?P<country>[A-Z]{2}):(?P<court>[A-Z0-9]+):", re.IGNORECASE)
_NEUTRAL_RE = re.compile(r"^(?P<court>[a-z]+)(?:/[a-z]+)?/(?:19|20)\d{2}/\d+$")
# ECLI country → the adapter that can fetch it today (extend as adapters land). "CE"
# (Council of Europe) is the ECtHR — ECLI:CE:ECHR:… → the HUDOC adapter.
_ECLI_ADAPTER = {"EU": "eu-cellar", "NL": "nl-rechtspraak", "GB": "uk-caselaw", "CE": "echr",
                 "FR": "fr-judilibre", "DE": "de-neuris"}
_NL_BWB_RE = re.compile(r"^BWBR\d{7}(?:@\d{4}-\d{2}-\d{2})?$", re.I)
# The adapters that can fetch ONE item by its id — the mirror of facade's
# ``_TARGETED_HARVEST`` (a test pins the two together). ``_classify`` answers "which
# source holds this", which is not the same question: gesetze-im-internet holds a German
# statute and NeuRIS holds a German judgment, but neither adapter takes a citation and
# returns that item, so the drain can only ever fail on them. Routability — what the
# harvest worklist offers and the drain attempts — is THIS set, so a reference is never
# queued for a fetch that cannot be built.
TARGETED_ADAPTERS = frozenset({
    "uk-legislation", "eu-legislation", "eu-preparatory", "uk-caselaw", "uk-hol",
    "eu-cellar", "echr", "nl-rechtspraak", "nl-legislation", "us-caselaw", "ca-canlii",
    "fr-legislation", "fr-conseil-etat",
    "at-justiz", "at-vwgh", "at-vfgh", "at-bvwg", "at-lvwg",
})


def is_fetchable(adapter: str | None) -> bool:
    """Can a single item be fetched from this source by id? (See TARGETED_ADAPTERS.)"""
    return adapter in TARGETED_ADAPTERS
# A bare ECHR application number (4451/70, 36022/97) — the resolvable key for an ECtHR
# case (the HUDOC adapter looks it up). Distinct from a CJEU number, which has a C-/T- prefix.
ECHR_APPNO_RE = re.compile(r"^\d{1,5}/\d{2}$")  # app-number year is always 2 digits
_ECHR_APPNO_RE = ECHR_APPNO_RE  # back-compat alias
_ECHR_ITEMID_RE = re.compile(r"^001-\d+$")  # opaque but exact HUDOC document identifier
# UK legislation slug prefixes (ukpga/1998/42, nisi/1981/1675, wsi/2016/413) —
# distinct from neutral citations. legislation.gov.uk hosts ALL UK jurisdictions
# (England/Wales/Scotland/NI), so every one of these is fetchable via uk-legislation.
UK_LEG_TYPES = {
    "ukpga", "ukla", "uksi", "ukcm", "ukmo", "uksro", "gbla", "gbppp",  # UK-wide
    "asp", "ssi", "asc", "aosp",                                        # Scotland
    "anaw", "mwa", "wsi", "asc",                                        # Wales
    "nia", "apni", "nisi", "nisr", "nisro", "mnia", "aip", "apgb", "aep",  # NI / historic
}
_UK_LEG_TYPES = UK_LEG_TYPES  # back-compat alias

# Split the UK legislation types into primary (Acts/Measures), secondary (statutory
# instruments / rules / orders), and assimilated (retained direct EU law) — so the
# worklist can be filtered and harvested one category at a time.
PRIMARY_LEG_TYPES = {
    "ukpga", "ukla", "asp", "anaw", "asc", "nia", "mwa", "ukcm", "apni",
    "mnia", "aosp", "aep", "apgb", "aip", "gbla",
}
SECONDARY_LEG_TYPES = {"uksi", "ssi", "wsi", "nisr", "nisro", "ukmo", "uksro", "nisi", "gbppp"}
ASSIMILATED_LEG_TYPES = {"eur", "eudr", "eudn", "eudc", "eufr", "european"}


def uk_leg_category(candidate: str | None) -> str | None:
    """A UK legislation candidate → "primary" | "secondary" | "assimilated" (else None)."""
    if not candidate or "/" not in candidate:
        return None
    head = candidate.split("/", 1)[0].lower()
    if head in PRIMARY_LEG_TYPES:
        return "primary"
    if head in SECONDARY_LEG_TYPES:
        return "secondary"
    if head in ASSIMILATED_LEG_TYPES:
        return "assimilated"
    return None

# legislation.gov.uk's *type-code* identifiers for assimilated (retained) EU law —
# the older sibling of the /european/{regulation|directive|decision}/… form. These ARE
# fetchable via uk-legislation (e.g. /eur/2008/1272/data.akn), so they must route there,
# not be mistaken for a neutral-citation court token ("EUDR", "EUR").
EU_ASSIMILATED_TYPES = {"eur", "eudr", "eudn", "eudc", "eufr"}


@dataclass(slots=True)
class Frontier:
    """One harvestable frontier the corpus keeps citing."""

    form: str  # "EU regulation" | "CJEU judgment" | "neutral citation (EWHC)" | …
    jurisdiction: str | None  # EU, NL, GB, CA, …
    adapter: str | None  # the source that can fetch it today, or None → build one
    candidates: int  # distinct references of this form not yet resolved
    occurrences: int  # total mentions across the corpus
    documents: int  # distinct citing documents
    sample: str  # an example candidate id (for the operator/agent)
    harvestable: bool  # True if an adapter exists; False → snowball needs an adapter


def _classify(candidate: str, kind: str) -> tuple[str, str | None, str | None]:
    """(form, jurisdiction, adapter) for a candidate id, from its shape alone."""
    low = candidate.lower()
    from .austrian import ris_source
    if source := ris_source(candidate):
        return "Austrian decision", "AT", source
    if low.startswith("fr:code:") or low.startswith("fr:text:") or candidate.upper().startswith(("LEGIARTI", "LEGITEXT", "JORFARTI", "JORFTEXT")):
        return "French legislation", "FR", "fr-legislation"
    if low.startswith("fr:pourvoi:") or candidate.upper().startswith("JURITEXT"):
        return "French judicial decision", "FR", "fr-judilibre"
    if low.startswith("fr:decision:") or candidate.upper().startswith(("CETATEXT", "CONSTEXT", "CNILTEXT")):
        return "French national decision", "FR", None
    if low.startswith("de/gesetz/") or low.startswith("eli/bund/"):
        return "German federal legislation", "DE", "de-gii"
    if low.startswith("de:case:"):
        return "German federal decision", "DE", "de-neuris"
    if _NL_BWB_RE.match(candidate):
        return "Dutch BWB legislation", "NL", "nl-legislation"
    if low.startswith("nl:law:"):
        return "Dutch legislation (named)", "NL", None
    if low.startswith("nl:ljn:"):
        return "Dutch case law (LJN)", "NL", None
    # An ECtHR case cited by name (EHRR grammar) — the candidate is "echr:<case name>",
    # resolved via a HUDOC docname search by the echr adapter (inferred, fuzzy).
    if kind == "echr_case" or candidate.lower().startswith("echr:"):
        return "ECHR case (by name)", "CoE", "echr"
    m = _CELEX_RE.match(candidate)
    if m:
        sector = m.group("sector")
        if sector == "6":
            return "CJEU judgment", "EU", "eu-cellar"
        if sector == "1":  # treaties / Charter / primary law (TFEU, TEU, CFR)
            return "EU treaty / primary law", "EU", "eu-legislation"
        if sector == "5":
            return "EU preparatory / Commission document", "EU", "eu-preparatory"
        return _CELEX_DESC.get(m.group("desc").upper()[0], "EU instrument"), "EU", "eu-legislation"
    m = _ECLI_RE.match(candidate)
    if m:
        country = m.group("country").upper()
        court = m.group("court").upper()
        # France has two court orders under one country code: the administrative
        # order (Conseil d'État / cours administratives d'appel / tribunaux
        # administratifs) is served by fr-conseil-etat, the judicial order (Cour de
        # cassation and below) by fr-judilibre. The Conseil constitutionnel lives in
        # Légifrance's CONSTIT fund.
        if country == "FR":
            if court.startswith(("CE", "CAA", "TA")):
                return f"ECLI judgment (FR:{court})", country, "fr-conseil-etat"
            adapter = {"CE": "fr-conseil-etat", "CAA": "fr-conseil-etat",
                       "TA": "fr-conseil-etat", "CC": "fr-legislation"}.get(
                           court, "fr-judilibre")
            return f"ECLI judgment (FR:{court})", country, adapter
        return f"ECLI judgment ({country})", country, _ECLI_ADAPTER.get(country)
    if _ECHR_ITEMID_RE.match(candidate):
        return "ECHR HUDOC item ID", "CoE", "echr"
    if _ECHR_APPNO_RE.match(candidate):
        return "ECHR application no.", "CoE", "echr"
    if candidate.lower() == "echr/convention":
        return "ECHR (Convention)", "CoE", None  # the treaty node; added in-corpus, not crawled
    if low == "uk/cpr" or low.startswith("uk/cpr/"):
        return "UK Civil Procedure Rules / Practice Direction", "GB", "uk-cpr"
    # Assimilated EU law (legislation.gov.uk /european/…) — the UK-hosted version,
    # fetched via uk-legislation (distinct from the EU original it assimilates).
    head = candidate.split("/", 1)[0].lower() if "/" in candidate else ""
    if candidate.lower().startswith("european/") or head in EU_ASSIMILATED_TYPES:
        return "Assimilated EU law (UK)", "GB", "uk-legislation"
    # UK legislation ids share the slug shape (ukpga/1998/42) — classify them
    # *before* the neutral-citation regex so they aren't mistaken for a court.
    if "/" in candidate and candidate.split("/")[0] in _UK_LEG_TYPES:
        return "UK legislation", "GB", "uk-legislation"
    # US reporter citations → CourtListener. Routable, so these join the harvest
    # worklist and the auto-drain like any other citation — but the free-tier quota is
    # 125 requests/day, so the adapter's budget ledger (not this classifier) is what
    # meters them: the drain simply stops for the day when the budget says stop.
    if re.fullmatch(r"us-case/cl-\d+", candidate, re.IGNORECASE):
        return "US case (CourtListener cluster)", "US", "us-caselaw"
    if head == "us":
        # Guard the year-as-volume misparse (English "[1958] P 561" → us/p/1958/561): no US
        # reporter reaches volume 1500, so such a candidate can never resolve at CourtListener
        # — keep it OUT of the routable worklist so it doesn't burn the daily API budget on
        # guaranteed 404s (these were minted by an older extractor and persist in the graph).
        from .us_cases import NEVER_MATCHED_SLUGS, plausible_us_volume

        parts = candidate.split("/")
        if len(parts) == 4 and not plausible_us_volume(parts[2]):
            return "US citation (misparsed — year as volume)", "US", None
        # The bare first-series Pacific Reporter is no longer extracted from prose at all
        # ("10 p. 100" is French for "10 per cent"), but the graph still holds the edges an
        # older extractor minted. Un-route them here too, so they neither offer themselves
        # for harvest nor spend the CourtListener quota until the repair clears them.
        if len(parts) > 1 and parts[1] in NEVER_MATCHED_SLUGS:
            return "US citation (ambiguous reporter — not routable)", "US", None
        return "US case (reporter)", "US", "us-caselaw"
    if head == "uscode":
        return "US Code", "US", None
    m = _NEUTRAL_RE.match(candidate)
    if m:
        court = m.group("court").upper()
        known = classify(court)
        if known and not known.generic:
            adapter = known.adapter
            # Canadian court-issued neutral citations are all addressable at CanLII
            # (metadata + citator, never full text — a fetched case becomes a stub
            # with a verified link). The bare "CanLII"-number pseudo-court is NOT
            # routed: its candidate carries no database, so it can't be looked up.
            from .courts import COURT_ISSUED
            if (adapter is None and known.jurisdiction == "CA"
                    and known.authority == COURT_ISSUED):
                adapter = "ca-canlii"
            return (f"neutral citation ({court})", known.jurisdiction, adapter)
        if known:
            # The tribunal isn't registered, but the medium-neutral-citation convention
            # puts the ISO country code first, so the citation still has a country. It
            # stays in the snowball (no adapter) while reading as e.g. Kenyan case law
            # rather than as an unplaceable unknown.
            return (f"neutral citation ({court})", known.jurisdiction, None)
        return (f"neutral citation ({court})", None, None)  # unknown court → snowball
    return (kind or "citation"), None, None


def snowball(catalogue: Catalogue, *, limit: int = 50, only_unresolved: bool = True,
             only_unharvestable: bool = False) -> list[dict]:
    """Rank the corpus's citation frontier. ``only_unresolved`` (default) keeps just
    the candidates that aren't already nodes — the actual harvest worklist;
    ``only_unharvestable`` narrows further to forms with no adapter — the
    "build-an-adapter" list."""
    buckets: dict[tuple[str, str | None, str | None], Frontier] = {}
    rows = catalogue.candidate_frequencies()
    # Which of these candidates are already nodes? Build the set of held keys once (two
    # cheap scans) and test membership — 165k point lookups / batched OR-queries were the
    # whole cost of this endpoint (a minute-plus over the production graph).
    held: set = catalogue.held_key_set() if only_unresolved else set()
    for row in rows:
        candidate = row["candidate_id"]
        if only_unresolved and (candidate in held or candidate.casefold() in held):
            continue  # already a node — not part of the frontier
        form, juris, adapter = _classify(candidate, row["entity_kind"])
        key = (form, juris, adapter)
        f = buckets.get(key)
        if f is None:
            f = buckets[key] = Frontier(
                form=form, jurisdiction=juris, adapter=adapter, candidates=0,
                occurrences=0, documents=0, sample=candidate,
                # "harvestable" means a fetch can actually be BUILT for one of these —
                # naming the source that holds them is not enough (TARGETED_ADAPTERS).
                harvestable=is_fetchable(adapter),
            )
        f.candidates += 1
        f.occurrences += row["occurrences"]
        f.documents += row["documents"]
    out = sorted(buckets.values(), key=lambda f: (f.occurrences, f.candidates), reverse=True)
    if only_unharvestable:
        out = [f for f in out if not f.harvestable]
    return [asdict(f) for f in out[:limit]]
