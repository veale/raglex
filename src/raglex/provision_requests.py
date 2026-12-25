"""Selection and output budgets shared by single- and multi-authority retrieval.

A JSON list is a selection, never an implicit range. Ranges must be written in
one string, so two distant paragraphs cannot silently return everything between.
"""
from __future__ import annotations

import re

MAX_PINPOINTS = 50
MAX_REQUESTS = 20
DEFAULT_TEXT_CHARS = 60_000
MAX_TEXT_CHARS = 120_000


class InvalidSelection(ValueError):
    """A request error whose message is safe to return to a reader."""


def normalize_pinpoints(value):
    if value is None:
        return None
    if isinstance(value, list):
        if not 1 <= len(value) <= MAX_PINPOINTS:
            raise InvalidSelection(f"pincite must contain 1–{MAX_PINPOINTS} separate labels; use a string for a range")
        return [normalize_label(label) for label in value]
    return normalize_label(value)


def normalize_label(value):
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise InvalidSelection("a pinpoint must be a label string or paragraph number")
    if isinstance(value, int):
        if value < 0:
            raise InvalidSelection("a paragraph number cannot be negative")
        return f"[{value}]"
    label = value.strip()
    if not label or len(label) > 512:
        raise InvalidSelection("a pinpoint label must contain 1–512 characters")
    return label


def validate_budget(max_chars):
    if isinstance(max_chars, bool) or not isinstance(max_chars, int) or not 2000 <= max_chars <= MAX_TEXT_CHARS:
        raise InvalidSelection(f"max_chars must be between 2000 and {MAX_TEXT_CHARS}")
    return max_chars


def provision_range(label):
    """Explicit inclusive ranges, with both endpoints in the same unit family."""
    bracket = re.fullmatch(r"\s*\[?(\d+)\]?\s*[-–—]\s*\[?(\d+)\]?\s*", label or "")
    if bracket:
        return f"[{bracket[1]}]", f"[{bracket[2]}]"
    unit = r"articles?|arts?\.?|recitals?|recs?\.?|sections?|secs?\.?|ss?\.?|paragraphs?|paras?\.?|regulations?|regs?\.?|rules?"
    match = re.fullmatch(rf"\s*({unit})\s*(\d+(?:\.\d+)*[a-z]{{0,3}})\s*[-–—]\s*(?:({unit})\s*)?(\d+(?:\.\d+)*[a-z]{{0,3}})\s*", label or "", re.I)
    if not match:
        return None
    def family(word):
        word = word.lower().rstrip('.')
        for stems, canonical in ((('art',), 'Article'), (('rec',), 'Recital'),
                                 (('sec', 's'), 'Section'), (('para',), 'para'),
                                 (('reg',), 'Regulation'), (('rule',), 'Rule')):
            if any(word.startswith(stem) for stem in stems):
                return canonical
        raise InvalidSelection("unknown provision unit")
    start_kind = family(match[1])
    if match[3] and family(match[3]) != start_kind:
        raise InvalidSelection("a range must use the same unit at both endpoints; use a list for separate provisions")
    return f"{start_kind} {match[2]}", f"{start_kind} {match[4]}"


def bound_passages(answer, remaining):
    """Omit complete passages that do not fit; never clip legal text mid-provision."""
    omitted = 0
    for entry in answer.get('passages', []):
        passage = entry.get('passage', {})
        size = sum(len(segment.get('text') or '') for segment in passage.get('segments', []))
        if size <= remaining:
            remaining -= size
            continue
        entry['status'] = 'omitted'
        entry['error'] = 'response text budget exceeded; request this provision separately or increase max_chars'
        entry['required_chars'] = size
        for segment in passage.get('segments', []):
            segment.pop('text', None)
        entry['text_omitted'] = True
        if answer.get('stable_id'):
            entry['retry'] = {'tool': 'get_provision', 'args': {
                'stable_id': answer['stable_id'], 'label': entry['requested'],
                'context': 0, 'original': True}}
        omitted += 1
    if omitted:
        answer['complete'] = False
        answer['text_omitted'] = True
    return remaining


def lookup_many(facade, requests, *, context=0, autofetch=False, max_chars=DEFAULT_TEXT_CHARS):
    validate_budget(max_chars)
    if not isinstance(requests, list) or not 1 <= len(requests) <= MAX_REQUESTS:
        raise InvalidSelection(f"requests must contain 1–{MAX_REQUESTS} authority requests")
    if any(not isinstance(r, dict) for r in requests):
        raise InvalidSelection("each authority request must be an object with a citation")
    total = sum(len(r.get('pincite', [])) if isinstance(r.get('pincite'), list) else 1 for r in requests)
    if total > MAX_PINPOINTS:
        raise InvalidSelection(f"a batch may request at most {MAX_PINPOINTS} provisions; split the request")
    results = []
    remaining = max_chars
    for index, request in enumerate(requests):
        try:
            allowed = {'citation', 'pincite', 'context', 'original', 'as_at'}
            extra = set(request) - allowed
            if extra:
                raise InvalidSelection(f"unknown request fields: {', '.join(sorted(extra))}")
            options = dict(request)
            options.setdefault('context', context)
            # Use a selection even for one label: batch results have one predictable
            # passages shape, while existing scalar lookup replies stay unchanged.
            if options.get('pincite') is not None and not isinstance(options['pincite'], list):
                options['pincite'] = [options['pincite']]
            answer = facade.lookup(**options, autofetch=autofetch, cited_by=False, similar=False,
                                   max_chars=MAX_TEXT_CHARS)
            if answer.get("point_in_time", {}).get("unavailable"):
                answer["complete"] = False
            # A no-pinpoint request asks only for orientation. Treat preview text as
            # a budgeted complete unit, too; do not send it after the budget is spent.
            before = remaining
            preview = answer.get('text_preview') or ''
            if len(preview) > remaining:
                answer.pop('text_preview', None)
                answer['text_omitted'] = True
                answer['complete'] = False
            else:
                remaining -= len(preview)
            remaining = bound_passages(answer, remaining)
            answer["text_chars"] = before - remaining
            answer.pop("max_chars", None)
            ok = bool(answer.get('held')) and not answer.get('error') and answer.get('complete', True)
            result = {'request_index': index, 'citation': request.get('citation'), 'request': request,
                      'status': 'ok' if ok else 'incomplete' if answer.get('held') else 'not_held',
                      'result': answer}
        except Exception as exc:
            result = {'request_index': index, 'citation': request.get('citation'), 'request': request,
                      'status': 'error', 'error': str(exc)}
        results.append(result)
    return {'results': results, 'complete': all(r['status'] == 'ok' for r in results),
            'text_chars': max_chars - remaining, 'max_chars': max_chars,
            'note': 'Selections preserve request order. Explicit range strings are inclusive. Omitted text is not a quotation.'}
