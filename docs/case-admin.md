# Admin case removal and refresh

In **Admin → Maintain → Remove or refresh a case**, enter a case citation or
stable ID and choose **Find case**. Review the matched title and identity.

**Force refetch** starts a background job that fetches the publisher's case even
when RagLex already holds it. It replaces the extracted text and segments even
if the source bytes are unchanged, then refreshes citations and the text index.
A failed or empty fetch retains the held copy. Sources without an individual-case
fetch route show that limitation rather than pretending to refresh.

**Purge case… → Confirm purge** removes the matched case from the catalogue,
including its versions, attachments' catalogue entries, aliases, outgoing
citations, tags, and search/vector index entries. Citations in other documents
remain as unresolved references: those references belong to the citing source.
Purge is atomic and runs through the job system. It creates **no permanent
suppression or re-import block**; a later publisher republication can be
harvested normally.

Content-addressed filesystem objects are not deleted blindly because other
records or versions may share them. Removing their catalogue entries makes the
purged case and its originals unavailable through RagLex's reader/API.

Both preview and actions require the admin role. The API also requires the
reviewed `expected_id`, so an alias that changes between preview and confirmation
cannot silently purge another case.

## API

- `GET /api/case-admin/preview?citation=...`
- `POST /api/case-admin/action` with `citation`, `expected_id`, and
  `action` (`purge` or `refetch`). The response contains a durable `job_id`.
- `GET /api/jobs/{job_id}` reports progress and the result.

Ordinary source disappearance remains an upstream-status observation. A purge
is an explicit admin operation, not an automatic reaction to a transient 404.

## BAILII copies of EU cases

EUR-Lex is the default text for a CJEU/General Court judicial work. BAILII pages
are matched by their own ECLI or an unambiguous docket plus judicial role;
matching names alone is insufficient. A BAILII `_O` opinion must not become the
judgment in the same case. New imports preserve that role, and a later official
harvest can replace a BAILII holding rather than silently skipping it as held.

For existing copies, run the `repair-eu-case-copies` job (also exposed as MCP
maintenance operation `repair_eu_case_copies`). It defaults to an audit. Scope
`stable_ids` to a reviewed worklist; `apply: true` classifies opinions, hides
proven duplicates, and quarantines unmatched, unverified BAILII copies from ordinary
search. Original text and annotations remain available for comparison. Proven
duplicates link to the official copy, and shared ECLI identity includes their
incoming citations. `fetch_official: true`
fetches the exact missing official work before applying that preference.

For example, the live audit on 20 November 2026 found the duplicate
`euecj/2003/c10101` / `ECLI:EU:C:2003:596` (Lindqvist), and feedback #696 identified
`ECLI:EU:C:2025:928` as a BAILII opinion incorrectly typed as a judgment.
These are suitable `stable_ids` for a bounded first audit. This documents the
findings and repair path; it does not assert that a live repair has run.

The job checkpoints only completed items and accepts `after_stable_id` on resume.
A fetch failure or identity disagreement retains the original copy and leaves
an explicit failure, never a guessed match. Manual annotations on an in-place
replacement require reanchoring before the text can be replaced. The `limit`
bounds each attempt; `limit_reached` and `next_after_stable_id` identify remaining
work rather than claiming corpus-wide completion.

New imports contribute report/id aliases without storing an additional BAILII text
when a readable official copy is already held. An unmatched BAILII import is
quarantined; being absent locally is not evidence that EUR-Lex cannot supply it.
Explicit access to an unreviewed archived copy displays a provenance notice.

An exception must have a case-specific `bailii_fallback_review` in its metadata,
recorded after inspecting the actual official work/renditions. It requires
`verified: true`, an ISO `reviewed_at`, a matching `official_identifier`, checked
HTTPS `official_urls`, the exact `bailii_payload_hash`, and written `evidence`.
Accepted findings are `official_unavailable`, `official_incomplete` or
`official_extraction_defect`; quality comparisons additionally record the compared
`official_payload_hash`. The metadata validator checks that this review record is
present and bound to the copy; it does not itself prove textual quality. Do not
populate a review from length comparisons, a missing local row, or a temporary
publisher failure. A changed BAILII payload requires a new review. No exception
has been established by this policy change.

A successful official replacement clears only the BAILII-review quarantine;
unrelated maintainer exclusions and withdrawals remain effective. Existing
archived renditions are preserved rather than deleted en masse.
