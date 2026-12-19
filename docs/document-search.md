# Document-level free-text search

For agent workflows and ten examples covering Strasbourg, UK courts and EU law,
see [Exploring large legal searches in MCP](mcp-search-navigation.md).

The unit of Boolean truth is a document: terms can occur in different stored parts
or in its searchable headings. NOT excludes a document, not a part. Each OR branch
is established independently. Counts and facets describe verified documents.

Exact quotations are case-insensitive, unstemmed and retain stopwords. Between
quoted words accept one to four whitespace/punctuation characters, including line
breaks. Joined words such as `dutyofcare` do not satisfy `"duty of care"`. This
deliberately removes the previous zero-gap regex behaviour. Body and each heading
are separate streams: a phrase cannot be manufactured by joining them.

NEAR/N is ordered: the next operand starts one to N word positions after the
previous operand ends; NEAR/1 means adjacent. Quotation ~N permits that maximum
distance between its words. Positions use the query parser's Unicode word tokens,
retain stopword positions, and span storage-part boundaries. Compound proximity
operands use their complete start/end spans. Boolean AND/NOT inside a positional
operand is rejected rather than assigned an undocumented positional meaning.

Unquoted terms and prefixes retain PostgreSQL English lexical normalization.
Relaxed quotations use normalized words and preserve stopword slots. Literal
verification never assumes that an unquoted branch was matched by another branch.
Relaxed stopword-only phrases contribute no lexical condition; use exact matching
to search them. Normalized multi-lexeme terms require all their lexemes across the
document, while positional operands must occur within one source token/span.

A pair index is a candidate filter. Only confirmed phrase sets may be subtracted
for NOT. Each index entry records the payload hash and format version; a source
is advertised ready only after a successful durable backfill. Changed payloads
invalidate their search entries. Missing readiness, stale entries, unavailable
text, and exhausted budgets are explicit failures, not empty findings. Limits
never silently truncate an intermediate Boolean set.
An individual document exceeding PostgreSQL's stripped-vector size limit fails
the build explicitly and prevents readiness; the backfill does not skip it.

Text and structural headings can change without changing immutable raw bytes.
Publication therefore also records fingerprints of the served text and segment
sidecar. Delayed writers cannot certify an older projection. Normal harvest
publication updates the document index in its document transaction; single-document
reparsing refreshes it after publishing the new projection. Other text repair
paths invalidate entries until the normal full-text reconciliation or explicit
document-search backfill refreshes them. Requests check a small readiness table
and a partial stale-entry index, without scanning corpus health.

The candidate budget is 100,000 documents. A broader expression fails explicitly
and asks for a narrower scope. This is a resource bound, not a partial-results
mode. Membership is complete before pagination, ranking or citation summaries.
Legacy cover-density ranking reads only confirmed IDs with a 1.5-second statement
budget; cancellation preserves complete results in stable document-ID order with
a note. The optional citation summary has a separate two-second statement budget
and is deferred above 5,000 matches. Neither changes counts or facets.

## Backfill and activation

Deploy writer invalidation and publication hooks before certifying a corpus that
older writers could otherwise change unnoticed. The dispatcher uses the new
evaluator when every source in the query scope is certified. During backfill,
other queries stay on the legacy route and carry a rollout note. A background
search for one exact quotation can read up to 100,000 stored bodies and their
headings directly when the requested sources bound the scope. These results
page in stable document-ID order and report the search route. When a body is
unreadable or the scan runs out of time, the reply gives verified matches, labels
counts as incomplete, and reports how much of the scope was checked. A global query
switches after global certification.

