# Retrieving selected provisions as an agent

`lookup` accepts a separate selection of articles, recitals, sections or paragraphs:

```json
{
  "citation": "GDPR",
  "pincite": ["Article 6", "Recital 41", "Recital 45"],
  "context": 0,
  "cited_by": false,
  "similar": false
}
```

This returns authority metadata, citation and source URL once, then an ordered
`passages` array. Each entry has `requested`, `status` and `passage` (with structural
labels, focus flags, text, offsets and heading path), or an `error`. `complete` means
that every requested selection was returned successfully, not that the whole law
was returned. Inspect per-entry statuses rather than treating `held=true` as proof
that all requested provisions were found.

For a list, context defaults to zero and citing/similar expansions default to false.
Scalar lookups retain their existing defaults and `passage` reply shape. An integer
is a paragraph number. Lists always select separate units: `[31,34]` retrieves
paragraphs 31 and 34. For the intervening text, use the explicit range string
`"[31]-[34]"`. Legislative ranges such as `"Articles 6-8"`, `"Recitals 41-45"` and
`"Sections 10-12"` are inclusive. Missing or reversed endpoints fail explicitly.
For legislative range citation counts, request each article separately; a single
anchor's count must never be presented as the count for an entire range.

This changes the old lookup behaviour that interpreted any two-element array as
range endpoints. Existing calls intending a range should use a range string. The
singular `citing_documents.anchor` retains its legacy paragraph-array wire handling.

## Several authorities in one call

Use the first-class `lookup_many` tool:

```json
{
  "requests": [
    {
      "citation": "GDPR",
      "pincite": ["Article 6", "Recital 41", "Recital 45"]
    },
    {
      "citation": "ukpga/2018/12",
      "pincite": ["Section 10", "Section 45"]
    }
  ],
  "context": 0,
  "autofetch": false,
  "max_chars": 60000
}
```

Each authority is resolved once and its body/segments are loaded once per selection.
Put all provisions from the same authority in one request. Requests can individually
override `context`, `original` or `as_at`. Current consolidation selection and inherited
recital provenance work just as for scalar lookup. Explicit dated ids remain dated;
`original=true` reads the original act. An unavailable historical version is reported
as incomplete, even when the existing lookup fallback supplies current text.

The reply preserves request order and includes `request_index`, the input `request`,
`status` and `result` (or `error`). A missing authority, source failure or missing
provision leaves other successes intact. `not_held` means no authority was returned,
not that the authority does not exist at its publisher. Per-provision `not_found`
means the label could not be located in the held text. `parent_only` retains the
existing warning that a requested subdivision was not found in its parent provision.

Batch defaults are lean: no citing/similar expansions, zero neighbouring segments,
and no network fetching. Set `autofetch=true` explicitly when missing authorities
should be fetched. Omit `pincite` for an authority preview instead of provision text.
At most 20 authority requests and 50 provision selectors are accepted in one batch.

## Complete quotes and response budgets

`max_chars` bounds quoted text across the entire batch, excluding metadata. It
ranges from 2,000 to 120,000 characters and defaults to 60,000. A passage is either
returned in full (including requested context) or explicitly marked `omitted`, with
`required_chars`, offsets and a `retry` tool call. Smaller later passages may still
fit. Text is never silently cut mid-provision. The aggregate and affected request
are marked incomplete. Raising the budget, reducing context or retrying that unit
separately are all explicit choices. For an unusually large unit, use
`get_document_body(offset=…, limit=…)` to read windows and respect its truncation flags.

The existing `get_provision` tool also accepts a label list for already-resolved
stable ids, with the same selection shape and text budgeting. It returns
`read_target` provenance. Single-label behaviour remains unchanged. Missing-label
help is shared once per authority rather than repeated for every failed selector.

## Verified release

Deployed as `raglex:agent-retrieval-20261117`, source revision
`307f511f721734685a53ee50de174e93e1e4d4c5`. The full Python suite passed **3,228 tests,
113 skipped**, with no failures. The routing unit test now mocks publisher resolution
as intended; separate CELLAR failure tests retain source-error coverage.

Direct dispatch through the deployed MCP server verified the exact GDPR selection:
Article 6, Recital 41 and Recital 45 all returned `ok`, totalling 6,299 text characters.
A single `lookup_many` call also returned UK DPA Sections 10 and 45 (5,405 characters),
while its intentional GDPR Article 99999 miss remained independently `incomplete`.
The registered server advertises 20 tools, including `lookup_many`.

Clients that cached the previous tool definitions must refresh/reconnect the RagLex
connector. A stale string-only `pincite` schema can reject an array before it reaches
the server and will not yet advertise `lookup_many`. Scalar calls still work with
that old schema; this client-side validation is distinct from provision retrieval.

## Citer dates and paragraph lists

A citer's `date` may contain a year only (`"2026"`). Check `date_precision`
(`day`, `month`, `year`, `unknown`), `date_inferred` and `date_provenance` before
using it as an exact judgment date. `effective_date` is an internal indexed sort
key: an ECLI-only year may be represented there as 31 December. That is not the
day of judgment. Within a year, chronology involving year-only records is unknown.
Genuine publisher-supplied dates of 31 December retain day precision.

`citing_documents(anchor="[68]-[73]")` matches stored paragraph lists as well as
ranges: `para 69 and 70`, `paras 60, 69`, and `para 69–70` all overlap it. A list
is a union, so `para 69 and 90` does not imply a citation to paragraphs 70–89.
This retrieves existing pinpoint evidence; it does not invent pinpoints for
citers whose stored references have none. The response retains its coverage
warning and counts of pinpointed/unpinpointed citers.
