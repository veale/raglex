"""Complete membership first; page hydration and legacy ranking follow separately."""
from __future__ import annotations

from dataclasses import replace
import json
import time
import hashlib

from . import document as doc
from . import storage
from .query import And, Near, Not, Or, Phrase, Term, _WORD_CHARS, parse, to_tsquery


def _verified_text(ts, payload_hash, body_hash):
    text = ts.get(payload_hash, preserve_newlines=True)
    if hashlib.sha256(text.encode('utf-8')).hexdigest() == body_hash:
        return text
    # Older backfills read files with universal newlines. Keep their existing
    # offsets and evidence valid until those documents are indexed again.
    if '\r' in text:
        text = text.replace('\r\n', '\n').replace('\r', '\n')
        if hashlib.sha256(text.encode('utf-8')).hexdigest() == body_hash:
            return text
    return None


def rank_confirmed(cat, ids, parsed, *, timeout_ms):
    """Preserve legacy cover-density relevance, reading only confirmed documents.

    Ranking is optional enrichment. Its cancellation rolls back its savepoint;
    it never changes the already established membership, total or facets.
    """
    if not ids:
        return {}, None
    compiled = to_tsquery(parsed, exact=parsed.exact)
    if not compiled:
        return {}, 'No positive lexical ranking is available; results use stable document-ID order.'
    try:
        if not cat._fts_query("SELECT numnode(to_tsquery('english',?)) AS nodes", [compiled],
                              timeout_ms=timeout_ms)[0]['nodes']:
            return {}, 'Stopword-only quotations use stable document-ID order.'
        rows = cat._fts_query(
            "SELECT f.doc_id,max(ts_rank_cd(f.tsv,to_tsquery('english',?))) AS rank "
            'FROM (SELECT doc_id,tsv FROM doc_fts WHERE doc_id=ANY(?::text[]) '
            'UNION ALL SELECT doc_id,tsv FROM doc_headings WHERE doc_id=ANY(?::text[])) f '
            'GROUP BY f.doc_id', [compiled, ids, ids], timeout_ms=timeout_ms)
        return {r['doc_id']: float(r['rank'] or 0) for r in rows}, None
    except Exception:
        return {}, ('Positional ranking exceeded its budget or was unavailable; '
                    'complete matches and counts are retained in stable document-ID order.')


def prepare(cat, parsed):
    doc.validate(parsed.node)
    words = set()

    def collect(node):
        if isinstance(node, Term):
            words.add(node.word)
        elif isinstance(node, Phrase) and not parsed.exact:
            words.update(node.words)
        elif isinstance(node, Near):
            collect(node.left)
            collect(node.right)
        elif isinstance(node, Not):
            collect(node.child)
        elif isinstance(node, (And, Or)):
            for child in node.children:
                collect(child)
    collect(parsed.node)
    lexical = storage.token_lexemes(cat, words) if words else {}

    def prune(node, proximity=False):
        if isinstance(node, Phrase) and not parsed.exact and not any(lexical.get(w) for w in node.words):
            if proximity:
                from ..storage.catalogue import FtsQueryError
                raise FtsQueryError('A relaxed stopword-only phrase cannot be a NEAR operand; use exact matching.')
            return None
        if isinstance(node, Term):
            if lexical.get(node.word):
                return node
            if proximity:
                from ..storage.catalogue import FtsQueryError
                raise FtsQueryError('An unquoted stopword cannot be a NEAR operand; quote it for literal matching.')
            return None
        if isinstance(node, Near):
            return Near(prune(node.left, True), prune(node.right, True), node.distance)
        if isinstance(node, Not):
            child = prune(node.child, proximity)
            return Not(child) if child else None
        if isinstance(node, (And, Or)):
            children = [c for child in node.children if (c := prune(child, proximity)) is not None]
            return type(node)(children) if children else None
        return node
    return replace(parsed, node=prune(parsed.node), notes=[]), lexical


