"""Document truth must not depend on stored part boundaries or another OR branch."""
from hashlib import sha256

import pytest

from raglex.fulltext.query import _WORD_CHARS, parse
from raglex.fulltext.index import find_literal
from raglex.fulltext.document import evaluate, evaluate_adjacent_phrase, evaluate_term_near, literal_keys, phrase_keys
from raglex.fulltext.search_documents import _verified_text


def result(query, text, terms=None, **kwargs):
    return evaluate(parse(query), [text], terms or {}, **kwargs)


def test_mixed_or_does_not_inherit_the_other_branchs_stemmed_match():
    from raglex.fulltext.index import verify
    from raglex.storage.catalogue import FtsQueryError
    with pytest.raises(FtsQueryError, match='missing term evidence'):
        verify('There were duties of care.', parse('"duty of care" OR negligence'))
    assert verify('There were duties of care.', parse('"duty of care" OR negligence'),
                  membership={'negligence': False}) is None
    assert not result('"duty of care" OR negligence', 'There were duties of care.',
                      {'negligence': False}).matched
    assert result('"duty of care" OR negligence', 'There was negligence.',
                  {'negligence': True}).matched


def test_boolean_truth_is_for_the_whole_document():
    text = 'negligence\n\n' + 'unrelated ' * 10000 + '\n\ndamages'
    assert result('negligence AND damages', text,
                  {'negligence': True, 'damages': True}).matched
    assert not result('negligence AND NOT damages', text,
                      {'negligence': True, 'damages': True}).matched


def test_phrase_and_pairs_cross_any_storage_boundary():
    text = 'A duty\n\nof care arises.'
    assert result('"duty of care"', text).matched
    assert set(phrase_keys(parse('"duty of care"').node)) <= set(literal_keys([text]))


def test_pairs_do_not_prove_a_phrase_or_justify_excluding_a_document():
    text = 'duty of something. provision of care.'
    assert set(phrase_keys(parse('"duty of care"').node)) <= set(literal_keys([text]))
    assert not result('"duty of care"', text).matched
    assert result('negligence AND NOT "duty of care"', text,
                  {'negligence': True}).matched


@pytest.mark.parametrize('text', ['duty of care', 'duty\nof care', 'duty-of-care',
                                 'duty  of   care', 'DUTY OF CARE', 'duty\u0345of care'])
def test_literal_pair_candidates_include_every_accepted_extraction_gap(text):
    phrase = parse('"duty of care"').node
    assert find_literal(text, phrase) is not None
    assert set(phrase_keys(phrase)) <= set(literal_keys([text]))


def test_joined_words_are_not_an_exact_quotation():
    assert not result('"duty of care"', 'dutyofcare').matched


def test_literal_location_preserves_unicode_offsets_and_word_boundaries():
    phrase = parse('"care"').node
    assert find_literal('ß took care', phrase) == 7
    assert find_literal('_care', phrase) is None
    assert find_literal('straße', parse('"strasse"').node) is None
    assert find_literal('duty of care', parse('"duty care"~2').node) == 0


def test_invalid_positions_are_rejected_even_in_a_short_circuited_branch():
    from raglex.storage.catalogue import FtsQueryError
    with pytest.raises(FtsQueryError, match='positional operands'):
        result('negligence OR ((duty AND care) NEAR/2 breach)', '', {'negligence': True})


def test_stopword_only_phrase_is_a_real_literal_search():
    assert result('"of the"', 'the title of the act').matched
    assert set(phrase_keys(parse('"of the"').node)) <= set(literal_keys(['of the']))


def test_no_phrase_is_manufactured_between_body_and_a_heading():
    assert not evaluate(parse('"duty of care"'), ['duty of', 'care'], {}).matched


def test_slop_is_bounded_per_gap_and_preserves_overlapping_occurrences():
    assert result('"duty care"~2', 'duty of care').matched
    assert not result('"duty care"~1', 'duty of care').matched
    assert not result('"duty care"~2', 'duty and further care').matched
    assert result('"a a"~2 NEAR/1 "b"', 'a a a b').matched


