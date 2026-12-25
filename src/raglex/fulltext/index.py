"""Building the free-text index, and answering a query against it.

Two halves, and the second is where "literal" is actually delivered.

**Building** walks the gated scope, reads each document's stored text and writes a
tsvector. No model, no GPU: measured at roughly 20-30 MB/s of text per core, so the
whole UK+EU slice is about an hour, dominated by reading text rather than by
tokenising it.

**Searching** narrows with the tsvector and then, for a quoted phrase, checks the
literal characters against the document's own text. That second step is what makes a
quotation mean what it says: Postgres stems, so ``"duty of care"`` retrieves
documents reading "duties of care", and only the text itself can tell them apart. It
is affordable because the document store is local — measured at 0.046 ms a document
against 22.57 ms over the NFS mount it used to sit behind, a 495x difference — so
verifying a few hundred candidates costs about as much as the ranking did.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from dataclasses import dataclass, field

from .query import ParsedQuery, Phrase, parse, to_tsquery

log = logging.getLogger(__name__)

# How many documents the tsvector stage may hand to verification. Each costs ~0.05 ms
# to read locally, so a few thousand is still inside a typing-speed budget; beyond
# that the honest answer is "narrow your query" rather than a slow page.
CANDIDATE_BUDGET = 4000


@dataclass(slots=True)
class Hit:
    doc_id: str
    rank: float
    #: character offset of the first literal match, when there was one to find
    char_start: int | None = None
    snippet: str = ""
    #: (start, end) offsets WITHIN ``snippet`` of the matched words, so the reader
    #: sees what matched rather than a window of text they have to re-scan
    highlights: list[tuple[int, int]] = field(default_factory=list)


@dataclass(slots=True)
class SearchResult:
    timed_out: bool = False
    hits: list[Hit] = field(default_factory=list)
    #: EVERY matching document id, best-ranked first — not just the page. The facet
    #: counts have to describe the whole result set (a reader told "912 documents"
    #: and shown a breakdown of 40 of them has been misled), and holding the full
    #: set is also what lets a facet click narrow instantly, with no second query.
    matched: list[str] = field(default_factory=list)
    #: documents matching the tsquery — the real total, not the page size
    total: int = 0
    #: how many survived literal verification, when exact mode was on
    verified: int | None = None
    candidates: int = 0
    truncated: bool = False
    notes: list[str] = field(default_factory=list)
    took_ms: int = 0
    tsquery: str | None = None
    #: set when the database REFUSED the query. Distinct from "no documents match",
    #: which is what an empty result set would otherwise be taken to mean.
    error: str | None = None
    route: str | None = None
    scan_incomplete: dict | None = None
    ranking_status: str = "unavailable"
    match_evidence: dict = field(default_factory=dict)


# -- literal verification ------------------------------------------------------
def _literal_re(phrase: Phrase) -> "re.Pattern[str]":
    """A pattern for the phrase as WRITTEN, tolerant only of whitespace.

    The words are matched with word boundaries so "care" does not match "careless",
    and the gaps between them accept any run of whitespace or punctuation — which is
    what makes the pattern survive line wrapping, and the double spaces and stray
    hyphens that PDF extraction leaves behind."""
    gap = r"[\s\W]{1,4}" if phrase.distance <= 1 else r"(?:\W+\w+){0,%d}\W+" % (
        phrase.distance - 1)
    body = gap.join(re.escape(w) for w in phrase.words)
    return re.compile(rf"\b{body}\b", re.IGNORECASE)


def find_literal(text: str, phrase: Phrase) -> int | None:
    """Offset of the phrase in ``text``, or None. Case-insensitive: a reader quoting
    a sentence should not have to reproduce its capitalisation.

    Use the same character boundaries and positional joins as verification. A
    casefolded substring has different offsets and equality for Unicode expansions
    such as ß, and permissive slop regexes can backtrack exponentially."""
    if not text:
        return None
    if phrase.distance > 1:
        from .document import evaluate
        return evaluate(ParsedQuery(node=phrase), [text], {}).at
    m = _literal_re(phrase).search(text)
    return m.start() if m else None


def verify(text: str, parsed: ParsedQuery, *, membership: dict | None = None,
           lexemes: dict | None = None) -> int | None:
    """Check literal truth, with explicit membership for any unquoted terms.

    This helper cannot infer English stemming without index evidence. Mixed queries
    therefore require ``membership``; missing evidence raises instead of allowing an
    unrelated OR branch to inherit a stemmed match. Complete PostgreSQL searches use
    the document evaluator directly. Relaxed mode requests no literal verification.
    """
    if not parsed.exact:
        return 0
    from .document import evaluate
    evidence = evaluate(parsed, [text], membership or {}, lexemes=lexemes)
    if not evidence.matched:
        return None
    return evidence.at if evidence.at is not None else 0


def highlight_spans(fragment: str, parsed: ParsedQuery) -> list[tuple[int, int]]:
    """Where, inside a snippet, the query actually matched.

    Quoted phrases are marked as whole phrases (that is what the reader asked for);
    otherwise each searched word is marked wherever it appears. Prefix terms mark the
    whole word they complete, so ``neglig*`` highlights "negligence", not "neglig"."""
    from .query import And, Near, Not, Or, Term

    spans: list[tuple[int, int]] = []

    def walk(node) -> None:
        if isinstance(node, Not):
            return
        if isinstance(node, Term):
            pat = rf"\b{re.escape(node.word)}" + ("\\w*" if node.prefix else r"\b")
            for m in re.finditer(pat, fragment, re.IGNORECASE):
                spans.append((m.start(), m.end()))
        elif isinstance(node, Phrase):
            # Slop uses positional joins. A permissive regex here could backtrack
            # exponentially even in a snippet from an independently matched OR arm.
            phrases = [Phrase([word]) for word in node.words] if node.distance > 1 else [node]
            for phrase in phrases:
                for m in _literal_re(phrase).finditer(fragment):
                    spans.append((m.start(), m.end()))
        elif isinstance(node, Near):
            walk(node.left)
            walk(node.right)
        elif isinstance(node, (And, Or)):
            for c in node.children:
                walk(c)

    walk(parsed.node)
    if not spans:
        return []
    # merge overlaps so the reader never sees nested marks
    spans.sort()
    merged = [spans[0]]
    for s, e in spans[1:]:
        if s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    return merged


def match_offsets(text: str, parsed: ParsedQuery, *, cap: int = 12) -> list[int]:
    """EVERY place the query matches, not merely the first.

    A judgment that uses the phrase eight times is a different kind of hit from one
    that uses it in passing, and showing only the first passage hides that. Bounded
    by ``cap`` because a term of art can appear a hundred times in one judgment and
    nobody reads a hundred previews."""
    if parsed.literals:
        # Every quoted phrase that this document actually contains, not just the first
        # one written: under an OR the first branch is frequently the one the document
        # does NOT answer, and anchoring there returned no passages for a document that
        # plainly matched the other half of the query.
        offsets: list[int] = []
        for ph in parsed.literals:
            if ph.distance > 1:
                from .document import evaluate
                offsets.extend(evaluate(ParsedQuery(node=ph), [text], {}).offsets)
            else:
                offsets.extend(m.start() for m in _literal_re(ph).finditer(text))
        if offsets:
            return sorted(dict.fromkeys(offsets))[:cap]
    from .query import And, Near, Not, Or, Term

    def first_word(node) -> str | None:
        if isinstance(node, Term):
            return node.word
        if isinstance(node, Phrase):
            return node.words[0] if node.words else None
        if isinstance(node, Not):
            return None
        if isinstance(node, Near):
            return first_word(node.left) or first_word(node.right)
        if isinstance(node, (And, Or)):
            for c in node.children:
                if (w := first_word(c)):
                    return w
        return None

    word = first_word(parsed.node)
    if not word:
        return []
    return [m.start() for m in
            re.finditer(rf"\b{re.escape(word)}", text, re.IGNORECASE)][:cap]


def snippet(text: str, at: int | None, *, width: int = 320) -> str:
    """A window of text around the match, cut on word boundaries."""
    if not text:
        return ""
    if at is None:
        at = 0
    start = max(0, at - width // 3)
    end = min(len(text), start + width)
    frag = text[start:end]
    if start:
        frag = frag.split(" ", 1)[-1]
    if end < len(text):
        frag = frag.rsplit(" ", 1)[0]
    return " ".join(frag.split()) + ("…" if end < len(text) else "")


# -- searching -----------------------------------------------------------------
def _scan_scoped_phrase(cat, ts, parsed, filters, *, limit, offset, timeout_ms, cancel_check,
                        capture_matches=False):
    """Verify explicitly scoped literal phrases against the stored text.

    The legacy positional GIN index may have to recheck a common phrase across
    every jurisdiction before it can apply the scope. A modest scope can be read
    directly while its document-level pair index is still building.
    """
    from concurrent.futures import ThreadPoolExecutor

    from ..storage.catalogue import _apply_filters

    from .query import Or

    phrases = parsed.node.children if isinstance(parsed.node, Or) else [parsed.node]
    if (not parsed.exact or not phrases
            or not all(isinstance(phrase, Phrase) and phrase.distance <= 1 for phrase in phrases)):
        return None
    filters = filters or {}
    scope = filters.get("source_or_court") or {}
    if not (filters.get("source") or scope.get("sources")) or (
            scope.get("courts") and not filters.get("source")):
        return None
    sources = set(filters.get("source") or scope["sources"])
    if scope.get("sources") and not scope.get("courts"):
        sources.intersection_update(scope["sources"])
    started = time.monotonic()
    sql, args = _apply_filters(
        "SELECT d.stable_id,d.payload_hash,d.title FROM documents d WHERE d.has_text=1",
        [], {k: v for k, v in filters.items() if k != "source"
             and (k != "source_or_court" or scope.get("courts"))})
    deadline = started + timeout_ms / 1000
    patterns = [_literal_re(phrase) for phrase in phrases]

    def first_match(text):
        return min((m for pattern in patterns if (m := pattern.search(text))),
                   key=lambda match: match.start(), default=None)

    def hit(row):
        sid, payload = row["stable_id"], row["payload_hash"]
        text = ts.get(payload, preserve_newlines=True)
        match = first_match(text)
        if match:
            at, fragment = match.start(), snippet(text, match.start())
            label = None
        else:
            headings = [(row["title"] or "", 0)]
            headings.extend((segment.label, segment.char_start) for segment in ts.get_segments(payload))
            heading = next(((label, start) for label, start in headings
                            if label and first_match(label)), None)
            if heading is None:
                return None
            fragment, at = heading
            label = fragment
        found = Hit(sid, 0.0, at, fragment, highlight_spans(fragment, parsed))
        evidence = (payload, hashlib.sha256(text.encode()).hexdigest(), at, label) if capture_matches else None
        return found, evidence

    def try_hit(row):
        try:
            return hit(row), None
        except (OSError, TypeError, ValueError):
            return None, row["stable_id"]

    matches = []
    match_evidence = {}
    unreadable = []
    examined = 0
    known = 0
    batch_size = 1024

    def pages():
        for source in sorted(sources):
            after = ""
            while (remaining := int((deadline - time.monotonic()) * 1000)) > 0:
                rows = cat._fts_query(
                    sql + " AND d.source=? AND d.stable_id>? ORDER BY d.stable_id LIMIT ?",
                    [*args, source, after, batch_size], timeout_ms=min(15_000, remaining))
                if rows:
                    yield rows
                if len(rows) < batch_size:
                    break
                after = rows[-1]["stable_id"]
            else:
                return False
        return True

    exhausted = False
    with ThreadPoolExecutor(max_workers=4) as workers:
        batches = pages()
        while True:
            if cancel_check and cancel_check():
                return SearchResult(error="Search cancelled.")
            try:
                rows = next(batches)
            except StopIteration as done:
                exhausted = done.value
                break
            except Exception:
                if not known:
                    return None
                break
            known += len(rows)
            for start in range(0, len(rows), 128):
                if cancel_check and cancel_check():
                    return SearchResult(error="Search cancelled.")
                if time.monotonic() >= deadline:
                    break
                for found, missing in workers.map(try_hit, rows[start:start + 128]):
                    examined += 1
                    if found is not None:
                        item, evidence = found
                        matches.append(item)
                        if evidence:
                            match_evidence[item.doc_id] = evidence
                    elif missing is not None:
                        unreadable.append(missing)
    incomplete = None
    if unreadable or examined < known or not exhausted:
        incomplete = {"examined": examined, "scope_documents": known if exhausted else None,
                      "unreadable": len(unreadable), "unreadable_examples": unreadable[:10],
                      "time_budget_reached": examined < known or not exhausted}
    matches.sort(key=lambda found: found.doc_id)
    return SearchResult(hits=matches[offset:offset + limit], matched=[found.doc_id for found in matches],
                        total=len(matches), verified=len(matches), candidates=known,
                        took_ms=int((time.monotonic() - started) * 1000), route="scoped_text_scan",
                        scan_incomplete=incomplete, match_evidence=match_evidence)


def search(cat, ts, query: str, *, filters: dict | None = None, exact: bool = True,
           limit: int = 25, offset: int = 0,
           budget: int = CANDIDATE_BUDGET, timeout_ms: int = 15_000,
           cancel_check=None, capture_matches=False) -> SearchResult:
    """Answer a free-text query over the gated scope.

    ``exact`` decides what a quoted string means: the literal characters (verified
    against the text), or Postgres's stemmed phrase match, which also finds
    "duties of care" for ``"duty of care"``."""
    if getattr(cat, 'backend', None) == 'postgres':
        from .search_documents import search as document_search
        from .storage import scope_ready
        if "_within" in (filters or {}) or scope_ready(cat, filters):
            result = document_search(cat, ts, query, filters=filters, exact=exact,
                                     limit=limit, offset=offset, timeout_ms=timeout_ms,
                                     seconds=max(25, timeout_ms / 1000), cancel_check=cancel_check,
                                     capture_matches=capture_matches)
            # A fallback through a source scan cannot enforce snapshot membership.
            if "_within" in (filters or {}):
                return result
            if (result.timed_out or "awaiting refresh" in (result.error or "")
                    or "verification budget" in (result.error or "")):
                parsed = parse(query, exact=exact)
                if not parsed.notes:
                    scanned = _scan_scoped_phrase(
                        cat, ts, parsed, filters, limit=limit, offset=offset,
                        timeout_ms=min(timeout_ms, 45_000) if not cancel_check else timeout_ms,
                        cancel_check=cancel_check, capture_matches=capture_matches)
                    if scanned is not None:
                        return scanned
            return result
    if "_within" in (filters or {}):
        return SearchResult(error="Searching within a result set requires the PostgreSQL document index.")
    t0 = time.perf_counter()
    parsed = parse(query, exact=exact)
    if getattr(cat, 'backend', None) == 'postgres' and cancel_check and not parsed.notes:
        scanned = _scan_scoped_phrase(cat, ts, parsed, filters, limit=limit, offset=offset,
                                      timeout_ms=timeout_ms, cancel_check=cancel_check,
                                      capture_matches=capture_matches)
        if scanned is not None:
            return scanned
    tsq = to_tsquery(parsed, exact=exact)
    out = SearchResult(notes=list(parsed.notes), tsquery=tsq)
    if getattr(cat, 'backend', None) == 'postgres':
        out.notes.append('This scope is still using the legacy parts index during the document search rollout.')
    from .query import legacy_satisfied_by

    def legacy_offset(text):
        matched, at = legacy_satisfied_by(parsed, lambda phrase: find_literal(text, phrase))
        return (at if at is not None else 0) if matched else None
    if tsq is None:
        if not out.notes and query.strip():
            out.notes.append("Nothing in that query can be looked up.")
        out.took_ms = int(1000 * (time.perf_counter() - t0))
        return out

    from ..storage.catalogue import FtsQueryError

    try:
        rows = cat.fts_search(tsq, filters=filters, limit=budget, **({"timeout_ms": timeout_ms} if timeout_ms != 15_000 else {}))
        # Exact results must be verified anyway. A complete candidate set already
        # supplies its count; an extra corpus-wide COUNT only doubles query latency.
        if len(rows) >= budget or not parsed.needs_verification:
            out.total = cat.fts_total(tsq, filters=filters,
                                      **({"timeout_ms": timeout_ms} if timeout_ms != 15_000 else {}))
    except FtsQueryError as exc:
        out.timed_out = "statement timeout" in str(exc).lower()
        out.error = ("Search exceeded its server time budget; narrow the query or add "
                     "a source, court or jurisdiction filter. No complete result is available."
                     if out.timed_out else
                     f"the search index refused this query: {exc}. "
                     "Check the operators — quotes must be paired, and NEAR/N takes a "
                     "term or a group on each side.")
        out.notes.append(out.error)
        out.took_ms = int(1000 * (time.perf_counter() - t0))
        return out
    want = limit + offset
    out.candidates = len(rows)
    out.truncated = len(rows) >= budget

    needs_check = parsed.needs_verification
    seen: set[str] = set()
    # doc id, rank, source-text offset, optional structural heading that matched
    matched: list[tuple[str, float, int | None, str | None]] = []
    # one batched lookup for the whole candidate set, not one query per document
    hashes = _hashes_for(cat, list({r["doc_id"] for r in rows})) if needs_check or capture_matches else {}
    body_hashes = {}
    for r in rows:
        if cancel_check and cancel_check():
            return SearchResult(error="Search cancelled.")
        doc_id = r["doc_id"]
        if doc_id in seen:
            continue
        heading = str(r.get("heading") or "").strip() or None
        if not needs_check:
            seen.add(doc_id)
            matched.append((doc_id, float(r.get("rank") or 0),
                            int(r.get("char_start") or 0) if heading else None,
                            heading))
            continue
        if heading:
            if legacy_offset(heading) is None:
                continue
            seen.add(doc_id)
            matched.append((doc_id, float(r.get("rank") or 0),
                            int(r.get("char_start") or 0), heading))
            continue
        # EVERY candidate is verified, not merely enough of them to fill a page:
        # the facets and the count must describe the real result set. At 0.046 ms a
        # document (local store, measured) a full 4,000-candidate budget is ~0.2 s.
        ph = hashes.get(doc_id)
        if not ph:
            continue
        try:
            text = ts.get(ph)
        except OSError:
            continue
        at = legacy_offset(text)
        if at is None:
            continue
        seen.add(doc_id)
        matched.append((doc_id, float(r.get("rank") or 0), at, None))
        if capture_matches:
            body_hashes[doc_id] = hashlib.sha256(text.encode()).hexdigest()
    if needs_check:
        out.verified = len(matched)
        # the honest count is what survived verification; the tsquery total counts
        # the stemmed matches, which for an exact search overstates
        out.total = len(matched) if not out.truncated else max(len(matched), out.total)
    out.matched = [m[0] for m in matched]
    out.ranking_status = "ranked"
    if capture_matches:
        out.match_evidence = {sid: (hashes.get(sid), body_hashes.get(sid), at, heading)
                              for sid, _, at, heading in matched}

    # snippets are built only for the page being shown — the text was read during
    # verification but 4,000 documents is 124 MB, far too much to hold
    for doc_id, rank, at, heading in matched[offset:want]:
        if heading:
            frag = heading
            out.hits.append(Hit(
                doc_id=doc_id, rank=rank, char_start=at, snippet=frag,
                highlights=highlight_spans(frag, parsed)))
            continue
        text = _text_of(cat, ts, doc_id)
        if text is None:
            continue
        where = at if at is not None else _first_term_at(text, parsed)
        frag = snippet(text, where)
        out.hits.append(Hit(doc_id=doc_id, rank=rank, char_start=where, snippet=frag,
                            highlights=highlight_spans(frag, parsed)))
    out.took_ms = int(1000 * (time.perf_counter() - t0))
    return out


def _first_term_at(text: str, parsed: ParsedQuery) -> int | None:
    from .query import And, Near, Not, Or, Term

    def walk(node) -> str | None:
        if isinstance(node, Term):
            return node.word
        if isinstance(node, Phrase):
            return node.words[0] if node.words else None
        if isinstance(node, Not):
            return None
        if isinstance(node, Near):
            return walk(node.left) or walk(node.right)
        if isinstance(node, (And, Or)):
            for c in node.children:
                if (w := walk(c)):
                    return w
        return None

    word = walk(parsed.node)
    if not word:
        return None
    m = re.search(rf"\b{re.escape(word)}", text, re.IGNORECASE)
    return m.start() if m else None


def _hashes_for(cat, doc_ids: list[str]) -> dict[str, str]:
    """doc_id → payload_hash for a whole candidate set, in batched queries.

    This used to be one ``get_document`` per candidate, which is what made the first
    real search take 34 seconds: reading the text is 0.046 ms but asking Postgres
    where it lives, four thousand times over, is not. Verification is now bounded by
    the file reads it was supposed to be bounded by."""
    out: dict[str, str] = {}
    for i in range(0, len(doc_ids), 900):
        chunk = doc_ids[i:i + 900]
        rows = cat.conn.execute(
            "SELECT stable_id, payload_hash FROM documents "
            f"WHERE stable_id IN ({','.join('?' * len(chunk))})", chunk).fetchall()
        for r in rows:
            if r["payload_hash"]:
                out[r["stable_id"]] = r["payload_hash"]
    return out


def _text_of(cat, ts, doc_id: str) -> str | None:
    doc = cat.get_document(doc_id)
    if not doc or not doc["payload_hash"]:
        return None
    try:
        return ts.get(doc["payload_hash"])
    except OSError:
        return None


# -- building ------------------------------------------------------------------
def build(cat, ts, *, sources: list[str] | None = None, limit: int | None = 1_000_000,
          reindex: bool = False, on_progress=None, cancel_check=None) -> dict:
    """Walk source/ID keysets; index-state probes never leave the current batch.

    A corpus-wide DISTINCT body/headings join both exploded its intermediate rows
    and timed out before progress. Index-state probes run only after a bounded source/ID page is selected.
    Filtering missing rows before LIMIT forced PostgreSQL to inspect an entire
    mostly-indexed source before it could return an empty page, timing out the
    Netherlands reconciliation. Completed rows do not consume the build limit.
    """
    from ..storage.textstore import segment_digest
    st = {"scanned": 0, "indexed": 0, "headings_only": 0, "parts": 0,
          "skipped": 0, "examined": 0, "unreadable": 0, "chars": 0, "errors": 0}
    if limit is not None and limit < 1:
        raise ValueError("limit must be positive or None")
    body = "EXISTS (SELECT 1 FROM doc_fts f WHERE f.doc_id=d.stable_id)"
    headings = "EXISTS (SELECT 1 FROM doc_headings h WHERE h.doc_id=d.stable_id)"
    search_index = '1'
    if cat.backend == 'postgres':
        from .document import VERSION
        search_index = (
            "NOT EXISTS(SELECT 1 FROM doc_search_index x WHERE x.doc_id=d.stable_id "
            f"AND x.body_hash<>'' AND x.version<>{VERSION}) AND "
            "(NOT EXISTS(SELECT 1 FROM doc_search_sources s "
            f"WHERE s.version={VERSION} AND s.source IN ('*',d.source)) OR "
            "EXISTS(SELECT 1 FROM doc_search_index x WHERE x.doc_id=d.stable_id "
            f"AND x.payload_hash=d.payload_hash AND x.version={VERSION} AND x.body_hash<>''))")
    for source in sorted(set(sources)) if sources else [None]:
        after = ""
        while True:
            if cancel_check and cancel_check():
                return dict(st, cancelled=True, complete=False)
            if limit is not None and st["scanned"] >= limit:
                return dict(st, limit_reached=True, complete=False)
            if on_progress:
                on_progress(stage="selecting free-text index batch", done=st["examined"],
                            item=f"{source or 'all sources'} after {after or 'start'}")
            where = "d.has_text=1 AND d.search_excluded=0 AND d.stable_id > ?"
            params = [after]
            if source:
                where += " AND d.source=?"
                params.append(source)
            size = min(500, limit-st["scanned"]) if limit is not None else 500
            rows = cat.conn.execute(
                f"SELECT d.stable_id,d.payload_hash,d.title,{body} AS body_indexed,"
                f"{headings} AS headings_indexed,{search_index} AS search_indexed FROM ("
                f"SELECT stable_id,payload_hash,title,source FROM documents d WHERE {where} "
                f"ORDER BY d.stable_id LIMIT ?) d ORDER BY d.stable_id",
                params+[size]).fetchall()
            if not rows:
                break
            for row in rows:
                if cancel_check and cancel_check():
                    return dict(st, cancelled=True, complete=False)
                sid = row["stable_id"]
                after = sid
                st["examined"] += 1
                if on_progress and (st["examined"] == 1 or st["examined"] % 100 == 0):
                    on_progress(stage="building free-text index", done=st["examined"], item=sid)
                if not reindex and row["body_indexed"] and row["headings_indexed"] and row['search_indexed']:
                    st["skipped"] += 1
                    continue
                st["scanned"] += 1
                if not row["payload_hash"]:
                    st["unreadable"] += 1
                    continue
                try:
                    text = ts.get(row["payload_hash"], preserve_newlines=True)
                    segments = ts.get_segments(row["payload_hash"])
                except OSError:
                    st["unreadable"] += 1
                    continue
                if not text.strip():
                    st["unreadable"] += 1
                    continue
                labels = [(str(row["title"] or sid), 0)]
                labels.extend((seg.label, seg.char_start) for seg in segments
                              if seg.label and seg.label != row["title"])
                try:
                    # A failed document must roll back both its body and headings;
                    # swallowing an SQL error otherwise poisons all later writes.
                    with cat._atomic():
                        if row["body_indexed"] and not reindex:
                            cat.put_doc_headings(sid, labels, commit=False)
                            if cat.backend == 'postgres' and cat.document_search_write_enabled(sid):
                                from .storage import put as put_document_index
                                if not put_document_index(cat, sid, text, labels,
                                                          expected_hash=row['payload_hash'],
                                                          expected_segment_hash=segment_digest(segments)):
                                    raise RuntimeError('Source projection changed during document indexing')
                            parts = 0
                        else:
                            parts = cat.put_doc_fts(sid, text, headings=labels, commit=False,
                                                    expected_payload_hash=row['payload_hash'],
                                                    expected_segment_hash=segment_digest(segments))
                except Exception:
                    st["errors"] += 1
                    log.warning("[fts] %s failed to index", sid, exc_info=True)
                    continue
                st["headings_only"] += bool(row["body_indexed"] and not reindex)
                st["parts"] += parts
                st["indexed"] += 1
                st["chars"] += len(text)
    if on_progress:
        on_progress(stage="building free-text index", done=st["examined"], total=st["examined"])
    if st["errors"] or st["unreadable"]:
        return dict(st, complete=False, error="Free-text build has failed or unreadable documents; inspect counts")
    return dict(st, complete=True)