def search(cat, ts, query, *, filters=None, exact=True, limit=25, offset=0,
           maximum=doc.MAX_DOCUMENTS, seconds=25, ranking=True,
           timeout_ms=15_000, cancel_check=None, capture_matches=False):
    from .index import SearchResult, Hit, snippet, highlight_spans, _first_term_at
    from ..storage.catalogue import FtsQueryError

    begin = time.monotonic()
    deadline = begin+seconds
    out = SearchResult()
    try:
        # A query sees one generation of payloads, index entries and term evidence.
        with cat.conn.transaction():
            cat.conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
            parsed, lexical = prepare(cat, parse(query, exact=exact))
            if parsed.node is None:
                raise FtsQueryError('Query contains no searchable terms; quote a phrase to retain stopwords.')
            rows, leaves = storage.candidates(cat, parsed, filters, maximum, lexical, timeout_ms=timeout_ms)
            out.candidates = len(rows)
            matching = []
            requires_text = doc.needs_text(parsed.node)
            needs_lexemes = doc.positional_lexemes(parsed.node, exact)
            for row in rows:
                if cancel_check and cancel_check():
                    return SearchResult(error="Search cancelled.")
                if time.monotonic() > deadline:
                    raise FtsQueryError('statement timeout during document verification')
                if not requires_text:
                    # SQL has already established every branch of a term-only query.
                    matching.append((row['doc_id'], row['payload_hash'], None, None, row['body_hash']))
                    continue
                headings = json.loads(row['headings_json'])
                try:
                    text = _verified_text(ts, row['payload_hash'], row['body_hash'])
                except (OSError, KeyError) as exc:
                    raise FtsQueryError('Candidate source text is unavailable; no complete result is available.') from exc
                if text is None:
                    raise FtsQueryError('Source text projection changed; refresh the document search index. '
                                        'No complete result is available.')
                streams = [text]+[label for label, _ in headings]
                if needs_lexemes:
                    words = {m.group() for stream in streams for m in _WORD_CHARS.finditer(stream)}
                    missing = words-set(lexical)
                    if missing:
                        lexical.update(storage.token_lexemes(cat, missing))
                membership = {doc.term_key(leaf): row[f'term_{i}'] for i, leaf in enumerate(leaves)}
                evidence = doc.evaluate(parsed, streams, membership, lexemes=lexical, deadline=deadline)
                if evidence.matched:
                    heading = headings[evidence.stream-1] if evidence.stream else None
                    at = heading[1] if heading else evidence.at
                    matching.append((row['doc_id'], row['payload_hash'], at, heading, row['body_hash']))

            # Membership and totals are complete before ranking. Do not rank an
            # arbitrary prefix and present its order as the global best results.
            ranks, rank_note = ({}, None)
            if ranking:
                ranks, rank_note = rank_confirmed(
                    cat, [hit[0] for hit in matching], parsed,
                    timeout_ms=max(1, min(1500, int((deadline-time.monotonic())*1000))))
            matching.sort(key=lambda hit: (-ranks.get(hit[0], 0), hit[0]))
            out.total = len(matching)
            out.verified = out.total if requires_text else None
            out.matched = [hit[0] for hit in matching]
            out.ranking_status = "ranked" if ranking and not rank_note else "unavailable"
            if capture_matches:
                out.match_evidence = {
                    sid: (ph, body_hash, at, heading[0] if heading else None)
                    for sid, ph, at, heading, body_hash in matching
                }
            if rank_note:
                out.notes.append(rank_note)
            for sid, ph, at, heading, body_hash in matching[max(0, offset):max(0, offset)+max(0, limit)]:
                if heading:
                    fragment = heading[0]
                else:
                    try:
                        text = _verified_text(ts, ph, body_hash)
                    except (OSError, KeyError) as exc:
                        raise FtsQueryError('Result text is unavailable; no complete result is available.') from exc
                    if text is None:
                        raise FtsQueryError('Result text projection changed; refresh the document search index.')
                    if at is None:
                        at = _first_term_at(text, parsed)
                    fragment = snippet(text, at)
                out.hits.append(Hit(sid, ranks.get(sid, 0.0), at, fragment, highlight_spans(fragment, parsed)))
    except FtsQueryError as exc:
        out.hits = []
        out.matched = []
        out.total = 0
        out.verified = None
        out.error = str(exc)
        out.timed_out = 'statement timeout' in str(exc).lower()
        out.notes.append(out.error)
    except Exception as exc:
        # Driver cancellations and SQL errors must remain failures, never zeros.
        out.hits = []
        out.matched = []
        out.total = 0
        out.verified = None
        out.error = f'Document search failed: {exc}. No complete result is available.'
        out.timed_out = 'statement timeout' in str(exc).lower()
        out.notes.append(out.error)
    out.took_ms = int(1000*(time.monotonic()-begin))
    return out