def test_proximity_uses_whole_text_and_checks_order_and_distance():
    words = {'negligence': {'neglig'}, 'damages': {'damag'}, 'caused': {'caus'}}
    assert result('negligence NEAR/2 damages', 'negligence\n\ncaused damages',
                  {'negligence': True, 'damages': True}, lexemes=words).matched
    assert not result('negligence NEAR/1 damages', 'negligence caused damages',
                      {'negligence': True, 'damages': True}, lexemes=words).matched
    assert not result('negligence NEAR/2 damages', 'damages caused negligence',
                      {'negligence': True, 'damages': True}, lexemes=words).matched


def test_compound_proximity_uses_phrase_ends_and_preserves_or_branches():
    assert result('"duty of care" NEAR/2 "serious breach"',
                  'duty of care and serious breach').matched
    assert not result('"duty of care" NEAR/1 "serious breach"',
                      'duty of care and serious breach').matched
    assert result('"a a" NEAR/1 "b"', 'a a a b').matched


def test_near_cannot_be_proved_by_membership_in_different_streams():
    assert not evaluate(parse('"duty of care" NEAR/2 breach'),
                        ['duty of care', 'breach'], {'breach': True},
                        lexemes={'breach': {'breach'}}).matched


def test_prefix_membership_and_proximity_use_the_same_stems():
    assert result('neglig* NEAR/1 damages', 'negligently damages',
                  {'neglig*': True, 'damages': True},
                  lexemes={'neglig': {'neglig'}, 'negligently': {'neglig'},
                           'damages': {'damag'}}).matched


@pytest.mark.parametrize('query, streams', [
    ('negligence NEAR/2 damages', ['negligently 765/2008 damages and negligence damages', 'negligence damages']),
    ('negligence NEAR/1 damages', ['negligence 765/2008 damages', 'negligently damages']),
    ('neglig* NEAR/2 damages', ['damages through negligence', 'damages']),
    ('neglig* NEAR/2 damages', ['negligently through damages']),
    ('damages NEAR/2 damages', ['damages', 'damages damages damages']),
])
def test_term_near_fast_path_preserves_general_evidence(query, streams):
    parsed = parse(query)
    tokens = [_WORD_CHARS.findall(text) for text in streams]
    words = set().union(*tokens)
    lexemes = {w: [w] for w in words}
    lexemes.update(negligence=['neglig'], negligently=['neglig'],
                   damages=['damag'], neglig=['neglig'])
    assert evaluate_term_near(parsed.node, streams, tokens, words, lexemes, float('inf')) == (
        evaluate(parsed, streams, {}, lexemes=lexemes))


@pytest.mark.parametrize('query, streams', [
    ('"right to an effective remedy"', ['Rights for any effective remedies. Right to an effective remedy.']),
    ('"right to an effective remedy"', ['Right to an effective', 'remedy', 'Rights to an effective remedy']),
    ('"the right"', ['Rights', 'such rights and the right']),
    ('"right to right"', ['Right to rights to right']),
    ('"right to right"', ['Rights rights']),
])
def test_adjacent_stemmed_phrase_preserves_general_evidence(query, streams):
    parsed = parse(query, exact=False)
    tokens = [_WORD_CHARS.findall(text) for text in streams]
    words = set().union(*tokens)
    lexemes = {word: [word.lower()] for word in words | set(parsed.node.words)}
    lexemes.update(to=[], an=[], the=[], right=['right'], rights=['right'], Right=['right'],
                   Rights=['right'], remedy=['remedi'], remedies=['remedi'])
    assert evaluate_adjacent_phrase(parsed.node, streams, tokens, words, lexemes, float('inf')) == (
        evaluate(parsed, streams, {}, lexemes=lexemes))


@pytest.mark.parametrize('raw, indexed, expected', [
    ('One\x92s rights', 'One’s rights', 'One’s rights'),
    ('One\x92s\r\nrights', 'One’s\nrights', 'One’s\nrights'),
    ('One\x92s rights', 'Someone else’s rights', None),
])
def test_legacy_punctuation_is_only_repaired_when_the_hash_agrees(raw, indexed, expected):
    class Text:
        def get(self, _payload, *, preserve_newlines):
            assert preserve_newlines
            return raw

    assert _verified_text(Text(), 'payload', sha256(indexed.encode()).hexdigest()) == expected
