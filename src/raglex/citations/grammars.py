"""Citation grammars — the extensibility foundation (§5).

Each grammar is a named (pattern + normaliser) that recognises one citation form
and produces a candidate id + pinpoint + entity kind. Coverage grows by
*registering grammars* — per jurisdiction, per instrument type — not by rewriting
the extractor, mirroring the plug-in discipline of format parsers (§formats), tag
rules (§4a), and embedding providers (§6d).

A normaliser returns ``(candidate_id, pinpoint, kind_override)``: the candidate is
the resolvable form (so the §5b resolver's "prefer supplied dst_id" path links it
once the target is harvested); the pinpoint becomes the edge ``dst_anchor`` (the
article/section the citation targets); kind_override lets one grammar classify by
content (a CELEX is a regulation *or* a case depending on its sector).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable

from ..core.registry import Registry
from .courts import COURTS_BY_CODE, DIVISIONS

# Resolvable candidate, pinpoint anchor, optional entity-kind override.
Normalised = tuple[str | None, str | None, str | None]

# Sentinel kind_override: "this match is not a citation at all — drop it entirely".
# A normaliser returns it (via the third tuple slot) so the extractor skips the match
# instead of recording a candidate-less "maybe" (see grammar_citations). Used to suppress
# the bracketless grammar's false positives on currency codes / ISBNs / structure words.
DROP = "\x00drop"


@dataclass(frozen=True, slots=True)
class Grammar:
    name: str
    entity_kind: str
    pattern: re.Pattern[str]
    normalize: Callable[[re.Match[str]], Normalised]


# The grammar registry — the extension surface (§core.registry).
GRAMMARS: Registry[Grammar] = Registry("citation grammar")


def register(grammar: Grammar) -> None:
    GRAMMARS.register(grammar.name, grammar)


# -- helpers ----------------------------------------------------------------
# CELEX sector-3 descriptors. A FRAMEWORK decision is "F", not "D" — the third-pillar
# instruments were numbered separately — so "Council Framework Decision 2008/977/JHA on
# the protection of personal data" is 32008F0977. Matching only the word "Decision" built
# 32008D0977, an id that does not exist: 659 citations resolved to an empty stub the
# bare-CELEX path then created, while the real act sat beside it holding three.
_DESCRIPTOR = {"regulation": "R", "directive": "L", "decision": "D",
               "framework decision": "F"}


#: A 4-digit group is only a YEAR if the Union could have legislated in it. Four digits
#: beginning 19 or 20 are also an ordinary instrument NUMBER — "Regulation (EEC) No
#: 2092/91" (organic production), "No 2042/2003" (airworthiness), "No 1907/2006" (REACH)
#: — and reading the number as the year minted a CELEX for a year that will never come:
#: 32092R0091, 32042R2003, 31907R2006. Those ids name nothing, so every reference to the
#: real act landed on an empty stub, and each stub then became the antecedent that the
#: carry-forward pass attached the rest of the document's bare Articles to. 7,970 edges
#: over 344 such phantoms. The upper bound moves with the calendar rather than being
#: pinned, so next year's instruments still parse without an edit here.
_EU_FIRST_YEAR = 1951  # ECSC Treaty; nothing in the corpus is numbered earlier


def _plausible_eu_year(value: str) -> bool:
    from datetime import date

    return bool(re.fullmatch(r"(19|20)\d{2}", value)) and (
        _EU_FIRST_YEAR <= int(value) <= date.today().year + 1)


def _eu_celex(kind: str, a: str, b: str) -> str | None:
    """Build a CELEX from an EU instrument number. A 4-digit group is the year
    ('2016/679', '45/2001') **when it is a year the Union could have legislated in**;
    for the old 2-digit forms ('Directive 95/46', 'Regulation 1612/68') the convention
    differs by instrument — **directives put the year first**, regulations put it
    second — and a 2-digit year ≥31 is 19xx, else 20xx."""
    desc = _DESCRIPTOR.get(re.sub(r"\s+", " ", kind).strip().lower())
    if not desc:
        return None
    if _plausible_eu_year(a) and _plausible_eu_year(b):
        # Both readable as years — "2018/1999", "No 1980/2000". The numbering style
        # decides: from 2015 the Union writes year/number, before that number/year.
        year, num = (a, b) if int(a) >= 2015 else (b, a)
    elif _plausible_eu_year(a):
        year, num = a, b
    elif _plausible_eu_year(b):
        # Recent EU decisions are year/number. "Decision 1/2023" is
        # commonly an agency or joint committee decision, not 32023D0001.
        if desc == "D" and int(b) >= 2015:
            return None
        year, num = b, a
    elif re.fullmatch(r"(19|20)\d{2}", a) and re.fullmatch(r"(19|20)\d{2}", b):
        # Two four-digit groups and neither can be a year. Nothing here is a CELEX;
        # returning one anyway is what created the phantoms.
        return None
    else:
        # Old two-digit-year form. The *year* is the two-digit group, whichever side it's
        # on — "94/800" (Decision, year first) and "1831/81" (number first) both put the
        # 2-digit group in the year slot. Only when BOTH groups are two digits ("95/46") is
        # it ambiguous, and there the per-instrument convention decides: directives and
        # decisions are numbered year/number, regulations number/year.
        if re.fullmatch(r"\d\d", a) and not re.fullmatch(r"\d\d", b):
            yy, num = a, b
        elif re.fullmatch(r"\d\d", b) and not re.fullmatch(r"\d\d", a):
            yy, num = b, a
        elif kind.lower() in ("directive", "decision"):
            yy, num = a, b
        else:  # regulation
            yy, num = b, a
        if not re.fullmatch(r"\d\d", yy):
            return None
        year = ("19" if int(yy) >= 31 else "20") + f"{int(yy):02d}"
    # The same bound the four-digit path uses, applied to whatever this arrived at. The
    # two-digit rule reads "29" as 2029 and "28" as 2028, which have not happened —
    # "decision 29/10" and "directive 29/92/EEC" are numbered some other way, and a
    # CELEX invented for them names nothing.
    if not _plausible_eu_year(year):
        return None
    return f"3{year}{desc}{int(num):04d}"


# GDPR and its multilingual short names → its CELEX.
#
# This map is what lets the Commission's own drafting form resolve. EU guidance cites
# an instrument by short name with the pinpoint in FRONT and no "of the" —
# "Article 50(2) AI Act", "Article 34 DSA" — which the ``eu_named``/``eu_named_full``
# grammars below match directly. A name that is MISSING here doesn't merely fail to
# resolve: the bare "Article 50(2)" falls through to the carry-forward pass and is
# attached to whichever instrument was named most recently, which in a Commission
# opinion is usually a cross-reference to some other regulation. (Before the AI Act
# was added, the Commission's Opinion on the Code of Practice on transparency of
# AI-generated content had 31 of its Articles attributed to the DSA and one to the
# AI Act.) So: when the corpus takes on a body of guidance about an instrument, the
# instrument's short name belongs here.
_NAME_TO_CELEX = {
    "gdpr": "32016R0679", "avg": "32016R0679", "dsgvo": "32016R0679", "rgpd": "32016R0679",
    # Spelled out. The acronym was covered and the UK form has its own grammar, but the
    # instrument's actual NAME resolved to nothing at all — so a document that introduces
    # it properly ("the General Data Protection Regulation") before using the acronym got
    # no edge from the sentence that names it. Inside a UK regulator's material this then
    # rebinds to the assimilated instrument like every other form (citations.stage).
    "general data protection regulation": "32016R0679",
    # the digital-regulation instruments, cited by acronym or full name in guidance/cases
    "dma": "32022R1925", "digital markets act": "32022R1925",
    "dsa": "32022R2065", "digital services act": "32022R2065",
    "e-privacy directive": "32002L0058", "eprivacy directive": "32002L0058",
    # NB: "ePrivacy Regulation" is deliberately NOT mapped — it refers to the
    # (still-withdrawn) proposal, not Directive 2002/58, so mapping it here would
    # mint a confidently wrong edge to the existing Directive.
    "law enforcement directive": "32016L0680", "led": "32016L0680",
    # ── the 2022-2024 digital acquis ────────────────────────────────────────
    # The substance of the Commission's digital-strategy library and of the AI
    # Office's opinions, codes of practice and guidelines.
    "ai act": "32024R1689", "artificial intelligence act": "32024R1689",
    "data act": "32023R2854",
    "data governance act": "32022R0868",
    "nis2": "32022L2555", "nis 2": "32022L2555", "nis2 directive": "32022L2555",
    "nis 2 directive": "32022L2555",
    # ── the EU cybersecurity acquis ─────────────────────────────────────────
    # What ENISA's register is ABOUT, and what its guidance implements. Spelled-out
    # names only here: the acronyms these instruments are usually written by (CRA, CSA,
    # DORA, CER, RED) each mean something else in some other corner of this corpus, so
    # they are expanded only inside the sources where they can mean nothing else — see
    # citations.stage._ENISA_ALIASES.
    #
    # NIS1 and NIS2 are separate instruments and the older one is still the reference
    # point for a decade of national transposition. "The NIS Directive" without a number
    # is always 2016/1148: after 2022 the newer one is always written "NIS2".
    "nis directive": "32016L1148", "nis1": "32016L1148", "nis 1": "32016L1148",
    "nis1 directive": "32016L1148", "nis 1 directive": "32016L1148",
    "network and information security directive": "32016L1148",
    "cybersecurity act": "32019R0881", "eu cybersecurity act": "32019R0881",
    "cyber resilience act": "32024R2847",
    "cyber solidarity act": "32025R0038",
    "digital operational resilience act": "32022R2554",
    "dora regulation": "32022R2554",
    "critical entities resilience directive": "32022L2557",
    "cer directive": "32022L2557",
    "eidas regulation": "32014R0910",
    # Regulation (EU) 2024/1183 AMENDS eIDAS to create the European Digital Identity
    # Wallet; it is a distinct act and "eIDAS 2" means it, not the 2014 Regulation.
    "eidas 2": "32024R1183", "eidas2": "32024R1183",
    "eidas 2 regulation": "32024R1183",
    "european digital identity regulation": "32024R1183",
    "eucc": "32024R0482", "eucc scheme": "32024R0482",
    "cybercrime directive": "32013L0040",
    "attacks against information systems directive": "32013L0040",
    "emfa": "32024R1083", "european media freedom act": "32024R1083",
    "cyber resilience act": "32024R2847",
    "chips act": "32023R1781",
    "european accessibility act": "32019L0882",
    "open data directive": "32019L1024",
    "dsm directive": "32019L0790",
    # "the Copyright Directive" is 2001/29, not the DSM Directive. That is settled usage
    # in the Court's own judgments and its AGs' Opinions — Laserdisken, FAPL, Svensson,
    # YouTube/Cyando all use it of 2001/29, and the DSM is always "the DSM Directive" or
    # "the CDSM Directive". Mapped to the DSM it made 975 of that instrument's 1,252
    # name-matched citations somebody else's, 261 of them from judgments handed down
    # before the DSM existed, and each one then anchored the bare Articles around it.
    "copyright directive": "32001L0029",
    "eecc": "32018L1972", "european electronic communications code": "32018L1972",
    "avmsd": "32010L0013",
    "interoperable europe act": "32024R0903",
    "e-commerce directive": "32000L0031", "ecommerce directive": "32000L0031",
    # Consumer law rather than the digital acquis, but it is cited the same way and its
    # blacklist (Annex I) is the part the case law is about — "Annex I, point 29 UCPD".
    # Without the name here that reference resolves to nothing at all.
    "unfair commercial practices directive": "32005L0029", "ucpd": "32005L0029",
    # ── the EU intellectual-property acquis ─────────────────────────────────
    # The instruments the EUIPO Observatory's studies, the Commission's IP enforcement
    # work and the CJEU's trade-mark/copyright case law are ABOUT. Each is confirmed
    # held in the corpus. Names only where the name identifies ONE instrument: a bare
    # "the Designs Directive" meant 98/71/EC until 2024 and (EU) 2024/2823 after it, and
    # "the Customs Regulation" is a different act in every field, so neither is here —
    # the numeric grammar still resolves them when written out.
    "european union trade mark regulation": "32017R1001",
    "eu trade mark regulation": "32017R1001",
    "community trade mark regulation": "32017R1001",
    "trade mark directive": "32015L2436", "trade marks directive": "32015L2436",
    "european union trade mark directive": "32015L2436",
    "community design regulation": "32002R0006",
    "community designs regulation": "32002R0006",
    # Directive 2004/48/EC. "the Enforcement Directive" alone is used of other acts in
    # other fields, so only the qualified names are mapped (plus IPRED, its universal
    # acronym).
    "ip enforcement directive": "32004L0048",
    "ipr enforcement directive": "32004L0048",
    "intellectual property rights enforcement directive": "32004L0048",
    "trade secrets directive": "32016L0943",
    "customs enforcement regulation": "32013R0608",
    "ipr customs regulation": "32013R0608",
    "infosoc directive": "32001L0029", "information society directive": "32001L0029",
    "software directive": "32009L0024", "computer programs directive": "32009L0024",
    "database directive": "31996L0009",
    "rental and lending rights directive": "32006L0115",
    "rental and lending directive": "32006L0115",
    "term of protection directive": "32006L0116", "term directive": "32006L0116",
    "orphan works directive": "32012L0028",
    "marrakesh directive": "32017L1564",
    "portability regulation": "32017R1128",
    "satcab directive": "32019L0789",
    "collective rights management directive": "32014L0026",
    "crm directive": "32014L0026",
    "supplementary protection certificate regulation": "32009R0469",
    "spc regulation": "32009R0469",
    "unitary patent regulation": "32012R1257",
    "biotech directive": "31998L0044", "biotechnology directive": "31998L0044",
    "biotechnological inventions directive": "31998L0044",
    "geographical indications regulation": "32024R1143",
    "craft and industrial geographical indications regulation": "32023R2411",
    "community plant variety rights regulation": "31994R2100",
    "plant variety rights regulation": "31994R2100",
    # The two courts' Rules of Procedure. Every OJ application notice ends by asking
    # for costs "pursuant to Articles 133 and 134 of the Rules of Procedure of the
    # General Court", and the reference resolved to nothing at all: the name is not a
    # Regulation/Directive, so no numeric grammar could reach it.
    "rules of procedure of the general court": "32015Q0423(01)",
    "rules of procedure of the court of justice": "32012Q0929(01)",
    # The acronyms added to _EU_ACRONYMS need their own keys: the lookup is by the
    # matched text, folded, and an acronym never reaches the full-name map.
    "eutmr": "32017R1001", "eutmd": "32015L2436",
    "ipred": "32004L0048", "cdsm": "32019L0790",
    "eidas": "32014R0910",
}
# Acronyms are matched UPPERCASE-only (case-sensitive) so the common word "led" never
# resolves to the Law Enforcement Directive; the spelled-out names match case-
# insensitively (a separate pattern). Both look up through ``_name_to_celex``.
#
# "AI Act" is deliberately NOT in this uppercase-only list — it is written in mixed
# case ("AI Act", never "AI ACT" outside a heading) and is matched by the full-name
# pattern instead, which is case-insensitive and requires the whole two-word phrase.
# A bare uppercase "AIA"/"CRA"/"DGA"/"EAA" is likewise left out: those collide with
# ordinary initialisms in other corpora (a Canadian "CRA" is the Canada Revenue
# Agency), and the spelled-out names below carry them.
# EUTMR / EUTMD / IPRED / CDSM are the IP acquis's universal acronyms and collide with
# nothing. CDR, TSD, SPC and UPC are deliberately absent: each is an ordinary
# abbreviation somewhere else in this corpus, and their spelled-out names carry them.
# eIDAS and NIS1/NIS2 are the exceptions to "uppercase only": they are coined names
# rather than initialisms of ordinary words, they are always written in exactly this
# shape, and neither collides with anything. eIDAS must not swallow the "eIDAS 2"
# amending Regulation, which is a different act — the full-name route below carries
# that one, and this pattern stands out of its way.
_EU_ACRONYMS = (r"GDPR|AVG|DSGVO|RGPD|DMA(?!\.\d)|DSA(?!\.\d)|LED|NIS2|NIS1|EMFA|AVMSD|EECC|UCPD"
                r"|EUTMR|EUTMD|IPRED|CDSM|eIDAS(?!\s*2\b)|EUCC")
_EU_FULL_NAMES = "|".join(
    re.escape(k).replace(r"\ ", r"\s+")
    for k in sorted(_NAME_TO_CELEX, key=len, reverse=True) if " " in k)


def _name_to_celex(name: str) -> str | None:
    return _NAME_TO_CELEX.get(re.sub(r"\s+", " ", name).strip().lower())

# UK statute short names → legislation.gov.uk id (for "section N of the X Act").
_UK_ACT_TO_ID = {
    "freedom of information act 2000": "ukpga/2000/36",
    "foia": "ukpga/2000/36",
    "data protection act 2018": "ukpga/2018/12",
    "dpa 2018": "ukpga/2018/12",
    "data protection act 1998": "ukpga/1998/29",
    "dpa 1998": "ukpga/1998/29",
    # The 2025 Act that amends the UK GDPR, the DPA 2018 and PECR — named constantly in
    # current ICO guidance ("changes made by the Data (Use and Access) Act"). "DUAA" is
    # unambiguous but new, so it is expanded only inside ICO sources for now.
    "data (use and access) act 2025": "ukpga/2025/18",
    "data (use and access) act": "ukpga/2025/18",
    "human rights act 1998": "ukpga/1998/42",
    # the Online Safety Act 2023 — Ofcom's online-safety guidance implements its
    # sections/parts, so precise "section N of the Online Safety Act 2023" pinpoints
    # link the guidance to the exact provision (both directions, via the graph).
    "online safety act 2023": "ukpga/2023/50",
    "online safety act": "ukpga/2023/50",
    # The surveillance statutes. The full names are unambiguous anywhere; the acronyms
    # (RIPA, IPA) are not, and are expanded only inside the sources where they always
    # mean these — see citations.stage._SOURCE_ALIASES.
    "investigatory powers act 2016": "ukpga/2016/25",
    "investigatory powers act": "ukpga/2016/25",
    "regulation of investigatory powers act 2000": "ukpga/2000/23",
}

# Statutory instruments cited BY NAME. They need their own map, and their own grammar,
# for two reasons that the Act machinery cannot cover:
#
#  * ``uk_statute_named`` matches "<Title> Act|Measure <year>" and the vendored gazetteer
#    holds Acts — so an instrument called "… Regulations 2003" is invisible to both. The
#    only route to PECR was ``uk_si_named``, which requires the SERIES NUMBER to be
#    written out ("…Regulations 2003, SI 2003/2426"). A judgment that says "the Privacy
#    and Electronic Communications (EC Directive) Regulations 2003", or just "PECR",
#    resolved to nothing at all — which is why an instrument at the centre of UK
#    e-privacy law held 91 edges.
#  * an SI is pinpointed by REGULATION, not section, so the pinpoint this grammar emits
#    has to be "reg. 6" to meet the segment labels.
_UK_SI_TO_ID = {
    "pecr": "uksi/2003/2426",
    "privacy and electronic communications (ec directive) regulations 2003": "uksi/2003/2426",
    "privacy and electronic communications regulations 2003": "uksi/2003/2426",
    "privacy and electronic communications regulations": "uksi/2003/2426",
    # The Electronic Commerce (EC Directive) Regulations 2002 — the UK transposition of
    # the e-Commerce Directive, and the hosting/mere-conduit defences litigated with it.
    # NB no acronym: "ECR" is the European Court Reports and would collide catastrophically.
    "electronic commerce (ec directive) regulations 2002": "uksi/2002/2013",
    "electronic commerce (ec directive) regulations": "uksi/2002/2013",
    "electronic commerce regulations 2002": "uksi/2002/2013",
    "e-commerce regulations 2002": "uksi/2002/2013",
    # The rest of the Information Commissioner's statutory estate. Spelled-out names
    # only: "EIR" is an EU implementing-regulation abbreviation and "NIS" is the
    # directive, so both acronyms are expanded only inside ICO sources (see
    # citations.stage._ICO_ALIASES). Without these names an ICO decision notice's
    # "regulation 5(1) of the Environmental Information Regulations 2004" — the single
    # most-cited provision in UK information-rights practice — resolved to nothing.
    "environmental information regulations 2004": "uksi/2004/3391",
    "environmental information regulations": "uksi/2004/3391",
    "network and information systems regulations 2018": "uksi/2018/506",
    "network and information systems regulations": "uksi/2018/506",
    "inspire regulations 2009": "uksi/2009/3157",
    "inspire regulations": "uksi/2009/3157",
    "re-use of public sector information regulations 2015": "uksi/2015/1415",
    "re-use of public sector information regulations": "uksi/2015/1415",
    "data protection (charges and information) regulations 2018": "uksi/2018/480",
    "data protection (charges and information) regulations": "uksi/2018/480",
}
# The bare acronym is matched case-SENSITIVELY (uppercase only), the spelled-out names
# case-insensitively — the same discipline the EU acronyms use, so a lower-case "pecr"
# inside a word can never mint an edge.
_UK_SI_ACRONYMS = r"PECR"
_UK_SI_FULL_NAMES = "|".join(
    re.escape(k).replace(r"\ ", r"\s+")
    for k in sorted(_UK_SI_TO_ID, key=len, reverse=True) if " " in k)


# The many dash characters a PDF can encode a hyphen as — hyphen-minus, the Unicode
# hyphen/non-breaking hyphen, figure/en/em dash, horizontal bar, minus sign. CJEU case
# numbers ("C-311/18") and ECLIs come through PDFs with any of these.
_DASH = r"[-‐‑‒–—―−]"


def _ecli(m: "re.Match[str]") -> Normalised:
    v = m.group(0).upper()
    if not v.startswith("ECLI:"):  # bare EU:C:2020:559 (PDF-stripped prefix / OSCOLA) → full ECLI
        v = "ECLI:" + v
    return v, None, None


# -- grammars ---------------------------------------------------------------
# Full ECLI (any country) OR a bare ECLI without the "ECLI:" prefix — the latter
# turns up when a PDF drops the prefix or a citation style writes "EU:C:2020:559".
# The bare forms are an allow-list (EU:C/T/F, and CE:ECHR for Strasbourg) so the
# pattern can't swallow arbitrary "XX:YY:…" text. CE:ECHR is how CJEU opinions cite
# the ECtHR — "K.U. v. Finland (CE:ECHR:2008:1202JUD000287202, § 48)" — and the
# corpus already holds those judgments under exactly that ECLI, so recognising the
# bare form links them straight through instead of leaving a dangling reference.
register(Grammar(
    "ecli", "case",
    re.compile(
        r"(?:ECLI:[A-Z]{2}:[A-Z0-9]+|(?<![A-Za-z])(?:EU:[CTF]|CE:ECHR))"
        r":\d{4}:[A-Z0-9]+(?:[._-][A-Z0-9]+)*",
        re.IGNORECASE,
    ),
    _ecli,
))


def _irish_tacd(m: "re.Match[str]") -> Normalised:
    return f"tacd/{m.group('year')}/{int(m.group('num'))}", None, "case"


# The Irish Tax Appeals Commission prints and cites its determinations compactly:
# ``79TACD2026`` (sequence, TACD, year), not in the year-first neutral-cite shape.
register(Grammar(
    "irish_tacd", "case",
    re.compile(
        r"\b(?P<num>\d{1,5})\s*TACD\s*(?P<year>(?:20)\d{2})\b",
        re.IGNORECASE,
    ),
    _irish_tacd,
))

# -- neutral citations (common-law systems) ---------------------------------
# Detect the *shape* generically — for known AND unknown courts — so an unknown
# court token is still captured as a hanging edge and surfaces in the snowball
# (citations.snowball). The candidate is a normalised slug court[/div]/year/num.
_DIV_RE = "|".join(sorted(DIVISIONS, key=len, reverse=True))


# Law-report series abbreviations ([2023] 1 WLR 1327, [2022] AACR 4) — these look
# like neutral citations but the "court" token is a *report series*, not a court, so
# they must NOT mint a (wrong) neutral-citation candidate. They stay candidate-less
# "maybe" citations: recognised as a case reference, resolvable only by a lookup.
REPORT_SERIES = {
    "WLR", "AC", "QB", "KB", "CH", "FAM", "AACR", "ICR", "IRLR", "ECR", "CMLR",
    "BCLC", "FSR", "RPC", "FLR", "HRLR", "UKHRR", "EHRR", "LGR", "STC", "ER",
    "PIQR", "BMLR", "EMLR", "ENTLR", "INLR", "ACD", "COD", "WLUK", "NI",  # NI Law Reports
    "EHRLR", "EHRC", "CHRLD",  # European Human Rights Law Review etc.
    # further report/journal series the bracketless grammar was minting as fake courts —
    # they have no neutral-citation URI, so they stay candidate-less "maybe" citations
    "NJ",       # Nederlandse Jurisprudentie (Dutch law reports)
    "CLC",      # Commercial Law Cases
    "ETMR",     # European Trade Mark Reports
    "ILPR",     # International Litigation Procedure Reports
    "LMCLQ",    # Lloyd's Maritime & Commercial Law Quarterly
    "ECDR",     # European Copyright & Design Reports
    "ECC",      # European Commercial Cases
    "PLCR",     # Planning Law Case Reports
    "COPLR",    # Court of Protection Law Reports
    "EPOR",     # European Patent Office Reports
    "LCR",      # Licensing Case Reports
    "CLJ",      # Cambridge Law Journal
    "EULR",     # European Law Review
    "NE",       # North Eastern Reporter
    "JLR",      # Jersey Law Reports
    "BNB",      # Beslissingen Nederlandse Belastingrechtspraak (Dutch tax reports)
    "SLT",      # Scots Law Times
}

# Statute short-title abbreviations that the *bracketless* grammar ("2009 CTA 2010")
# wrongly grabs as a court token — they're tax/other Acts referenced by a year, not
# neutral citations. Listing them keeps "2009 CTA 2010" from minting a fake cta/2009/2010
# candidate. (Mostly the Tax Law Rewrite abbreviations.)
STATUTE_ABBREVS = {
    "CTA", "ITEPA", "ITTOIA", "TCGA", "TMA", "ITA", "VATA", "VERA", "TPDA", "FA",
    "ICTA", "CAA", "IHTA", "TIOPA", "FA2", "CRCA", "CEMA", "OTA", "TCTA",
}

# Tokens the *bracketless* grammar ("YEAR TOKEN NUMBER") grabs as a "court" that are not
# citations of anything — the year/token/number shape also spells out a monetary amount
# ("2000 NLG 25", "1987 USD 534"), an ISBN, a Westlaw locator, an EU Official Journal
# reference, or a document-structure word ("2005 … PART 3", "2012 … FINAL 12"). Left alone
# they mint a bogus resolvable slug (and "EUR …" is even mis-classified as UK assimilated
# EU law), so the normaliser DROPs them: recognised as noise, recorded as nothing.
NON_CITATION_TOKENS = {
    # ISO-4217 currency codes (amounts of money, not courts)
    "USD", "GBP", "EUR", "CHF", "DM", "DEM", "NLG", "HFL", "BFR", "DGB", "ITL",
    "FRF", "ESP", "NOK", "SEK", "DKK", "JPY", "ATS", "IEP", "LUF", "PTE", "GRD", "FIM",
    "CAD", "AUD",
    # publication / locator references (not case reports)
    "OJ", "OJL", "WL", "ISBN", "ISO", "SI", "SR",
    # document-structure / OCR junk swept up by "YEAR WORD NUMBER"
    "PART", "FINAL", "TOTAL", "FORM", "TABLE", "AND", "NO", "THE", "OF", "EN", "CY", "TO",
    # government-agency initialisms the bracketless grammar grabs as a "court"
    # ("In 2019 HMRC 5 assessments" → hmrc/2019/5) — parties/bodies, not courts.
    # (Kept to UK-only bodies; e.g. "FCA" is left out — it's a live neutral-citation
    # court token for the Federal Court of Australia.)
    "HMRC", "DWP", "ICO", "OFT",
}

# OCR / typo court codes → the canonical Find Case Law code, so the minted slug is
# harvestable (the corpus contains "EWCH" for "EWHC", producing 404-ing ewch/… slugs).
_COURT_ALIASES = {"EWCH": "EWHC"}


# Devolved-legislation series that the year-first shape sweeps up as "courts":
# "2000 ASP 1" is the Public Finance and Accountability (Scotland) Act 2000, not
# a case. The number IS the legislation.gov.uk slug, so mint it as an act.
_LEGISLATION_SERIES = {"ASP": "asp", "ANAW": "anaw", "ASC": "asc", "NIA": "nia"}


def _neutral(m: "re.Match[str]", *, court_override: str | None = None) -> Normalised:
    court = court_override or m.group("court")
    cu = court.upper()
    if cu in NON_CITATION_TOKENS:
        return None, None, DROP  # currency / ISBN / locator / structure word — not a citation
    if cu in _LEGISLATION_SERIES:  # "2000 ASP 1" → asp/2000/1, an act not a case
        return f"{_LEGISLATION_SERIES[cu]}/{m.group('year')}/{int(m.group('num'))}", None, "act"
    if cu in REPORT_SERIES or cu in STATUTE_ABBREVS:
        return None, None, "case"  # a report series / statute abbrev, not a court
    court = _COURT_ALIASES.get(cu, court)  # normalise typo'd court codes before minting the slug
    parts = [court.lower()]
    # The division/chamber becomes a path segment in the Find Case Law URI
    # (ewca/civ/…, ukut/aac/…). It appears EITHER before the number ("EWCA Civ 1")
    # OR after it in parentheses ("UKUT 440 (AAC)", "EWHC 22 (Admin)"); take
    # whichever is present so the candidate matches the canonical id.
    g = m.groupdict()
    seg = g.get("div") or g.get("chamber")
    if seg:
        parts.append(seg.lower())
    parts += [m.group("year"), m.group("num")]
    return "/".join(parts), None, "case"


def _neutral_bracketless(m: "re.Match[str]") -> Normalised:
    """Canada's two official-language codes identify one decision.

    Only apply this mapping to the bare year-first grammar.  Bracket style is the
    jurisdiction discriminator for colliding Commonwealth codes (notably FCA), and a
    bracketed token must retain its ordinary meaning.
    """
    from .courts import CANADIAN_FRENCH_COURT_EQUIVALENTS
    from .german import LAW_REPORT_SERIES

    court = m.group("court")
    # A continental law-report series has the same shape as a bracketless neutral
    # citation and is not one: "BGH vom 8.11.2007 BGHZ 174, 101" reads as year 2007,
    # court BGHZ, number 174 — a "case" that is really the official BGH civil reports,
    # and the Austrian "RK 24.3.2006" (Rechtskraft, the date a conviction became final)
    # reads the same way. Neither names a court, so neither can mint a case node.
    if court.casefold() in LAW_REPORT_SERIES:
        return None, None, DROP
    canonical = CANADIAN_FRENCH_COURT_EQUIVALENTS.get(court.upper(), court)
    return _neutral(m, court_override=canonical)


# Bracketed form: "[2024] UKSC 12", "[2024] EWCA Civ 1", "[2012] UKUT 440 (AAC)",
# "[2024] EWHC 22 (Admin)". The trailing parenthetical chamber/division is folded
# into the slug (so it resolves to ukut/aac/2012/440, not a 404 on ukut/2012/440).
register(Grammar(
    "neutral_citation", "case",
    re.compile(
        rf"\[(?P<year>(?:19|20)\d{{2}})\]\s+(?P<court>[A-Z][A-Za-z]{{1,9}})"
        rf"(?:\s+(?P<div>{_DIV_RE}))?\s+(?P<num>\d+)"
        rf"(?:\s+\((?P<chamber>[A-Za-z]{{2,12}})\))?"
    ),
    _neutral,
))

# Classic law reports live in citations/reporters.py — an exhaustive, punctuation-tolerant
# set of series and three structural shapes (modern "[1982] AC 1", English Reports
# "150 ER 1030", old Law Reports "(1868) LR 3 HL 330"). Registered near the bottom of this
# module, after the neutral-citation grammar so a genuine neutral citation wins any overlap.

# An ECtHR case cited by name + EHRR ("Osman v UK (2000) 29 EHRR 245"). HUDOC has no
# EHRR-number index, but it DOES index the case name (docname), so we capture the
# "X v <Respondent>" name as the candidate and resolve it via a HUDOC name search (an
# inferred, name-based match → routed to the echr adapter). The captured name is also
# what tags an otherwise-bare EHRR citation as ECHR.
_ECHR_CASE_NAME = (
    # applicant-name run bounded {0,7}: unbounded, it has the same failure mode as the
    # statute-title grammar — every capitalised word starts a scan across any long run of
    # capitalised tokens hunting for a " v " that never comes (tables of names, headings).
    r"(?P<name>[A-Z][A-Za-z.'’-]+(?:\s+(?:and\s+Others|and\s+[A-Z][A-Za-z.'’-]+|"
    r"[A-Z][A-Za-z.'’-]+)){0,7}?\s+v\.?\s+(?:the\s+)?[A-Z][A-Za-z.'’-]+(?:\s+[A-Z][A-Za-z.'’-]+){0,3})"
)


def _echr_named(m: "re.Match[str]") -> Normalised:
    name = (m.groupdict().get("name") or "").strip().rstrip(",")
    name = re.sub(r"\s+", " ", name) if name else None
    # prefix marks it as a HUDOC-name candidate, so the worklist routes it to the echr
    # adapter (docname search) even though the dst_id is a free-text name, not an id.
    return (f"echr:{name}" if name else None), None, "echr_case"


register(Grammar(
    "echr_report", "echr_case",
    re.compile(rf"{_ECHR_CASE_NAME}\s*,?\s*\((?:19|20)\d{{2}}(?:-\d{{2}})?\)\s+\d+\s+EHRR\s+\d+"),
    _echr_named,
))

# ECHR application number — the resolvable key for a Strasbourg case. Many surface forms:
# "no. 4451/70", "Application no. 5493/72", "App no 47940/99" (OSCOLA, no full stop),
# "App. No. 60561/14" (Bluebook), "nos. 16064/90 and 2 others", "(dec.) [GC], no. 36022/97",
# "no. 3/02" (short). Resilience: the year is ALWAYS two digits (4451/**70**), so requiring
# ``/\d\d`` (not more) cleanly excludes EU instruments cited "No 1/2003" / "No 17/62"; the
# negative look-behinds drop "Regulation/Directive/Decision No …". Captures the FIRST number
# of a joined set — enough to resolve the case via HUDOC. → echr adapter.
# An EU instrument reference immediately before "No <n>/<yy>" — the lookbehinds above
# can't see past the parenthetical treaty tag ("Regulation (EEC) No 1408/71",
# "Directive (EU) 2016/680 …"), which minted famous regulations as bogus ECHR appnos
# (1408/71 was one of the most-cited "applications" in the corpus).
_EU_INSTRUMENT_BEFORE = re.compile(
    r"(?:regulation|directive|decision|protocol)s?\s*(?:\([A-Za-z]{2,8}(?:,?\s*[A-Za-z]+)?\)\s*)?$",
    re.IGNORECASE,
)


def _echr_appno(m: "re.Match[str]") -> Normalised:
    before = m.string[max(0, m.start() - 40): m.start()]
    if _EU_INSTRUMENT_BEFORE.search(before):
        return None, None, DROP  # "…Regulation (EEC) No 1408/71" — an EU instrument, not an appno
    # "Case No 9/70" is a pre-1989 CJEU case number, not a Strasbourg application
    # number — the cjeu grammar owns it (and a 2-digit "year" like /70 is a CJEU
    # tell; ECHR application numbers run /YY too, but never behind "Case")
    if re.search(r"(?i)\bcases?\s*$", before):
        return None, None, DROP
    return m.group("appno"), None, "case"


register(Grammar(
    "echr_appno", "case",
    re.compile(
        r"(?<!egulation )(?<!irective )(?<!ecision )(?<!Order )"
        r"(?:App(?:lication)?s?\.?\s+)?nos?\.?\s*(?P<appno>\d{1,5}/\d{2})(?!\d)",
        re.IGNORECASE,
    ),
    _echr_appno,
))

# (CanLII citations — "1997 CanLII 358 (SCC)" — are handled by the commonwealth
# grammar set, which mints canlii/YYYY/N candidates; the parallel-adjacency miner
# clusters them with SCR/neutral forms cited in the same breath.)

# Bracketless form (Canada / India): "2024 SCC 1", "2023 INSC 456". Tighter to
# curb false positives — a 4-digit year, an all-caps 2–6 letter court token, a
# number. Resolution still gates whether it points at a real node.
register(Grammar(
    "neutral_citation_bracketless", "case",
    re.compile(r"\b(?P<year>(?:19|20)\d{2})\s+(?P<court>[A-Z]{2,6})\s+(?P<num>\d{1,5})\b"),
    _neutral_bracketless,
))


# "Case C-311/18", "C-617/10", "C-11/26 P" (appeal), "C-619/18 PPU" (urgent),
# "T-1/24 R" (interim), joined cases "C-293/12 and C-594/12". → CJEU CELEX
# (6 + year + CJ/TJ + number). The procedure suffix (P/PPU/R/DEP/…) is recorded
# in the matched text but doesn't change the CELEX descriptor (still a judgment);
# the 2-digit /NN year is 20NN. Candidate resolves to the ECLI-keyed judgment via
# the CELEX→ECLI alias the pipeline registers on harvest.
_CJEU_SUFFIX = rf"P{_DASH}R|P|PPU|R|RENV|REV|REC|DEP|OST|SA|AJ|INT|OP|TO"


def _cjeu_case_celex(m: "re.Match[str]") -> Normalised:
    court = {"C": "CJ", "T": "TJ", "F": "FJ"}.get(m.group("court").upper(), "CJ")
    yy = m.group("year")
    year = ("20" if int(yy) < 60 else "19") + yy if len(yy) == 2 else yy
    return f"6{year}{court}{int(m.group('num')):04d}", None, "case"


register(Grammar(
    "cjeu_case_number", "case",
    re.compile(
        rf"\b(?:Joined\s+Cases?\s+|Cases?\s+|Case\s+)?"
        # PDFs/typesetting often put spaces around the dash: "C - 176/03", "T – 344/99"
        rf"(?P<court>[CTF])\s*{_DASH}\s*(?P<num>\d+)/(?P<year>\d{{2,4}})"
        rf"(?:\s+(?:{_CJEU_SUFFIX}))?\b"
    ),
    _cjeu_case_celex,
))


def _cjeu_old_celex(m: "re.Match[str]") -> Normalised:
    yy = m.group("year")
    # The bracketless "Case N/YY" form only existed 1952–1989, so a 2-digit year is
    # always 19xx — Case 9/56 (Meroni) is 1956, not 2056. (The C-/T- prefixed form,
    # which starts in 1989, keeps the <60 → 20xx rule below.)
    year = "19" + yy if len(yy) == 2 else yy
    return f"6{year}CJ{int(m.group('num')):04d}", None, "case"  # pre-1989: all Court of Justice


# Pre-1989 EU cases had NO court letter — "Case 240/83", "Joined Cases 56/64 and 58/64".
# They were all Court of Justice (CJ). Require the "Case"/"Cases" cue so a bare "240/83"
# (a fraction, a ratio) isn't mistaken for a case number. The older reports write
# "Case No 9/70" / "Case No. 13/68" — the "No" must be allowed, and it must WIN over
# the ECHR application-number grammar (which would otherwise read "No 9/70" as a
# Strasbourg appno); the longer "Case No 9/70" span carries it through the dedupe.
register(Grammar(
    "cjeu_case_number_old", "case",
    re.compile(
        rf"\b(?:Joined\s+Cases?|Cases?|Case)\s+(?:Nos?\.?\s+)?(?P<num>\d+)/(?P<year>\d{{2,4}})\b"
    ),
    _cjeu_old_celex,
))

# European Court Reports — the pre-ECLI report citation for EU cases: "[1985] ECR 531",
# "[2002] ECR II-2905" (II = General Court/CFI), "[2005] ECR I-7879" (I = Court of
# Justice). No CELEX is derivable from the page number, so like a law report it's a
# candidate-less "maybe" the user resolves/disposes of manually. OCR mangles the
# volume ("II-" → "1-"/"11-"/"2-"/"ll-"/"Il-"), so the volume token is read loosely.
register(Grammar(
    "ecr_report", "case",
    re.compile(
        r"\[(?:19|20)\d{2}\]\s+E\.?C\.?R\.?\s+(?:(?:I{1,2}|ll?|Il|1{1,2}|2)\s*[-‐‑‒–—―−]\s*)?\d+",
        re.IGNORECASE,
    ),
    lambda m: (None, None, "case"),  # candidate-less → flagged for manual handling
))

# Classic UK/Irish/Commonwealth law reports — "[1982] AC 1", "(1985) 80 Cr App R 1",
# "(1868) LR 3 HL 330", "150 ER 1030". The pre-neutral-citation way of citing a case;
# there's no fetchable id, so like the ECR these are candidate-less, but recognising them
# surfaces heavily-cited pre-2001 authorities the corpus can't hold (reporters.py owns the
# series list and the three structural shapes). entity_kind ``law_report`` keeps them out
# of the routable worklist and into the "cited but unfetchable" frontier, where the reader
# offers a BAILII link and an upload resolves them.
from .reporters import (  # noqa: E402
    ENGLISH_REPORTS_RE,
    OLD_LAW_REPORTS_RE,
    REPORT_RE,
    REPORT_SERIES as _ALL_REPORT_SERIES,
    SCOTS_BARE_RE,
)

# Fold every report-series token into the set the neutral-citation grammars use to reject
# a court, so "1999 SC 583" (Session Cases) is never minted as a fake sc/1999/583 slug.
#
# Registered court codes are held back from the whole set — both the hand-listed literal
# above and the folded additions. A token in BOTH tables (SGCA the Singapore court and a
# "series"; JLR the Jersey court and the Jersey Law Reports) must resolve as the court, or
# the neutral grammar rejects "[2011] SGCA 9" as a report and the court mints no candidate
# at all. Courts always win — pruning the final set makes that hold no matter which table
# introduced the collision.
_REPORT_TOKENS = {re.sub(r"[.\s'’&]", "", s).upper() for s in _ALL_REPORT_SERIES}
REPORT_SERIES = (REPORT_SERIES | _REPORT_TOKENS) - set(COURTS_BY_CODE)


def _law_report(m: "re.Match[str]") -> Normalised:
    # candidate-less (no fetchable id) — recognising it makes an unfetchable authority
    # visible + rankable; entity_kind 'case' keeps pinpoint + treatment logic working.
    return None, None, "case"


for _name, _pat in (
    ("law_report", REPORT_RE),
    ("law_report_old_lr", OLD_LAW_REPORTS_RE),
    ("law_report_er", ENGLISH_REPORTS_RE),
    ("law_report_scots", SCOTS_BARE_RE),
):
    register(Grammar(_name, "case", _pat, _law_report))


def _celex_kind(celex: str) -> str:
    sector = celex[0]
    if sector == "6":
        return "case"
    desc = celex[5] if len(celex) > 5 else ""
    return {"R": "regulation", "L": "directive", "D": "decision"}.get(desc, "eu_instrument")


register(Grammar(
    "celex", "eu_instrument",
    re.compile(r"\b\d{5}[A-Z]{1,2}\d{4}\b"),
    lambda m: (m.group(0).upper(), None, _celex_kind(m.group(0).upper())),
))


# European Parliament adopted texts. Parliament cites its own resolutions as
# "P9_TA(2024)0138"; the Official Journal and the Legislative Observatory print the same
# document as "T9-0138/2024"; a Commission follow-up uses either. None of the three is a
# CELEX, and the CELEX cannot be derived from them — its descriptor is AP for a
# legislative resolution and IP for every other, which the Parliament's own reference
# does not record. So the candidate is the P-form, which ``eu-ep-resolutions`` mints as
# an alias on every text it stores; both spellings therefore reach the same node.
def _ep_adopted_text(term: str, year: str, number: str) -> Normalised:
    return f"P{int(term)}_TA({year}){int(number):04d}", None, "eu_instrument"


register(Grammar(
    "ep_adopted_text", "eu_instrument",
    re.compile(r"\bP(\d{1,2})[_ ]TA(?:-PROV)?\s*\(\s*(\d{4})\s*\)\s*(\d{3,4})\b"),
    lambda m: _ep_adopted_text(m.group(1), m.group(2), m.group(3)),
))
register(Grammar(
    "ep_adopted_text_oj", "eu_instrument",
    # Anchored on the "T" series letter and a 4-digit year so it cannot swallow a CJEU
    # case number ("T-1/24" is a General Court case: two digits after the slash, and no
    # four-digit item number before it).
    re.compile(r"\bT(\d{1,2})-(\d{4})/(\d{4})\b"),
    lambda m: _ep_adopted_text(m.group(1), m.group(3), m.group(2)),
))

# The pinpoint an EU short-name citation carries in FRONT of the instrument. Three things
# it must reach, all of which were silently lost before — and lost badly, because a prefix
# the pattern can't parse doesn't merely drop the pinpoint: the match degrades to a bare
# "AI Act", and the orphaned "Article 53(2)(a)" then falls to the carry-forward pass and is
# attributed to whichever instrument was named last (the failure this module's own comment
# warns about, one level down).
#
#  * the LETTER-POINT form, which is how EU drafting actually pins — "Article 53(2)(a)",
#    "Article 3(1)(b) of the DSA", "Article 6(1)(iii)";
#  * a trailing "point (a)" / "paragraph 2", folded into the same paren form so one
#    provision has one anchor however it was written;
#  * ANNEXES — "Annex XII AI Act", "Annex XI, Section 1 AI Act". The annexes are where
#    these instruments put their substantive obligations, and a code of practice cites
#    them exactly as it cites an article.
#
# (Recitals are NOT here: they have their own grammar below, which handles the ranges and
# "of the"-forms an article never takes.)
#
# Emitted as written — "Annex XII", not "Annex 12" — like every other pinpoint here: the
# roman numeral is the form the instrument itself uses.
_EU_ART_NUM = r"\d+[a-z]?(?:\((?:\d{1,3}[a-z]?|[a-z]{1,3})\))*"
# An annex is pinned to a POINT as often as an article is pinned to a paragraph — the
# UCPD's blacklist is thirty-one numbered points inside Annex I, and the case law that
# matters is about "Annex I, point 29", never about Annex I at large. Both orders are
# ordinary drafting and both mean the same provision, so both fold to one anchor.
def _annex_point(group: str) -> str:
    return rf"(?:points?|paragraphs?|paras?)\.?\s*\(?(?P<{group}>\d{{1,3}}[a-z]?)\)?"


_EU_PINPOINT = (
    r"(?:(?:Art(?:icle|\.)?\s*(?P<art>" + _EU_ART_NUM + r")"
    r"(?:,?\s*(?:point|paragraph|para\.?|subpara(?:graph)?)\s*\(?(?P<pt>\d{1,3}[a-z]?|[a-z]{1,3})\)?)?"
    # "point 29 of Annex I" — before the plain form, or the reverse order is read as a
    # bare annex reference and the point is dropped on the floor.
    + r"|" + _annex_point("ranxpt")
    + r"\s*(?:of|to|in)\s+(?:the\s+)?Annex\s+(?P<ranx>[IVXLC]{1,6})\b"
    r"|Annex\s+(?P<anx>[IVXLC]{1,6})\b(?:(?P<anxsec>,?\s*Section\s+\d+)"
    + r"|,?\s*" + _annex_point("anxpt") + r")?)"
    # "to" as well as "of": an annex is cited "Annex I TO Directive 2005/29/EC", which
    # this connector rejected, so the whole reference degraded to the bare instrument.
    r"\s*,?\s+(?:(?:of|to|in)\s+)?(?:the\s+)?)?"
)


def _eu_pinpoint_of(m: "re.Match[str]") -> str | None:
    g = m.groupdict()
    if g.get("art"):
        # "Article 53(2), point (a)" and "Article 53(2)(a)" are the same provision.
        point = f"({g['pt']})" if g.get("pt") else ""
        return f"Article {m.group('art')}{point}"
    annex = g.get("anx") or g.get("ranx")
    if annex:
        section = (g.get("anxsec") or "").strip().lstrip(",").strip()
        point = g.get("anxpt") or g.get("ranxpt")
        tail = f", {section}" if section else f", point {point}" if point else ""
        return f"Annex {annex}{tail}"
    return None


def _eu_prefixed(m: "re.Match[str]") -> bool:
    """Did this reference carry a pinpoint? (Which is the citation-shaped context the
    ambiguous acronyms need before they may resolve at all.)"""
    g = m.groupdict()
    return bool(g.get("art") or g.get("anx") or g.get("ranx"))



# "Article 17 of Regulation (EU) 2016/679", "Annex I, point 29 to Directive 2005/29/EC",
# "Directive 2002/58/EC", with pinpoint.
#
# Shares _EU_PINPOINT with the named-instrument grammars rather than carrying its own.
# The private copy it used to have understood "Article N" and nothing else, so an
# instrument cited by NUMBER lost every annex, letter-point and trailing-point pinpoint
# that the same instrument cited by NAME kept — the citation still resolved, which is
# what made the loss invisible: it just arrived pinned to nothing in particular.
# Case numbers and numbered publications have their own namespaces. The
# issuing body matters: an urgent binding decision and an ordinary one can
# have the very same number and year.
register(Grammar(
    "commission_case", "case",
    re.compile(r"\b(?:DMA|DSA|AT|SA|M)\.\d{4,7}\b"),
    lambda m: ("eu:commission:" + m[0].lower(), None, None),
))

_EDPB_NUMBER = (r"(?P<series>(?:Urgent\s+)?Binding\s+Decision|Guidelines|Opinion)"
                r"\s+(?:No\.?\s*)?(?P<number>\d{1,3})/(?P<year>20\d{2})\b")


def _edpb_alias(m):
    series = "-".join(m["series"].lower().split())
    return f"edpb:{series}:{int(m['number'])}/{m['year']}"


def edpb_title_alias(title: str) -> str | None:
    m = re.match(r"(?:EDPB\s+)?" + _EDPB_NUMBER, title.strip(), re.I)
    return _edpb_alias(m) if m else None


for _position, _pattern in (
    ("prefix", r"\b(?:EDPB|European Data Protection Board)\s+" + _EDPB_NUMBER),
    ("suffix", r"\b" + _EDPB_NUMBER + r"\s+of\s+(?:the\s+)?(?:EDPB|European Data Protection Board)\b"),
):
    register(Grammar("edpb_" + _position, "guidance", re.compile(_pattern, re.I),
                     lambda m: (_edpb_alias(m), None, None)))

register(Grammar(
    "wp29_publication", "guidance",
    re.compile(r"\bWP\s*([1-9]\d{2})\b"),
    lambda m: ("a29wp/wp" + m[1], None, None),
))
register(Grammar(
    "it_garante_docweb", "decision",
    re.compile(r"\bdoc\.?\s*web\s+(?:n[.°]?\s*)?(\d{6,9})\b", re.I),
    lambda m: ("it/garante/docweb/" + m[1], None, None),
))

register(Grammar(
    "eu_instrument_numeric", "regulation",
    re.compile(
        _EU_PINPOINT
        + r"(?:(?:Council|Commission|European\s+Parliament\s+and\s+(?:of\s+the\s+)?Council)\s+)?(?:(?:Implementing|Delegated)\s+)?(?P<kind>(?:Framework\s+)?(?:Regulation|Directive|Decision))\s*(?:\((?:EU|EC|EEC)\)\s*)?"
        r"(?:No\.?\s*)?(?P<a>\d{1,4})/(?P<b>\d{1,4})(?:/(?:EU|EC|EEC|JHA|CFSP|PESC|Euratom))?\b",
        re.IGNORECASE,
    ),
    lambda m: _eu_numeric(m),
))


#: An instrument number INTERRUPTED by a bracketed number is not that instrument. The
#: OJ's own Formex for 62025CN0245 reads "Regulation No 2024/1[68]9" — the AI Act,
#: 2024/1689, with a stray "[68]" typeset into the middle of it (the footnote beside it
#: spells the number correctly). The grammar matched the "2024/1" prefix and minted five
#: confident references to a Regulation 2024/1, pinned to "Article 86(1)" and "Annex III,
#: point 8". A source typo we cannot repair is still a source typo we must not launder
#: into a citation of a different instrument.
_INTERRUPTED_NUMBER_RE = re.compile(r"^\[\d{1,4}\]\d")


def _eu_numeric(m: "re.Match[str]") -> Normalised:
    if _INTERRUPTED_NUMBER_RE.match(m.string[m.end():m.end() + 10]):
        return None, None, DROP
    return (
        _eu_celex(m.group("kind"), m.group("a"), m.group("b")),
        _eu_pinpoint_of(m),
        m.group("kind").lower(),
    )

# "Article 10 of the Convention" / "Article 8 ECHR" / "Art. 6 of the European Convention on
# Human Rights" → the European Convention on Human Rights (ETS No. 5). Without this, a bare
# "Article 10" carries forward to the last-named EU instrument — wrong when it's the ECHR.
# "of the Geneva Convention" etc. don't match (the word between "the" and "Convention" breaks
# it); plain "the Convention" in this domain means the ECHR.
register(Grammar(
    "echr_convention_article", "treaty",
    re.compile(
        r"\bArt(?:icle)?s?\.?\s+(?P<num>\d{1,2})(?:\s*§+\s*\d+)?\s+"
        r"(?:of\s+the\s+)?"
        r"(?:(?:European\s+)?Convention(?:\s+on\s+Human\s+Rights)?|ECHR)\b",
        re.IGNORECASE,
    ),
    lambda m: ("echr/convention", f"Article {m.group('num')}", "treaty"),
))

# The first ECHR Protocol is a separate treaty, with its own Article 1. Keep
# the protocol in the matched span so carry-forward cannot attach it to the Convention.
register(Grammar(
    "echr_first_protocol_article", "treaty",
    re.compile(
        r"\bArt(?:icle)?\.?\s+(?P<num>[1-6])(?!\d)\s+of\s+"
        r"(?:the\s+)?(?:First\s+Protocol\b|Protocol\s+(?:No\.?\s*)?1\b)"
        r"(?:(?:\s+to\s+(?:the\s+)?(?:(?:European\s+)?Convention\s+on\s+Human\s+Rights"
        r"|Convention\b(?!\s+(?:on|for)\b)|ECHR)\b)|(?!\s+(?:to|of)\b))",
        re.IGNORECASE,
    ),
    lambda m: ("coe/treaty/009", f"Article {m.group('num')}", "treaty"),
))

# The rest of the Council of Europe Treaty Series.  The Treaty Office itself uses both
# forms after the 2004 rename, and legal writing commonly puts the pinpoint before the
# reference: "Article 9 of CETS No. 108".  Number 005 is the ECHR and must land on the
# long-established ``echr/convention`` node rather than fork it under the generic series.
register(Grammar(
    "coe_treaty_series", "treaty",
    re.compile(
        r"(?:\bArt(?:icle)?s?\.?\s+(?P<article>\d+[A-Za-z]?)"
        r"(?:\s*\((?P<paragraph>\d+)\))?\s+(?:of\s+)?)?"
        r"\b(?P<series>CETS|ETS)\s*(?:No\.?\s*)?(?P<number>\d{1,3}[A-Z]?)\b",
        re.IGNORECASE,
    ),
    lambda m: (
        "echr/convention" if m.group("number").upper().zfill(3) == "005"
        else f"coe/treaty/{m.group('number').upper().zfill(3)}",
        (f"Article {m.group('article')}"
         + (f"({m.group('paragraph')})" if m.group("paragraph") else ""))
        if m.group("article") else None,
        "treaty",
    ),
))

# EU primary law + the Charter, cited by name: "Article 4(2) TEU", "Article 267 of
# the Treaty on the Functioning of the European Union", "Article 52(1) of the
# Charter of Fundamental Rights". These weren't recognised at all, so the reference
# vanished (and a bare "Article 6" then carried forward to the last-named directive,
# which is exactly the Charter-vs-Directive mix-up flagged in the corpus). The
# candidate is the consolidated CELEX so every reference clusters to one node and
# the instrument is harvestable. The "(2)" sub-article rides along as the pinpoint.
_EU_TREATIES = (
    (r"(?:the\s+)?Treaty\s+on\s+the\s+Functioning\s+of\s+the\s+European\s+Union|TFEU|TFUE"
     r"|(?:le\s+)?Trait[ée]\s+sur\s+le\s+fonctionnement\s+de\s+l['’]Union\s+europ[ée]enne", "12016E"),
    (r"(?:the\s+)?Treaty\s+on\s+European\s+Union|TEU|TUE"
     r"|(?:le\s+)?Trait[ée]\s+sur\s+l['’]Union\s+europ[ée]enne", "12016M"),
    (r"(?:the\s+)?Charter\s+of\s+Fundamental\s+Rights(?:\s+of\s+the\s+European\s+Union)?"
     r"|(?:the\s+)?EU\s+Charter|CFREU|the\s+Charter"
     r"|(?:la\s+)?Charte\s+des\s+droits\s+fondamentaux(?:\s+de\s+l['’]Union\s+europ[ée]enne)?", "12012P"),
)
for _i, (_names, _celex) in enumerate(_EU_TREATIES):
    def _treaty_ref(celex):
        def normalise(m):
            pinpoint = f"Article {m.group('art')}"
            if m.group("fr_para"):
                pinpoint += f"({m.group('fr_para')})"
            return celex, pinpoint, "treaty"
        return normalise

    register(Grammar(
        f"eu_treaty_{_celex}", "treaty",
        re.compile(
            # Sub-parts may be LETTERED as well as numbered: "Article 41(2)(c) of the
            # Charter" is ordinary drafting, and requiring digits threw the whole
            # citation away rather than degrading to "Article 41(2)".
            rf"\bArt(?:icle|\.)?s?\.?\s*(?P<art>\d+[a-z]?(?:\((?:\d+[a-z]?|[a-z])\))*)"
            # …and the paragraph may be spelled out, in English as well as French:
            # "Article 296, paragraph 2, TFEU" resolved to nothing, so a bare
            # "Article 296" then carried forward to whatever was last named.
            rf"(?:\s*,?\s*(?:paragraphs?|paras?\.?|paragraphe|§)\s*(?P<fr_para>\d+))?\s*,?\s+"
            rf"(?:(?:of|du|de\s+la|des)\s+)?(?:{_names})\b",
            re.IGNORECASE,
        ),
        _treaty_ref(_celex),
    ))

# Just the instrument name at the head of a string → its candidate + kind, for the
# multi-article-list pass (which resolves the instrument that closes "Articles 4 and
# 6 of the Charter" itself, since only the list's last article — if any — reaches the
# grammar). Treaties first (most specific), then named acronyms/full names, then the
# numeric "Regulation/Directive X/Y" form.
_TREATY_HEAD = [(re.compile(rf"^(?:{names})\b", re.IGNORECASE), celex)
                for names, celex in _EU_TREATIES]


def instrument_at(text: str) -> tuple[str | None, str | None]:
    """(candidate, kind) for an EU instrument named at the START of ``text``."""
    for rx, celex in _TREATY_HEAD:
        if rx.match(text):
            return celex, "treaty"
    m = re.match(rf"(?:the\s+)?(?P<name>{_EU_FULL_NAMES})\b", text, re.IGNORECASE)
    if m:
        return _name_to_celex(m.group("name")), "regulation"
    m = re.match(rf"(?P<name>{_EU_ACRONYMS})\b", text)
    if m:
        return _name_to_celex(m.group("name")), "regulation"
    m = re.match(r"(?:(?:Council|Commission|European\s+Parliament\s+and\s+(?:of\s+the\s+)?Council)\s+)?(?:(?:Implementing|Delegated)\s+)?(?P<kind>(?:Framework\s+)?(?:Regulation|Directive|Decision))\s*(?:\((?:EU|EC|EEC)\)\s*)?"
                 r"(?:No\.?\s*)?(?P<a>\d{1,4})/(?P<b>\d{1,4})(?:/(?:EU|EC|EEC|JHA|CFSP|PESC|Euratom))?\b", text, re.IGNORECASE)
    if m:
        return _eu_celex(m.group("kind"), m.group("a"), m.group("b")), m.group("kind").lower()
    return None, None

# "Article 17 GDPR" / "Art. 22 of the GDPR" / "Article 6 of the DMA" / "Digital
# Services Act". Acronym form (uppercase) and spelled-out form (any case).
# Acronyms that are also ordinary words or company-name fragments, and so need the
# citation-shaped context the real usage always has: an Article pinpoint, or an
# immediately preceding definite article. "LED" is English prose in ALL-CAPS
# Commonwealth headnotes ("EVIDENCE LED AT TRIAL") — a bug that once made the Law
# Enforcement Directive the corpus's top EU authority, cited by 1902 cases. AVG,
# DSGVO and RGPD are the Dutch, German and French names for the GDPR, and are only
# ever written that way in those languages; a bare "AVG" in an Ontario judgment is a
# corporate name ("ASU AVG"), not the GDPR. The determiners therefore span the
# languages the acronym actually appears in, so "de AVG" and "der DSGVO" still link.
_NEEDS_DETERMINER = {"LED", "AVG", "DSGVO", "RGPD", "DSA"}
_DETERMINER_RE = re.compile(
    r"(?i)\b(?:the|of|de|het|der|die|das|dem|den|des|la|le|les|du|del|el|il)\s+$")


#: A BARE acronym followed by a capitalised word is somebody's name, not a citation:
#: "Syndicat professionnel Data et Marketing France (DMA France)" — a party defining
#: its own abbreviation — was linked to the Digital Markets Act. A real citation
#: continues into prose, a pinpoint, or punctuation, never into another proper noun.
#: Unit words are excepted because "DMA Article 6" is a (rarer) citation form, and the
#: guard is skipped entirely where a pinpoint already proves the reference.
_ACRONYM_NAME_TAIL_RE = re.compile(
    r"^\s+(?!Article|Articles|Art|Recital|Recitals|Chapter|Annex|Section|Regulation"
    r"|Directive|Act\b)[A-Z][A-Za-zÀ-ÿ'’-]+")


def _eu_acronym(m: "re.Match[str]") -> Normalised:
    name = m.group("name")
    if name in _NEEDS_DETERMINER and not _eu_prefixed(m):
        pre = m.string[max(0, m.start("name") - 12):m.start("name")]
        if not _DETERMINER_RE.search(pre):
            return None, None, DROP
    if not _eu_prefixed(m) and _ACRONYM_NAME_TAIL_RE.match(
            m.string[m.end("name"):m.end("name") + 32]):
        return None, None, DROP
    if name == "DSA" and not _eu_prefixed(m):
        # UK immigration judgments use DSA for the Duty Solicitor Advice scheme:
        # phrases such as "both the DSA scheme" satisfy the determiner rule above
        # but are still plainly not the Digital Services Act.
        after = m.string[m.end("name"):m.end("name") + 24]
        if re.match(
            r"(?i)^\s+(?:scheme|surgery|session|appointment)\b", after,
        ):
            return None, None, DROP
    return _name_to_celex(name), _eu_pinpoint_of(m), None


#: Words that may stand in front of an instrument's short name without changing WHICH
#: instrument it is: "the EU Data Act", "the Union's Digital Markets Act".
_NAME_PREFIX_OK = {
    "eu", "eu's", "eu’s", "european", "union", "union's", "union’s", "the",
    "new", "draft", "proposed", "said", "this", "that", "its",
}
#: A capitalised word sitting immediately in front of the name, with nothing but a single
#: space between them — no punctuation, so a sentence boundary does not count.
_NAME_PREFIX_RE = re.compile(r"([A-Za-zÀ-ÿ'’-]+) $")


def _initials(name: str) -> str:
    return "".join(w[0] for w in re.findall(r"[A-Za-zÀ-ÿ]+", name)).upper()


def _eu_full_name(m: "re.Match[str]") -> Normalised:
    """An instrument's spelled-out short name — unless it is the TAIL OF A LONGER NAME.

    "Data Act" is a proper suffix of the Personal Data Act, the Patient Data Act and the
    Police Data Act, which Nordic and Icelandic data-protection decisions name on almost
    every page; 26% of the whole Data Act citer graph was those, and once one of them
    landed the carry-forward pass re-pointed every bare "Article 32" and "Article 83" in
    the decision from the GDPR onto the Data Act as well. Only 36% of that damage was
    visible to the anachronism probe — the rest sits in documents decided after the Data
    Act was adopted, where no date can contradict it.

    A capitalised word in front of the name is the signal, with two exceptions: the
    qualifiers that leave identity alone ("the EU Data Act"), and the instrument's own
    acronym glossing it in a heading or a defined-terms line ("GDPR General Data
    Protection Regulation", "DSA Digital Services Act").
    """
    name = m.group("name")
    # Only for a BARE name. Where the optional pinpoint group matched, the words in front
    # of the name are its own pinpoint — "Annex XII AI Act" would otherwise be read as a
    # longer name beginning "XII". And a pinpoint cannot hide the real thing this guards
    # against: in "section 32 of the Personal Data Act" the pinpoint has nowhere to
    # attach (the map holds "data act", not "personal data act"), so the engine matches
    # the bare name with "Personal" still sitting in front of it, and the guard fires.
    before = (_NAME_PREFIX_RE.search(
        m.string[max(0, m.start("name") - 40):m.start("name")])
        if m.start() == m.start("name") else None)
    if before:
        word = before.group(1)
        if (word[:1].isupper() and word.lower() not in _NAME_PREFIX_OK
                and word.upper() != _initials(name)):
            return None, None, DROP
    return _name_to_celex(name), _eu_pinpoint_of(m), None


register(Grammar(
    "eu_named", "regulation",
    # Case-sensitive so the acronym (GDPR/DMA/DSA/LED) stays uppercase-only, with
    # the pinpoint prefix case-insensitive. The leading \b is load-bearing:
    # without it "APPEALED"/"RULED"/"MISLED" match their final LED.
    re.compile(rf"(?i:{_EU_PINPOINT})\b(?P<name>{_EU_ACRONYMS})\b"),
    _eu_acronym,
))
register(Grammar(
    "eu_named_full", "regulation",
    # The leading \b matters as much here as in the acronym grammar above, and for
    # longer: _EU_PINPOINT is entirely optional, so without it a name could match from
    # the middle of a word. "nis 2" is a name in the map, and Dutch and German judgments
    # are full of "vonnis 2", "tussenvonnis 2", "Verfahrenshindernis 2",
    # "Wetsgeschiedenis 2" and "Ergebnis 2. Stufe" — 48% of every NIS 2 Directive
    # citation in the corpus was one of those. "FSAI Act"/"FTAI Act" gave the AI Act the
    # same treatment, and "CDSM Directive" matched the "DSM Directive" inside itself.
    re.compile(rf"{_EU_PINPOINT}\b(?P<name>{_EU_FULL_NAMES})\b", re.IGNORECASE),
    _eu_full_name,
))

# ── UK GDPR (the assimilated / "retained" EU GDPR) ───────────────────────────
# "Article 20 of the UK GDPR" is the DOMESTIC, UK-amendable version — NOT the EU
# original: it lives on legislation.gov.uk at ``eur/2016/679`` (fetched via
# uk-legislation, giving the amended UK text), kept distinct from CELEX 32016R0679.
# Registered so it beats the plain GDPR grammar, which would otherwise map "UK GDPR"
# to the EU instrument and drop the article. "UK Data Protection Regulation" too.
UK_GDPR_ID = "european/regulation/2016/0679"
register(Grammar(
    "uk_gdpr", "regulation",
    re.compile(
        r"(?:Art(?:icle|\.)?\s*(?P<art>\d+[a-z]?(?:\(\d+[a-z]?\))*)\s+(?:of\s+)?(?:the\s+)?)?"
        r"(?:UK|United\s+Kingdom)\s+(?:GDPR|(?:General\s+)?Data\s+Protection\s+Regulation)\b",
        re.IGNORECASE,
    ),
    lambda m: (UK_GDPR_ID, f"Article {m.group('art')}" if m.group("art") else None, "regulation"),
))

# ── recitals (EU instruments have them; UK Acts don't) ───────────────────────
# Recitals are cited constantly in guidance and cases, in many shapes: "Recital 47",
# "recital (47)", "Recitals 26 and 27", "recital 1 to 5", "recital 65 of Regulation
# (EU) 2016/679", "Recital 47 of the GDPR", "recital (26) of the UK GDPR". They pin
# to the SAME instrument node as an article, only the anchor differs ("Recital 47").
# A bare "recital 47" (no instrument) is handled by the carry-forward pass, like a
# bare article.
_RECITAL = (r"[Rr]ecitals?\s*\(?(?P<rec>\d+\s*"
            r"(?:(?:to|and|,|&|" + _DASH + r")\s*\d+\s*)*)\)?")


def _recital_pin(rec: str) -> str:
    """Normalise a recital number expression into a pinpoint anchor: "Recital 47", or
    "Recitals 26 and 27" / "Recitals 1 to 5" when it's a list/range."""
    rec = re.sub(r"\s+", " ", rec).strip().rstrip(",")
    plural = bool(re.search(r"(?:to|and|,|&|" + _DASH + r")", rec))
    return f"Recital{'s' if plural else ''} {rec}"


# "recital 65 of Regulation (EU) 2016/679" / "Recitals 1 to 5 of Directive 2002/58/EC".
register(Grammar(
    "recital_eu_numeric", "regulation",
    re.compile(
        _RECITAL + r"\s+(?:of\s+)?(?:the\s+)?"
        r"(?:(?:Council|Commission|European\s+Parliament\s+and\s+(?:of\s+the\s+)?Council)\s+)?(?:(?:Implementing|Delegated)\s+)?(?P<kind>(?:Framework\s+)?(?:Regulation|Directive|Decision))\s*(?:\((?:EU|EC|EEC)\)\s*)?"
        r"(?:No\.?\s*)?(?P<a>\d{1,4})/(?P<b>\d{1,4})(?:/(?:EU|EC|EEC|JHA|CFSP|PESC|Euratom))?\b",
        re.IGNORECASE,
    ),
    lambda m: (_eu_celex(m.group("kind"), m.group("a"), m.group("b")),
               _recital_pin(m.group("rec")), m.group("kind").lower()),
))

# "recital (26) of the UK GDPR" → the assimilated UK instrument (before plain GDPR).
register(Grammar(
    "recital_uk_gdpr", "regulation",
    re.compile(_RECITAL + r"\s+(?:of\s+)?(?:the\s+)?(?:UK|United\s+Kingdom)\s+GDPR\b", re.IGNORECASE),
    lambda m: (UK_GDPR_ID, _recital_pin(m.group("rec")), "regulation"),
))

# "Recital 47 of the GDPR" / "recital (26) GDPR" / "Recital 11 of the DMA".
register(Grammar(
    "recital_eu_named", "regulation",
    re.compile(
        _RECITAL
        + rf"\s+(?:of\s+(?:the\s+)?)?"
          rf"(?:(?:preamble|recitals?)\s+(?:to|of)\s+(?:the\s+)?)?"
          rf"(?P<name>{_EU_ACRONYMS})\b"
    ),
    lambda m: (_name_to_celex(m.group("name")), _recital_pin(m.group("rec")), None),
))
register(Grammar(
    "recital_eu_named_full", "regulation",
    re.compile(_RECITAL + rf"\s+(?:of\s+)?(?:the\s+)?(?P<name>{_EU_FULL_NAMES})\b", re.IGNORECASE),
    lambda m: (_name_to_celex(m.group("name")), _recital_pin(m.group("rec")), None),
))

# legislation.gov.uk URI, with optional /section/N pinpoint.
# ── Civil Procedure Rules and Practice Directions ────────────────────────────
# The current consolidation is not provision-addressable on legislation.gov.uk.
# The Ministry of Justice adapter holds one record per Part/PD and aliases every
# printed rule number (uk/cpr/rule/3.9 -> uk/cpr/part/3).  Grammar candidates use
# those addresses so resolution lands on the current consolidated text, while the
# pinpoint preserves the full sub-rule.
_CPR_NAME = r"(?:CPR|Civil\s+Procedure\s+Rules(?:\s+1998)?)"
_CPR_RULE = r"\d+[A-Z]?\.\d+[A-Z]?(?:\([A-Za-z0-9]+\))*"
_CPR_PART = r"\d+[A-Z]?"
_CPR_PD = r"\d+[A-Z]+(?:\d+)?"
_CPR_PARA = r"\d+(?:\.\d+)*(?:\([A-Za-z0-9]+\))*"


def _cpr_code(value: str) -> str:
    m = re.fullmatch(r"0*(\d+)([A-Za-z]*)(\d*)", value.strip())
    if not m:
        return value.casefold()
    return f"{int(m.group(1))}{m.group(2).lower()}{m.group(3)}"


def _cpr_rule(m: "re.Match[str]") -> Normalised:
    printed = re.sub(r"\s+", "", m.group("rule"))
    base = printed.split("(", 1)[0].casefold()
    return f"uk/cpr/rule/{base}", f"rule {printed}", "regulation"


def _cpr_part(m: "re.Match[str]") -> Normalised:
    code = _cpr_code(m.group("part"))
    return f"uk/cpr/part/{code}", f"Part {code.upper()}", "regulation"


def _cpr_pd(m: "re.Match[str]") -> Normalised:
    code = _cpr_code(m.group("pd"))
    para = m.groupdict().get("para") or m.groupdict().get("para_br")
    return f"uk/cpr/pd/{code}", f"paragraph {para}" if para else None, "guidance"


# "CPR 3.9(1)(a)", "CPR r. 3.9", "Civil Procedure Rules 1998, rule 3.9".
register(Grammar(
    "uk_cpr_rule_prefix", "regulation",
    re.compile(
        rf"\b{_CPR_NAME}\s*,?\s*(?:(?:r(?:ule)?s?)\.?\s*)?"
        rf"(?P<rule>{_CPR_RULE})(?![A-Za-z0-9(])",
        re.IGNORECASE,
    ),
    _cpr_rule,
))

# "rule 3.9 of the CPR" / "r. 3.9 under the Civil Procedure Rules".
register(Grammar(
    "uk_cpr_rule_suffix", "regulation",
    re.compile(
        rf"\b(?:r(?:ule)?s?)\.?\s*(?P<rule>{_CPR_RULE})"
        rf"\s+(?:of|under)\s+(?:the\s+)?{_CPR_NAME}\b",
        re.IGNORECASE,
    ),
    _cpr_rule,
))

# "CPR Part 36", "Pt 52 of the CPR".
register(Grammar(
    "uk_cpr_part_prefix", "regulation",
    re.compile(rf"\b{_CPR_NAME}\s*,?\s*(?:Part|Pt\.?)\s*(?P<part>{_CPR_PART})\b",
               re.IGNORECASE),
    _cpr_part,
))
register(Grammar(
    "uk_cpr_part_suffix", "regulation",
    re.compile(
        rf"\b(?:Part|Pt\.?)\s*(?P<part>{_CPR_PART})"
        rf"\s+(?:of|under)\s+(?:the\s+)?{_CPR_NAME}\b",
        re.IGNORECASE,
    ),
    _cpr_part,
))

# "Practice Direction 3D para 5.2", "CPR PD51U, paragraph 2.1",
# "paragraph 18.1 of PD 32".  Numeric-only PDs (PD 32) are valid, but a decimal
# cannot be a PD code, which keeps "Practice Direction 5.5" from being mistaken
# for a document identity.
register(Grammar(
    "uk_cpr_practice_direction", "guidance",
    re.compile(
        rf"\b(?:CPR\s+)?(?:Practice\s+Direction|PD)\s*"
        rf"(?P<pd>{_CPR_PD}|\d+)"
        rf"(?:\s*,?\s*(?:para(?:graph)?|§)\.?\s*(?P<para>{_CPR_PARA}))?\b",
        re.IGNORECASE,
    ),
    _cpr_pd,
))
register(Grammar(
    "uk_cpr_practice_direction_suffix", "guidance",
    re.compile(
        rf"(?:\b(?:para(?:graph)?|§)\.?\s*(?P<para>{_CPR_PARA})"
        rf"|\[(?P<para_br>{_CPR_PARA})\])"
        rf"\s*(?:(?:of|under)\s+(?:the\s+)?|,\s*)(?:CPR\s+)?"
        rf"(?:Practice\s+Direction|PD)\s*(?P<pd>{_CPR_PD}|\d+)\b",
        re.IGNORECASE,
    ),
    _cpr_pd,
))
register(Grammar(
    "uk_cpr_practice_direction_welsh", "guidance",
    re.compile(
        rf"\bCyfarwyddyd\s+Ymarfer\s*(?P<pd>{_CPR_PD}|\d+)"
        rf"(?:\s*,?\s*paragraff\s*(?P<para>{_CPR_PARA}))?\b",
        re.IGNORECASE,
    ),
    lambda m: (
        f"uk/cpr/pd/{_cpr_code(m.group('pd'))}/cy",
        f"paragraff {m.group('para')}" if m.group("para") else None,
        "guidance",
    ),
))

# The most frequently cited named, non-numbered direction has no PD code.
register(Grammar(
    "uk_cpr_pre_action_direction", "guidance",
    re.compile(
        r"\bPractice\s+Direction\s*(?:\(|[-–—:]?\s*)"
        r"(?:on\s+)?Pre-Action\s+Conduct(?:\s+and\s+Protocols)?\)?",
        re.IGNORECASE,
    ),
    lambda m: ("uk/cpr/pd/pre-action-conduct-and-protocols", None, "guidance"),
))
register(Grammar(
    "uk_cpr_insolvency_direction", "guidance",
    re.compile(
        r"\b(?:Practice\s+Direction\s*[:–—-]\s*Insolvency\s+Proceedings"
        r"|Insolvency\s+Practice\s+Direction)\b",
        re.IGNORECASE,
    ),
    lambda m: ("uk/cpr/pd/insolvency-proceedings", None, "guidance"),
))

# A bare full title is useful and unambiguous.  Bare "CPR" is deliberately not a
# grammar: it is also a Canadian law-report abbreviation and would pollute non-UK
# material.  Once a judgment defines "(CPR)", Raglex's shorthand pass can still
# link later uses in that document.
register(Grammar(
    "uk_cpr_instrument", "regulation",
    re.compile(r"\bCivil\s+Procedure\s+Rules(?:\s+1998)?\b", re.IGNORECASE),
    lambda m: ("uk/cpr", None, "regulation"),
))


# legislation.gov.uk URI, with optional /section/N pinpoint.
register(Grammar(
    "uk_legislation_uri", "act",
    re.compile(r"legislation\.gov\.uk/(?:id/)?(?P<path>[a-z]{2,6}/\d{4}/\d+)(?:/section/(?P<sec>\d+[a-z]?))?", re.IGNORECASE),
    lambda m: (m.group("path").lower(), f"s. {m.group('sec')}" if m.group("sec") else None, None),
))

# "section 14 of the Freedom of Information Act 2000" / "FOIA s.14".
_ACT_NAMES = "|".join(re.escape(k) for k in sorted(_UK_ACT_TO_ID, key=len, reverse=True))
register(Grammar(
    "uk_act_section", "act",
    # the section number may carry a subsection/paragraph tail — "166(2)", "55A",
    # "33(1)(a)" — all of which belong in the pinpoint.
    re.compile(
        # \b after the name group so an abbreviation like "FOIA" doesn't match inside
        # a longer word ("FOIAs", "FOIABILITY").
        rf"(?:s(?:ection|\.)?\s*(?P<sec>\d+[a-z]?(?:\(\d+[a-z]?\))*)\s+of\s+(?:the\s+)?)?(?P<name>{_ACT_NAMES})\b"
        rf"(?:\s+s(?:ection|\.)?\s*(?P<sec2>\d+[a-z]?(?:\(\d+[a-z]?\))*))?",
        re.IGNORECASE,
    ),
    lambda m: (
        _UK_ACT_TO_ID.get(m.group("name").lower()),
        (lambda s: f"s. {s}" if s else None)(m.group("sec") or m.group("sec2")),
        None,
    ),
))


# "regulation 6 of the Privacy and Electronic Communications (EC Directive) Regulations
# 2003", "reg 6 PECR", "PECR", "PECR reg 6". The pinpoint may lead or trail, as it does
# for Acts, and carries any sub-paragraph tail ("21(1)(b)").
def _resolve_named_si(m: "re.Match[str]") -> Normalised:
    number = m.group("reg") or m.group("reg2")
    return (
        _UK_SI_TO_ID.get(re.sub(r"\s+", " ", m.group("name")).strip().lower()),
        f"reg. {re.sub(r'\s+', '', number)}" if number else None,
        "regulation",
    )


def _si_pattern(names: str) -> str:
    # "of" is optional: "reg 6 PECR" is as ordinary a form as "reg 6 of PECR".
    return (
        r"(?:reg(?:ulation|\.)?\s*(?P<reg>\d+[A-Za-z]?(?:\([0-9A-Za-z]+\))*)"
        r"\s+(?:of\s+)?(?:the\s+)?)?"
        rf"(?P<name>{names})\b"
        # The series number is routinely restated right after the name — "the X
        # Regulations 2003, SI 2003/2426". That is ONE reference, so swallow it here
        # rather than leaving a second grammar to match it as a separate citation.
        r"(?:\s*,?\s*\(?S\.?\s?I\.?\s*(?:No\.?\s*)?(?:(?:19|20)\d{2}\s*/\s*)?\d{1,5}\)?)?"
        r"(?:\s*,?\s*reg(?:ulation|\.)?\s*(?P<reg2>\d+[A-Za-z]?(?:\([0-9A-Za-z]+\))*))?"
    )


# Two registrations, because the case rules differ: the spelled-out name is matched in
# any case, the bare acronym only in upper — so "pecr" in a filename or an identifier
# can never mint an edge, while "the Privacy and Electronic Communications Regulations"
# resolves however a judgment happens to capitalise it.
register(Grammar(
    "uk_si_short_name", "regulation",
    re.compile(_si_pattern(_UK_SI_FULL_NAMES), re.IGNORECASE),
    _resolve_named_si,
))
register(Grammar(
    "uk_si_acronym", "regulation",
    re.compile(_si_pattern(_UK_SI_ACRONYMS)),
    _resolve_named_si,
))


# Generic "<Title> Act <year>" (with optional "section N of …" pinpoint), resolved via
# the vendored legislation.gov.uk title gazetteer (statute_gazetteer) — so we recognise
# the *thousands* of statutes a corpus cites by name, not just the curated handful above.
# Precision comes from confirmation: the shape is loose, but we only mint a candidate when
# the gazetteer (or the curated map) actually has that title+year; otherwise it stays a
# name-only "maybe" the snowball can surface. Year is mandatory (exact-match resolution).
def _resolve_named_statute(m: "re.Match[str]") -> Normalised:
    from .statute_gazetteer import resolve as _gz

    title, year = m.group("title").strip(), m.group("year")
    cid = _UK_ACT_TO_ID.get(f"{title} {year}".lower()) or _gz(title, year)
    sec = re.sub(r"\s+", "", m.groupdict().get("sec") or "") or None
    part = re.sub(r"\s+", "", m.groupdict().get("part") or "") or None
    pinpoint = f"s. {sec}" if sec else f"Part {part}" if part else None
    return cid, pinpoint, "act"


register(Grammar(
    "uk_statute_named", "act",
    # Many Act short titles have internal commas — "Local Government, Economic Development
    # and Construction Act 2009", "Housing Grants, Construction and Regeneration Act 1996",
    # "Police, Crime, Sentencing and Courts Act 2022" — so a comma is allowed between title
    # tokens (``,?\s+``), or the first clause is lost. Over-capture is harmless: a candidate
    # is only minted when the gazetteer confirms the exact title+year.
    # The token run is BOUNDED ({0,11}): an unbounded ``*?`` here meant every capitalised
    # word in the text started a scan that could chew through an arbitrarily long run of
    # capitalised tokens hunting for an "Act <year>" that never comes — a tabular annexure
    # of names froze a rescan for hours (fca/2016/1034, 2026-07). No real short title has
    # more than ~8 tokens, so the bound only cuts the pathological scans.
    re.compile(
        # The pinpoint prefix is case-INSENSITIVE; the title that follows is not, and
        # cannot be (the title group is anchored on [A-Z]), which is why it is scoped
        # with (?i:…) rather than a flag on the whole pattern. A capitalised "Section"
        # opens a sentence constantly, and is the house style in Irish judgments and
        # DPC decisions — "Section 113 of the Data Protection Act, 2018". Matching only
        # the lowercase spelling did not lose the citation, it silently lost the
        # PINPOINT, so the Act was cited and no provision of it ever was.
        r"(?i:(?:(?:s(?:ection|\.)?\s*(?P<sec>\d+[A-Za-z]?(?:\s*\(\s*[A-Za-z0-9]+\s*\))*)"
        r"|Part\s+(?P<part>[IVXLC]+[A-Za-z]?|\d+[A-Za-z]?))\s+of\s+)?"
        r"(?:the\s+)?)"
        r"(?P<title>[A-Z][A-Za-z0-9'’.\-]*"
        r"(?:,?\s+(?:and|of|for|to|in|on|the|No\.?|[A-Z][A-Za-z0-9'’.\-]*|\([^()]{1,60}\))){0,11}?"
        # A comma before the YEAR as well as between title tokens. Irish drafting puts
        # one there as a matter of course — "the Data Protection Act, 2018", "An Garda
        # Síochána Act, 2005" — and without it the whole citation was invisible: not the
        # wrong Act, no Act at all, so "Section 113 of the Data Protection Act, 2018" in
        # the Meta judgments lost its pinpoint and survived only as a bare name-only
        # mention of "the Data Protection Act".
        r"\s+(?:Act|Measure)),?\s+(?P<year>(?:1[6-9]|20)\d{2})\b"
    ),
    _resolve_named_statute,
))

# Law Commission glossaries and government guidance often give a statutory
# instrument's full title followed by the printed series form rather than a URL:
# ``General Product Safety Regulations 2005, SI No 1803``.  The series number is
# the authoritative legislation.gov.uk identity, so this resolves directly.
def _uk_si_named(m: "re.Match[str]") -> Normalised:
    year = m.group("series_year") or m.group("title_year")
    num = m.group("num_no") or m.group("num_series") or m.group("num_plain")
    return (
        f"uksi/{year}/{int(num)}",
        None,
        "regulation",
    )


register(Grammar(
    "uk_si_named", "regulation",
    re.compile(
        r"(?P<title>[A-Z][A-Za-z0-9'’().,\-]*"
        r"(?:\s+(?:and|of|for|to|in|on|the|from|by|with|without|against|"
        r"No\.?|[A-Z][A-Za-z0-9'’().,\-]*)){0,14}?"
        r"\s+(?:Regulations?|Rules|Order))"
        r"(?:\s+(?P<title_year>(?:19|20)\d{2}))?"
        r"(?:\s*\((?P<abbr>[A-Za-z][A-Za-z0-9.]{1,14})\))?"
        r"\s*,?\s*\(?S\.?\s*I\.?\s*"
        r"(?:"
        r"No\.?\s*(?P<num_no>\d{1,5})"
        r"|(?P<series_year>(?:19|20)\d{2})\s*"
        r"(?:/|No\.?\s*)(?P<num_series>\d{1,5})"
        r"|(?P<num_plain>\d{1,5})"
        r")\)?\b"
    ),
    _uk_si_named,
))


# The bare series form, with no short title in front of it: ``SI 2003/2426``,
# ``S.I. 2003 No. 2426``. Inside a sentence the named grammar above already caught it,
# so a lookup of the SAME citation on its own answered "not held, not routable" for an
# instrument the corpus had all along — the front door said no about PECR while the
# document sat in the catalogue. The pattern is deliberately anchored on the year/number
# pair, so it cannot fire on a stray "SI" (Système international, a party's initials).
def _uk_si_bare(m: "re.Match[str]") -> Normalised:
    return f"uksi/{m.group('year')}/{int(m.group('num'))}", None, "regulation"


register(Grammar(
    "uk_si_bare", "regulation",
    re.compile(
        r"\bS\.?\s?I\.?\s*"
        r"(?P<year>(?:19|20)\d{2})\s*(?:/|No\.?\s*)\s*(?P<num>\d{1,5})\b"
    ),
    _uk_si_bare,
))


# Commonwealth citation forms that break the shapes above — India's colon-delimited
# neutral citation and AIR, Canada's CanLII slot, the South African SA-report shape,
# Nigeria's NWLR part format, Kenya's eKLR database id, and Hong Kong registry case
# numbers. Imported last so its (longer, more specific) patterns are registered
# -- German-language EU and Strasbourg citation -------------------------------
# A German judgment cites an EU instrument in German — "Verordnung (EU) 2016/679",
# "Richtlinie 2002/58/EG", "Art. 15 Abs. 1 der Richtlinie (EU) 2018/1972". The numeric
# grammar above is English-only ("Regulation"/"Directive"/"Decision"), so every one of
# those references was invisible: a German court's EU-law reasoning reached the corpus
# only where it happened to use an acronym the German gazetteer lists. This is the same
# grammar in German, sharing ``_eu_celex`` so a German and an English citation of one
# instrument mint one CELEX.
#
# ``Beschluss`` and ``Entscheidung`` are BOTH the German for "Decision" (the Lisbon
# renaming), and ``Durchführungs-``/``Delegierte`` are the implementing/delegated
# qualifiers, which do not change the descriptor.
_DE_KIND = {
    "verordnung": "regulation", "richtlinie": "directive",
    "beschluss": "decision", "entscheidung": "decision",
    "rahmenbeschluss": "framework decision",
}
_DE_KIND_RE = "|".join(sorted(_DE_KIND, key=len, reverse=True))
#: The German pinpoint that may precede the instrument: "Art. 15 Abs. 1 lit. f der …".
#: Only the article and its paragraph/point become the anchor — the same Formex
#: vocabulary ``german._eu_pinpoint`` produces, so the two routes agree on the anchor a
#: citation carries.
_DE_EU_PINPOINT = (
    r"(?:Art(?:ikel|\.)?\s*(?P<dart>\d+[a-z]?)"
    r"(?:\s*Abs(?:atz|\.)?\s*(?P<dabs>\d+[a-z]?))?"
    r"(?:\s*(?:Unter)?Abs(?:atz|\.)?\s*\d+[a-z]?)?"
    r"(?:\s*S(?:atz|\.)?\s*\d+)?"
    r"(?:\s*(?:lit(?:t(?:era)?)?\.?|Buchst(?:abe)?\.?)\s*(?P<dlit>[a-z])\b)?"
    r"(?:\s*(?:Nr\.?|Nummer)\s*(?P<dnr>\d+[a-z]?))?"
    r"\s*,?\s+(?:der|des|dem|zur|zum|in|nach|gemäß|i\.?S\.?d\.?)\s+)?"
)


def _de_eu_pinpoint_of(m: "re.Match[str]") -> str | None:
    g = m.groupdict()
    if not g.get("dart"):
        return None
    out = f"Article {g['dart']}"
    if g.get("dabs"):
        out += f"({g['dabs']})"
    elif g.get("dnr"):
        out += f"({g['dnr']})"
    if g.get("dlit"):
        out += f"({g['dlit'].casefold()})"
    return out


def _de_eu_numeric(m: "re.Match[str]") -> Normalised:
    kind = _DE_KIND.get(m.group("dekind").casefold())
    if not kind:
        return None, None, DROP
    return (_eu_celex(kind, m.group("da"), m.group("db")),
            _de_eu_pinpoint_of(m), kind)


register(Grammar(
    "eu_instrument_numeric_de", "regulation",
    re.compile(
        _DE_EU_PINPOINT
        + r"(?:(?:Delegierte[nrs]?|Durchführungs)[- ]?)?"
        r"(?P<dekind>" + _DE_KIND_RE + r")\s*"
        r"(?:\((?:EU|EG|EWG|Euratom)\)\s*)?"
        r"(?:Nr\.?\s*)?(?P<da>\d{1,4})/(?P<db>\d{1,4})"
        r"(?:/(?:EU|EG|EWG|JI|GASP|Euratom))?\b",
        re.IGNORECASE,
    ),
    _de_eu_numeric,
))

# The Strasbourg court as a German judgment cites it: "EGMR, Urteil vom 4.12.2008,
# Nr. 30562/04" / "Beschwerde-Nr. 30562/04". The application number IS the identifier a
# held ECtHR judgment is aliased by (see pipeline ``_mint_aliases``), so this resolves
# straight onto the case. The "EGMR"/"Beschwerde" cue is required: a bare "30562/04" in
# German text is far more often an Aktenzeichen or a file reference.
register(Grammar(
    "echr_appno_de", "case",
    re.compile(
        r"(?:EGMR|Europäischer\s+Gerichtshof\s+für\s+Menschenrechte|Beschwerde)"
        r"[^;.\n]{0,120}?"
        r"(?:Beschwerde[- ]?)?(?:Nr\.?|Nummer|Individualbeschwerde)\s*"
        r"(?P<appno>\d{1,5}/\d{2})\b",
        re.IGNORECASE,
    ),
    lambda m: (m.group("appno"), None, "case"),
))

# A CJEU case as a German judgment cites it: "EuGH, Urteil vom 16.7.2020 – C-311/18".
# The bare "C-311/18" is already matched by ``cjeu_case_number``; this exists for the
# ``Rs.``/``verb. Rs.`` (Rechtssache / verbundene Rechtssachen) forms, where the case
# number is preceded by vocabulary the English grammar does not know, and for the
# ``Slg.``-era spellings.
register(Grammar(
    "cjeu_case_de", "case",
    re.compile(
        r"(?:verb(?:\.|undene)?\s+)?Rs\.?\s*"
        r"(?P<letter>[CT])[-‐‑‒–—―−]?(?P<num>\d{1,4})/(?P<yy>\d{2})\b",
        re.IGNORECASE,
    ),
    lambda m: (_cjeu_case_celex_parts(m.group("letter"), m.group("num"), m.group("yy")),
               None, "case"),
))


def _cjeu_case_celex_parts(letter: str, num: str, yy: str) -> str | None:
    """``C-311/18`` → ``62018CJ0311`` — the same construction ``_cjeu_case_celex`` does,
    reached from the German ``Rs.`` form's own groups."""
    year = ("19" if int(yy) >= 50 else "20") + f"{int(yy):02d}"
    court = "CJ" if letter.upper() == "C" else "TJ"
    return f"6{year}{court}{int(num):04d}"


# alongside the generic ones; the extractor's longest-match dedupe does the rest.
from . import commonwealth as _commonwealth  # noqa: E402,F401  (registers on import)

# Imported last so the French module can reuse the registry primitives above.
from . import french as _french  # noqa: E402,F401  (registers on import)
