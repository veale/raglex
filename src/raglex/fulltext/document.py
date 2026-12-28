"""Document truth and positional evidence, independent of physical index parts.

SQL supplies authoritative unquoted term membership. Literal candidates are never
truth: they are confirmed here before Boolean algebra (especially subtraction).
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from array import array
from dataclasses import dataclass, field
import hashlib
from itertools import compress, islice
import re
import time

from .query import And, Near, Not, Or, Phrase, Term, _WORD_CHARS

VERSION = 1
MAX_DOCUMENTS = 100_000
VERIFICATION_TIMEOUT = 'Document verification timed out.'
_ATOMS = re.compile(r"[^\W_]+", re.UNICODE)
_CASE_TRANSLATION = str.maketrans({'İ': 'i', 'ı': 'i'})


def canonical(word):
    # Python IGNORECASE also equates these with ASCII i/s/k. casefold alone does
    # not cover dotless i or capital dotted I, so it could lose a real quotation.
    return word.translate(_CASE_TRANSLATION).casefold()


def _key(kind, *words):
    return _fingerprint(kind, *(canonical(w) for w in words))


def _fingerprint(kind, *words):
    value = (kind+'\0'+'\0'.join(words)).encode('utf-8')
    # Fixed-width GIN keys avoid storing every word pair as repeated long text.
    # Hash collisions only admit extra candidates; source verification decides truth.
    return int.from_bytes(hashlib.blake2b(value, digest_size=8).digest(), 'big', signed=True)


def literal_keys(streams):
    keys = set()
    for text in streams:
        atoms = _ATOMS.findall(text)
        # Normalize each distinct word once, rather than twice for every unique
        # pair. Split BEFORE normalization: Unicode casefold can turn a combining
        # separator into a letter, which would otherwise lose literal candidates.
        vocabulary = {word: canonical(word) for word in set(atoms)}
        atoms = [vocabulary[word] for word in atoms]
        keys.update(_fingerprint('w', w) for w in set(atoms))
        keys.update(_fingerprint('p', a, b) for a, b in set(zip(atoms, atoms[1:])))
    return sorted(keys)


def phrase_keys(phrase):
    atoms = _ATOMS.findall(' '.join(phrase.words))
    if len(atoms) > 1 and phrase.distance == 1:
        return sorted({_key('p', a, b) for a, b in zip(atoms, atoms[1:])})
    return sorted({_key('w', w) for w in atoms})


def term_key(term):
    return term.word + ('*' if term.prefix else '')


def terms(node):
    if isinstance(node, Term):
        yield node
    elif isinstance(node, Phrase):
        return
    elif isinstance(node, Not):
        yield from terms(node.child)
    elif isinstance(node, Near):
        yield from terms(node.left)
        yield from terms(node.right)
    elif isinstance(node, (And, Or)):
        for child in node.children:
            yield from terms(child)


def positional(node, exact=True):
    if isinstance(node, Near) or (isinstance(node, Phrase) and (not exact or node.distance > 1)):
        return True
    if isinstance(node, Not):
        return positional(node.child, exact)
    if isinstance(node, (And, Or)):
        return any(positional(c, exact) for c in node.children)
    return False


def positional_lexemes(node, exact, positions=False):
    """Only stem tokens when a positional operand uses lexical matching."""
    if isinstance(node, Term):
        return positions
    if isinstance(node, Phrase):
        return not exact
    if isinstance(node, Near):
        return positional_lexemes(node.left, exact, True) or positional_lexemes(node.right, exact, True)
    if isinstance(node, Not):
        return positional_lexemes(node.child, exact, positions)
    if isinstance(node, (And, Or)):
        return any(positional_lexemes(child, exact, positions) for child in node.children)
    return False


def needs_text(node):
    if isinstance(node, (Phrase, Near)):
        return True
    if isinstance(node, Not):
        return needs_text(node.child)
    if isinstance(node, (And, Or)):
        return any(needs_text(c) for c in node.children)
    return False


def validate(node, positions=False):
    """Reject unsupported expressions even when there are no candidate documents."""
    from ..storage.catalogue import FtsQueryError

    if positions and isinstance(node, (And, Not)):
        raise FtsQueryError('AND/NOT cannot be positional operands; use NEAR between operands')
    if isinstance(node, (Near, Phrase)) and node.distance < 1:
        raise FtsQueryError('Positional distance must be at least one')
    if isinstance(node, Near):
        validate(node.left, True)
        validate(node.right, True)
    elif isinstance(node, Not):
        validate(node.child)
    elif isinstance(node, (And, Or)):
        for child in node.children:
            validate(child, positions)


@dataclass
class Evidence:
    matched: bool
    stream: int = 0
    at: int | None = None
    offsets: list[int] = field(default_factory=list)


def _word_offsets(text, positions):
    # Revisit the same tokenizer only after finding a match, so nonmatching
    # documents need no character-offset arrays.
    matches = _WORD_CHARS.finditer(text)
    previous = -1
    offsets = []
    for position in positions:
        offsets.append(next(islice(matches, position - previous - 1, None)).start())
        previous = position
    return offsets


def evaluate_adjacent_phrase(node, streams, tokens, vocabulary, lexemes, deadline):
    """Match a stemmed phrase at the default distance, preserving stopword slots."""
    from ..storage.catalogue import FtsQueryError

    # A stopword occupies a token position without constraining its spelling.
    # Find a constrained slot with few surface forms and test only its occurrences.
    accepted = {}
    for i, word in enumerate(node.words):
        wanted = set(lexemes[word])
        if wanted:
            accepted[i] = {token for token in vocabulary if wanted.issubset(lexemes[token])}
    anchor = min(accepted, key=lambda i: len(accepted[i]))
    checks = [(i, forms) for i, forms in accepted.items() if i != anchor]
    for stream, words in enumerate(tokens):
        if time.monotonic() > deadline:
            raise FtsQueryError(VERIFICATION_TIMEOUT)
        matching = []
        for position in compress(range(len(words)), map(accepted[anchor].__contains__, words)):
            start = position - anchor
            if start >= 0 and start + len(node.words) <= len(words) and all(
                    words[start+i] in forms for i, forms in checks):
                matching.append(start)
        if matching:
            offsets = _word_offsets(streams[stream], matching)
            if time.monotonic() > deadline:
                raise FtsQueryError(VERIFICATION_TIMEOUT)
            return Evidence(True, stream, offsets[0], offsets)
    if time.monotonic() > deadline:
        raise FtsQueryError(VERIFICATION_TIMEOUT)
    return Evidence(False)


def evaluate_term_near(node, streams, tokens, vocabulary, lexemes, deadline):
    """Reuse the lexical lookup's tokens and recover offsets only for matches."""
    from ..storage.catalogue import FtsQueryError

    def surface_words(term):
        wanted = lexemes[term.word]
        if not wanted:
            return set()
        if term.prefix:
            return {word for word in vocabulary
                    if all(any(g.startswith(w) for g in lexemes[word]) for w in wanted)}
        if len(wanted) == 1:
            return {word for word in vocabulary if wanted[0] in lexemes[word]}
        required = set(wanted)
        return {word for word in vocabulary if required.issubset(lexemes[word])}

    left = surface_words(node.left)
    right = surface_words(node.right)
    for stream, words in enumerate(tokens):
        if time.monotonic() > deadline:
            raise FtsQueryError(VERIFICATION_TIMEOUT)
        if not left or not right:
            break
        positions = list(compress(range(len(words)), map(right.__contains__, words)))
        if not positions:
            continue
        matching = []
        for start in compress(range(len(words)), map(left.__contains__, words)):
            after = bisect_right(positions, start)
            if after < len(positions) and positions[after] - start <= node.distance:
                matching.append(start)
        if matching:
            # The same tokenizer supplies both the word ordinals and the
            # character offsets. Body and each heading have separate ordinals.
            offsets = _word_offsets(streams[stream], matching)
            if time.monotonic() > deadline:
                raise FtsQueryError(VERIFICATION_TIMEOUT)
            return Evidence(True, stream, offsets[0], offsets)
    if time.monotonic() > deadline:
        raise FtsQueryError(VERIFICATION_TIMEOUT)
    return Evidence(False)


