"""Record where each held EU act was published in the Official Journal.

A one-off backfill: nothing published since 1 October 2023 has a page. Offline evidence
comes first (the act's own stored file, then every held act, judgment and opinion that
cites it), and CELLAR is asked only about acts whose own file does not say. CELLAR's
SPARQL endpoint takes no key and has no daily quota, unlike the EUR-Lex web service.

Re-running is safe: every pass re-derives its evidence and writes only what changed. It
keeps no checkpoint, because the citation votes for one act are spread across the whole
corpus and half a count is not evidence.
"""
from __future__ import annotations

import json
import logging
import re
import zipfile
from collections import Counter, defaultdict
from pathlib import Path

from .citations.biblatex import journal_reference
from .citations.oj_reference import META_KEY, decide, from_cellar, from_masthead, mine_citations
from .core.errors import FetchError

log = logging.getLogger(__name__)

_ACT = re.compile(r"^[1-4]\d{4}[A-Z]")
_CITABLE = re.compile(r"^3\d{4}[A-Z]")
_CONSOLIDATED = re.compile(r"^0(\d{4}[A-Z]+\d+)-\d{8}$")
_BATCH = 500
#: CELLAR's gateway answers 403 to a query body of about 10 KB, which reads as a block.
#: A hundred CELEXes with the datatype abbreviated is under 3 KB.
_CELLAR_BATCH = 100
_SPARQL = "https://publications.europa.eu/webapi/rdf/sparql"
_PREFIXES = ("PREFIX c: <http://publications.europa.eu/ontology/cdm#> "
             "PREFIX x: <http://www.w3.org/2001/XMLSchema#> ")
# Two queries, not one: joined, they took 29 seconds per hundred acts; apart, half a second.
_ID_PATTERN = ('?w c:work_id_document ?v FILTER(STRSTARTS(STR(?v), "oj:")) '
               "OPTIONAL { ?w c:official-journal-act_date_publication ?d }")
_PAGE_PATTERN = (
    "?e c:expression_belongs_to_work ?w ; c:expression_uses_language "
    "<http://publications.europa.eu/resource/authority/language/ENG> . "
    "?m c:manifestation_manifests_expression ?e ; "
    "c:manifestation_official-journal_part_page_first ?v")


def _ask(client, celexes: list[str], pattern: str) -> list[dict]:
    values = " ".join(f'"{c}"^^x:string' for c in celexes)
    response = client.request(
        "POST", _SPARQL, headers={"Accept": "application/sparql-results+json"},
        data={"query": f"{_PREFIXES}SELECT DISTINCT ?c ?v ?d WHERE {{ VALUES ?c {{ {values} }} "
                       f"?w c:resource_legal_id_celex ?c . {pattern} }}"})
    return [{k: v["value"] for k, v in row.items()}
            for row in response.json()["results"]["bindings"]]


def cellar_references(client, celexes: list[str]) -> dict[str, dict]:
    """Publication references for up to a hundred acts, where CELLAR gives exactly one."""
    pages: dict[str, set] = defaultdict(set)
    for row in _ask(client, celexes, _PAGE_PATTERN):
        pages[row["c"]].add(row["v"])
    refs: dict[str, dict[tuple, dict]] = defaultdict(dict)
    for row in _ask(client, celexes, _ID_PATTERN):
        first = pages.get(row["c"], set())
        if len(first) > 1:
            continue
        ref = from_cellar(row["v"], next(iter(first), None), row.get("d"))
        if ref:
            refs[row["c"]][tuple(sorted(ref.items()))] = ref
    return {celex: next(iter(found.values())) for celex, found in refs.items() if len(found) == 1}


def _masthead(raw_path: str | None) -> dict | None:
    if not raw_path or not raw_path.endswith((".html", ".zip")):
        return None
    try:
        return from_masthead(journal_reference(Path(raw_path).read_bytes()))
    except (OSError, ValueError, zipfile.BadZipFile):
        return None