Run the durable `build-document-search` job with `sources` as a nonempty list for
a scoped build, or omit it for a global build. The admin endpoint is
`POST /jobs/build-document-search`. Set `jurisdictions` to an ordered array of
jurisdictions to build those groups first and then the rest. Set `min_free_gib`
when the app data directory and PostgreSQL share a volume. The job checks that
volume between batches and preserves its checkpoint if the reserve is reached.
The deployment setting `RAGLEX_DOCUMENT_SEARCH_PRIORITY_SOURCES` accepts a
comma-separated list of sources to certify ahead of the current checkpoint on
the next start or resume. The priority pass preserves its own source/ID cursor
and the original backfill cursor.
A supplied positive `limit` is useful for
bounded validation but cannot certify a partial source. Cancelled or failed jobs
resume by source and stable ID, advancing only after indexing the document or
recording its failure. During the coverage check the job retries missing or stale
rows behind its cursor before certifying the source. Unreadable documents and
persistent projection conflicts leave the source and global index uncertified,
while the job continues through other documents and sources. The job reports its
outstanding failure count and examples. The full worklist persists independently
of job history in `doc_search_build_failures` with `doc_id`, `source`, `error` and
`failed_at`. After repairing a document, restart the job or run a source-scoped
build to retry the work. Reconciliation removes the entry once the document is
current or no longer eligible. Global reconciliation also revisits sources that
changed after their first pass. Job-history cleanup retains
the latest completed or stopped document backfill and its checkpoint. The universe is
search-eligible documents with a legacy body index or an existing document index;
this build does not certify ingestion or extraction completeness.

Version changes invalidate readiness. Text/heading publication, payload updates,
renames and deletions maintain or invalidate derived entries. A dirty source
fails closed until refreshed. Keep the legacy positional indexes for ranking and
rollback while evaluating storage and latency; no raw documents are replaced.

Backfills and benchmarks run through durable jobs. Benchmark result membership
against an independent source-text evaluator, including cross-part Boolean,
mixed OR, negation, extraction punctuation, stopwords and proximity cases. Record
complete-result latency and storage alongside ranking separately; a top-k timing
is not an exhaustive-result benchmark.

The `benchmark-document-search` durable job accepts `phrase`,
`maximum_documents` (default 60,000), and `workers` (default four, maximum eight).
Its admin endpoint is `POST /jobs/benchmark-document-search`.
It builds all generic term/pair indexes in a disposable schema and verifies its
GIN indexes are valid before measuring. It compares the complete matched-ID set
with an independent literal regex oracle, then times ranking and the old positional
count separately. The selected corpus comes from the old body word conjunction,
so cross-part-only matches outside that corpus need the separate regression tests.
Two searches after index construction measure warm behaviour; they are not cold
cache measurements or a whole-corpus production latency guarantee. Results report
physical index storage, source-text bytes and build time as well as query time.

## Benchmark result, 9 December 2026

Job `14828add` for `"intelligence services processing"` built the generic indexes
for 43,133 eligible documents selected from the legacy three-word conjunction
(58,451 matching parts before eligibility and deduplication). The pair filter
returned 68 candidates and source verification returned exactly the independent
oracle's 65 document IDs. The two warm searches took 0.563 and 0.209 seconds,
including verification and first-page snippets. Ranking those 65 documents
took a separate 0.916 seconds. The legacy whole-corpus positional count hit its
15-second timeout without ranking.

The new index relation, including its indexes and out-of-line data, occupied
11.89 GB for 7.74 GB of source text. The four-worker benchmark took about
103 minutes end to end. These documents were selected for a specific query and
average about 179 KB of text. Their average per-document footprint and build
rate should not be used as full-corpus capacity estimates. A rollout needs a
representative estimate across sources for disk, WAL and build time, then a
complete backfill before enabling the new dispatcher for global searches.

## Pending phrase-index entries

Bulk publication can leave the body phrase GIN index with a large pending list. Every
phrase-index scan also scans that list. A ready source and a valid GIN index can
therefore still have slow candidate lookups.

The admin endpoint `POST /jobs/merge-document-phrase-index` starts a durable job that
merges pending body phrase keys into the existing index and refreshes its planner
statistics. The job reports how many pages it merged. Plan for substantial disk I/O
when the backlog is large. It can be cancelled and rerun, and keeps the stored
document projections and search coverage in place.