def evaluate(parsed, streams, membership, *, lexemes=None, deadline=None):
    from .index import _literal_re
    from ..storage.catalogue import FtsQueryError

    validate(parsed.node)
    lexemes = lexemes or {}
    requires_positions = positional(parsed.node, parsed.exact)

    def check():
        if deadline is not None and time.monotonic() > deadline:
            raise FtsQueryError(VERIFICATION_TIMEOUT)

    # Keep compact offsets rather than millions of Python Match objects for a
    # long report. Term scans stream over text; phrase spans binary-search bounds.
    starts, ends = [], []
    for text in streams:
        left, right = array('I'), array('I')
        if requires_positions:
            for token in _WORD_CHARS.finditer(text):
                check()
                left.append(token.start())
                right.append(token.end())
        starts.append(left)
        ends.append(right)
    normalized_cache = {}

    def normalized(word):
        if word not in normalized_cache:
            normalized_cache[word] = frozenset(lexemes[word] if word in lexemes else [canonical(word)])
        return normalized_cache[word]

    def locations(term):
        wanted = normalized(term.word)
        found = []
        for stream, text in enumerate(streams):
            for i, (start, end) in enumerate(zip(starts[stream], ends[stream])):
                check()
                got = normalized(text[start:end])
                matches = (all(any(g.startswith(w) for g in got) for w in wanted)
                           if term.prefix else wanted <= got)
                matches = bool(wanted) and matches
                if matches:
                    found.append((stream, i, i, start))
        return found

    def phrase_locations(phrase):
        if parsed.exact and phrase.distance > 1:
            # Join word spans instead of a chain of permissive regex gaps. Repeated
            # words in long reports otherwise create exponential regex backtracking.
            spans = None
            for word in phrase.words:
                locations_for_word = phrase_locations(Phrase([word]))
                spans = locations_for_word if spans is None else join(spans, locations_for_word, phrase.distance)
            return spans or []
        if not parsed.exact:
            # Stopwords retain their slots, matching the relaxed stemmed route.
            found = []
            wanted = [normalized(w) for w in phrase.words]
            for stream, text in enumerate(streams):
                states = []
                for i, (start, end) in enumerate(zip(starts[stream], ends[stream])):
                    check()
                    got = normalized(text[start:end])
                    next_states = []
                    if not wanted[0] or wanted[0] <= got:
                        next_states.append((i, i, 1))
                    for first, last, step in states:
                        if i-last > phrase.distance:
                            continue
                        next_states.append((first, last, step))
                        if i > last and (not wanted[step] or wanted[step] <= got):
                            next_states.append((first, i, step+1))
                    states = []
                    for first, last, step in set(next_states):
                        if step == len(wanted):
                            found.append((stream, first, last, starts[stream][first]))
                        else:
                            states.append((first, last, step))
                    if len(states) + len(found) > 100_000:
                        raise FtsQueryError('statement timeout: positional evidence budget exceeded')
            return found
        found = []
        for stream, text in enumerate(streams):
            literal = _literal_re(phrase)
            if not requires_positions:
                match = literal.search(text)
                if match:
                    found.append((stream, 0, 0, match.start()))
                check()
                continue
            matcher = re.compile('(?=('+literal.pattern+'))', re.IGNORECASE)
            for match in matcher.finditer(text):
                check()
                start, end = match.span(1)
                first = bisect_right(ends[stream], start)
                last = bisect_left(starts[stream], end)-1
                found.append((stream, first, last, start))
                if len(found) > 100_000:
                    raise FtsQueryError('statement timeout: positional evidence budget exceeded')
        return found

    def join(left, right, distance):
        spans = []
        grouped = {}
        for span in right:
            grouped.setdefault(span[0], []).append(span)
        indexed = {}
        for stream, group in grouped.items():
            group.sort(key=lambda span: span[1])
            indexed[stream] = ([span[1] for span in group], group)
        for stream, first, last, at in left:
            check()
            positions, group = indexed.get(stream, ([], []))
            lo, hi = bisect_left(positions, last+1), bisect_right(positions, last+distance)
            for _, _, other_last, _ in group[lo:hi]:
                spans.append((stream, first, other_last, at))
                if len(spans) > 100_000:
                    raise FtsQueryError('statement timeout: positional evidence budget exceeded')
        return spans

    def walk(node, positions=False):
        check()
        if isinstance(node, Term):
            if positions:
                spans = locations(node)
                return bool(spans), spans
            key = term_key(node)
            if key not in membership:
                raise FtsQueryError(f'missing term evidence for {key}')
            return bool(membership[key]), []
        if isinstance(node, Phrase):
            spans = phrase_locations(node)
            return bool(spans), spans
        if isinstance(node, Not):
            if positions:
                raise FtsQueryError('NOT is not a positional operand')
            ok, _ = walk(node.child)
            return not ok, []
        if isinstance(node, And):
            if positions:
                raise FtsQueryError('AND is not a positional operand; use NEAR between operands')
            spans = []
            for child in node.children:
                ok, evidence = walk(child)
                if not ok:
                    return False, []
                spans.extend(evidence)
            return True, spans
        if isinstance(node, Or):
            found, spans = False, []
            for child in node.children:
                ok, evidence = walk(child, positions)
                found |= ok
                if ok:
                    spans.extend(evidence)
            return found, spans
        if isinstance(node, Near):
            if node.distance < 1:
                raise FtsQueryError('NEAR distance must be at least one')
            _, left = walk(node.left, True)
            _, right = walk(node.right, True)
            spans = join(left, right, node.distance)
            return bool(spans), spans
        return False, []

    ok, spans = walk(parsed.node)
    if spans:
        stream, _, _, at = min(spans, key=lambda span: (span[0], span[3]))
        return Evidence(ok, stream, at, sorted({s[3] for s in spans if s[0] == stream}))
    return Evidence(ok)