def run_oj_reference_backfill(facade, params: dict, on_progress=None, cancel_check=None) -> dict:
    """``offline=True`` skips CELLAR altogether."""
    progress = on_progress or (lambda **_: None)
    cancelled = cancel_check or (lambda: False)
    out = {"acts": 0, "from_masthead": 0, "asked_cellar": 0, "from_cellar": 0,
           "from_citations_only": 0, "contested": 0, "unconfirmed": 0, "no_evidence": 0,
           "cellar_failures": 0, "written": 0, "cancelled": False}

    with facade._open() as (cat, _rs, texts):
        def fetch(sql: str, args=()) -> list:
            return cat.conn.execute(sql, args).fetchall()

        rows = [r for r in fetch(
            "SELECT stable_id, raw_path FROM documents WHERE source = 'eu-legislation' "
            "AND doc_type = 'legislation' ORDER BY stable_id") ]
        acts = [r for r in rows if _ACT.match(r["stable_id"])]
        consolidated: dict[str, list[str]] = defaultdict(list)
        for r in rows:
            m = _CONSOLIDATED.match(r["stable_id"])
            if m:
                consolidated["3" + m[1]].append(r["stable_id"])
        out["acts"] = len(acts)

        mastheads: dict[str, dict] = {}
        for i, r in enumerate(acts):
            if i % _BATCH == 0:
                progress(stage="reading the acts' own mastheads", done=i, total=len(acts),
                         item=r["stable_id"])
                if cancelled():
                    return {**out, "cancelled": True}
            ref = _masthead(r["raw_path"])
            if ref:
                mastheads[r["stable_id"]] = ref

        votes: dict[str, Counter] = defaultdict(Counter)
        citing = fetch(
            "SELECT stable_id, payload_hash FROM documents WHERE has_text = 1 AND "
            "source IN ('eu-legislation', 'eu-cellar') AND "
            "doc_type IN ('legislation', 'judgment', 'opinion', 'decision') ORDER BY stable_id")
        # A dated consolidation repeats its base act's references. Counting each snapshot
        # would give one author dozens of votes.
        citing = [r for r in citing if not _CONSOLIDATED.match(r["stable_id"]) and r["payload_hash"]]
        for i in range(0, len(citing), _BATCH):
            chunk = citing[i:i + _BATCH]
            progress(stage="reading OJ references in citing documents", done=i,
                     total=len(citing), item=chunk[0]["stable_id"])
            if cancelled():
                return {**out, "cancelled": True}
            edges: dict[str, list] = defaultdict(list)
            for e in fetch(
                    "SELECT src_id, dst_id, context_start, context_end FROM relations WHERE "
                    f"src_id IN ({','.join('?' * len(chunk))}) AND dst_id LIKE '3%' "
                    "AND context_end IS NOT NULL", [r["stable_id"] for r in chunk]):
                if _CITABLE.match(e["dst_id"]) and e["dst_id"] != e["src_id"]:
                    edges[e["src_id"]].append((e["context_start"], e["context_end"], e["dst_id"]))
            for r in chunk:
                if r["stable_id"] not in edges:
                    continue
                try:
                    text = texts.get(r["payload_hash"])
                except OSError:
                    continue
                for celex, ref in mine_citations(text or "", edges[r["stable_id"]]):
                    votes[celex][ref] += 1

        def write(ids: list[str], cellar: dict[str, dict]) -> None:
            decided = {}
            for celex in ids:
                masthead, official = mastheads.get(celex), cellar.get(celex)
                ref = decide(masthead=masthead, cellar=official, votes=votes.get(celex))
                if ref is None:
                    out["no_evidence"] += 1
                    continue
                key = (ref.get("status") or ("from_masthead" if masthead else "from_cellar"
                                             if official else "from_citations_only"))
                out[key] += 1
                # A consolidation is cited by its original act's publication.
                for sid in (celex, *consolidated.get(celex, ())):
                    decided[sid] = ref
            targets = list(decided)
            for j in range(0, len(targets), _BATCH):
                part = targets[j:j + _BATCH]
                # Read and write inside one short transaction: a harvest may be running.
                for r in fetch("SELECT stable_id, meta_json FROM documents WHERE stable_id IN "
                               f"({','.join('?' * len(part))})", part):
                    try:
                        meta = json.loads(r["meta_json"] or "{}")
                    except ValueError:
                        continue
                    if meta.get(META_KEY) == decided[r["stable_id"]]:
                        continue
                    meta[META_KEY] = decided[r["stable_id"]]
                    cat.set_document_meta(r["stable_id"], meta, commit=False)
                    out["written"] += 1
                cat.commit()

        ids = [r["stable_id"] for r in acts]
        # An act-by-act masthead gives the number but not the date its citation needs.
        # One whose citations dispute its masthead needs CELLAR to say which is right.
        gaps = [c for c in ids if c not in mastheads or mastheads[c].get("eid")
                or (decide(masthead=mastheads[c], votes=votes.get(c)) or {}).get("status")]
        asked = set(gaps) if not params.get("offline") else set()
        settled = [c for c in ids if c not in asked]
        for i in range(0, len(settled), 2000):
            progress(stage="recording references", done=i, total=len(settled), item=settled[i])
            if cancelled():
                return {**out, "cancelled": True}
            write(settled[i:i + 2000], {})
        if asked:
            from .core.http import RateLimitedClient

            client = RateLimitedClient("eu-legislation", min_interval=0.5)
            for i in range(0, len(gaps), _CELLAR_BATCH):
                chunk = gaps[i:i + _CELLAR_BATCH]
                progress(stage="asking CELLAR about the rest", done=i, total=len(gaps),
                         item=chunk[0])
                if cancelled():
                    out["cancelled"] = True
                    break
                found: dict[str, dict] = {}
                try:
                    found = cellar_references(client, chunk)
                    out["asked_cellar"] += len(chunk)
                except (FetchError, ValueError, KeyError) as exc:
                    # Not the same as "CELLAR has no page": counted, and a re-run asks again.
                    out["cellar_failures"] += 1
                    log.warning("[oj-pages] CELLAR batch at %s failed: %s", chunk[0], exc)
                write(chunk, found)
    facade._invalidate_caches()
    return out
