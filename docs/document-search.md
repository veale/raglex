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
merges pending body and heading entries in the phrase and term indexes. It reports the
page counts separately in `cleaned_by_index` and refreshes body-key planner statistics
after a large merge. Plan for substantial disk I/O
when the backlog is large. It can be cancelled and rerun, and keeps the stored
document projections and search coverage in place.

## MCP latency investigation, 25 December 2026

An index can be current and a search can still take seconds. The PostgreSQL
document index selects candidate IDs. The service then opens the corresponding
text files, checks their hashes, verifies the query against the body and
headings, ranks the confirmed documents, and builds the result page. MCP also
prepares facets, common citations and a short-lived snapshot for larger results.

The original pending-list merge and the interactive priority changes were
already live for the baseline below. The four-phrase search found 371 candidates
and 368 matches. The previous evaluator spent about 5.7 seconds evaluating
alternatives against roughly 142 million characters. Rebuilding that same
index would leave this cost in place.

| Exact query | Verified documents | Before | After |
| --- | ---: | ---: | ---: |
| `"dark patterns" OR "deceptive design" OR "interface trompeuse" OR "manipulative Gestaltung"` | 368 | 7.732 s | 2.178 s |
| `"Kelderluik"` | 364 | 0.666 s | 0.465 s |
| `"Google Classroom" OR "Google Workspace for Education" OR "G Suite for Education"` | 89 | 1.153 s | 0.369 s |

These are individual warm observations on the same live catalogue at
`9137828` and `e20f634`. The read-only probe called `freetext_for_agent` with
three results and one passage, including ranking and hydration. It replaced
snapshot storage with a digest over sorted IDs, body hashes, offsets and
heading evidence. Each pair of digests matched. This excludes the MCP
transport and snapshot write. No production caches were flushed.

Single-key alternatives now share a GIN overlap probe. Multi-key alternatives
retain their conjunctions. Exact phrases joined only by OR use one regex
search for the first matching passage. At most four verified body reads
overlap per search. Other Boolean trees, relaxed terms and proximity still
use the document evaluator. A multi-page MCP result hydrates only the page
chosen from its verified snapshot.

The same four-phrase query through the connected MCP client took about
7.1 seconds on the first call after each of two service restarts and
2.7 to 4.2 seconds on repeat. Each returned 368 matches. One first call
fell back to citation order when positional ranking exceeded its budget.
Both repeats ranked by relevance. During a separate first request for
`"Kelderluik"`, positional ranking also exceeded its budget while all 364
matches were available. Always inspect both `match_complete` and
`ranking_status`. These samples do not establish a percentile or cold-cache
guarantee.

On 26 December, with the GIN merge and the daily title backfill running
together, the same MCP call on `c9a1961` took 13.2 and 6.1 seconds. Both
returned all 368 matches in citation order. A third call after the title
scan, with the merge still active, took 3.5 seconds and ranked all 368 by
relevance. Cache state changed between calls too. These observations show
the range a reader can encounter, without isolating the cost of either job.

Background work yields at batch boundaries. A running PostgreSQL
`gin_clean_pending_list` call continues while readers are active. The shared
search heartbeat should age out within three seconds of the last reader.
An idle MCP `subscriptions/listen` POST previously kept it alive for minutes
and held up the citation sweep. The middleware now ignores that method while
retaining priority for tool calls, including older clients without a method
header.

### Operational checks

1. Check index scope certification, stale entries and the pending list
   separately. With `pgstattuple` installed, the pending page count is
   available from `SELECT * FROM pgstatginindex('doc_search_body_keys_idx')`.
   Current upkeep triggers at 8,192 pending body-key pages or 512 pages on
   any of the other three GIN indexes. All four get checked for a backlog
   of 65,536 pages. The merge session uses a 256 MiB maintenance memory
   budget to make progress in smaller batches. Preserve any explicit
   operator settings on the indexes.
2. Inspect active SQL while reproducing a slow request. At startup two
   dashboard queries counted the entire citation graph concurrently while a
   taxonomy scan and jurisdiction drill queries competed for the same disk.
   Startup now warms only the homepage roll-up. The two dashboards share
   their count on demand. First visits to other panels can show a loading
   state while their data is computed.
3. Measure candidate selection, body reads and verification, ranking, citation
   summaries and page rendering separately. Compare first and repeated MCP
   requests with the same arguments and include result counts and any warnings.
   Record concurrent imports, merges and sweeps. Use the durable benchmark for
   longer runs.
4. For persistent cold-read latency, benchmark an isolated copy of representative
   tables and text on native storage and a block-backed container volume. Compare
   random 8 KiB reads and end-to-end search latency under the same write load.
   Validate a restore and rebuild platform-dependent indexes before considering
   any migration. Keep the serving database in place during the comparison.

`search` has a separate title and identifier path with a body fallback.
Short German dockets can contain too few selective title trigrams. The supported
BGH and BVerfG forms now use ECLI candidates and verify docket numbers and dates
against the official metadata. Several decisions can share a docket.

`lookup` and `citing_documents` skip the web reader's inherited-provision
panel. With citations enabled, `cited_by_count_basis` distinguishes the direct
and version-family count from the authority roll-up used for heavily cited
documents. Mapped provisions of other instruments remain in the web reader.

All four document GIN indexes participate in the same insert. During the
release, a writer spent over 80 seconds in a document upsert while the term
index had 517 pending pages. That list fell to 78 pages when the insert
finished. Deferring cleanup on the body-key index alone left this stall
possible. The durable upkeep job now drains all four lists, even when a term
or heading list triggered it.

Use `POST /jobs/prepare-search-indexes` to install the source/date index on a
PostgreSQL deployment. A source-only listing requests the newest documents
by effective date and stable ID. The old plan filtered a global date index
until it had enough rows from that source. On the production source used by
the EU title backfill, this timed out at 180 seconds. The partial index
`documents_search_source_date_idx` starts with the source and orders only
its eligible rows. It is built concurrently outside API startup.

On 25 December the online job completed and the planner used this index for
the 500-row EU listing. With 231 shared-buffer hits and 234 blocks read,
PostgreSQL reported 22.7 ms of execution time using
`documents_search_source_date_idx`. This measures the listing only.
The scheduler now runs the whole-database planner refresh as a separate
maintenance job at 02:00 UTC by default. The previous inline `ANALYZE` hit the
three-minute request timeout after a restart. The background job has the
maintenance timeout and reports its own failure without aborting the tick.

The hybrid retrieval path also uses PostgreSQL full-text search over embedding
chunks. This is independent of the document phrase index. Its keyword query
previously ordered by fields from an unrelated table alias and hid the SQL
failure as an empty list. To exercise both PostgreSQL test paths, supply
`RAGLEX_TEST_POSTGRES_DSN` for disposable schemas and `RAGLEX_TEST_PG_URL` for a
**separate disposable database**. The latter suite drops and recreates tables.

### Follow-up measurements

- Record separate durations for queueing, candidate SQL, file verification,
  ranking and page rendering alongside candidate count, text volume and
  ranking fallback. Keep raw legal queries and document content out of
  operational metrics. Compare medians and the 95th percentile by query type
  before changing timeout budgets.
- Check the next scheduled merge, planner refresh and authority rebuild for
  completion and peak disk use. A successful lookup cannot establish that
  these longer maintenance runs have completed.
- Treat historical data corrections separately. New grammars prevent new
  misclassifications. Repairing existing links requires a scoped audit and
  re-extraction with provenance, especially for conflicting report pages and
  numbered EDPB decisions. The search changes leave the historical graph intact.

### Editing a searchable title

After the source/date index unblocked EU title enrichment, the first successful
pass changed 11 titles. The invalidation trigger marked each document stale.
Global queries then failed their readiness check until those projections were
republished. All 11 were verified against the held text and segment labels
and refreshed. The article bodies and citation links were unchanged.

Use `Catalogue.update_document_fields` for title corrections. It locks the
document and its existing search row in publication order. When the body is
current it replaces the title in both heading indexes in the same transaction.
A failed heading write rolls back the title change. An already-stale body
stays stale. Direct SQL edits still trigger invalidation and require explicit
reconciliation. Check `doc_search_index` for rows whose version differs from the
current format when a previously working global search starts reporting that
a payload needs refresh.

### Oversized term vocabularies

PostgreSQL 16 can accept a positionless vector created with
`array_to_tsvector` whose total lexeme bytes exceed the 20-bit offset
limit. A later text dump can report invalid UTF-8 and a binary restore can
reject the vector. Affected documents in the December migration included
very large guidance records. Their stored bodies, phrase keys and individual
positional vectors were readable.

The writer measures distinct lexeme bytes before aggregation. For an
oversized stream, `doc_search_term_parts` keeps the fragment vectors and the
parent's corresponding term field is empty. Each term can match any part.
The same predicate is used for positive, negative, prefix and mixed queries.
The original phrase keys and text verification path are unchanged. Heading
edits replace only the heading fragments. A rename or deletion cascades from
the document search row.

Migrate the term fragments with the parent rows. If a backup excludes
`doc_search_*`, regenerate them together. The single-row Myriad pilot CSV
cannot carry additional vectors. The exporter flags a document that needs a
local build rather than exporting incomplete search data. Previously stored
normal search rows remain valid.

### Weekly exports and live citation lookups

A full Static exports bundle rebuild also prepares two partial PostgreSQL
indexes for the configured instruments, their identities, and their
consolidation bases. It publishes the full export before preparing the indexes.
A render-only run reuses the export payload and leaves the indexes alone.
Unchanged coverage reuses the existing indexes. Changed coverage builds the
replacement online before retiring the old pair. The
`prepare-export-citation-indexes` job can prepare the same coverage without
republishing the bundle.

The indexes hold bounded normalized pinpoint keys. PostgreSQL maintains them
when any citation is added, corrected, resolved or removed, including a change
to a citation in an older document. Lookups still apply the live anchor-family,
evidence, consolidation, and ranking rules. An export subset does not constrain
live coverage, and an unavailable index leaves the original query available.

The browser submits full-text searches to the bounded search worker and polls
using a private result token. The browser shows whether the request is queued
or searching and can receive a complete result after the synchronous API's
15-second budget. The worker has a five-minute search budget and reports a
timeout as an incomplete request if it still cannot complete. The synchronous
API remains available to existing callers.

### Literal phrases with a year filter

A year filter can lead PostgreSQL to scan documents by date and source, then
probe the search table once for every document in that scope. For a selective
literal phrase, reading the phrase GIN indexes first can do much less work.

For a single exact phrase with a year filter, a small document scope is tested
directly by ID. Larger scopes can use a bounded, materialized set of phrase
candidates before the date and source join. The scope, payload
and search-exclusion checks still apply before the result limit. A common phrase
that exceeds the probe limit, or a probe that hits its short statement timeout,
returns to the ordinary plan with the remaining budget. The probe limit never
becomes a result limit.

On 28 December, the ordinary plan for `"gerechtvaardigd belang"` in Dutch
Rechtspraak decisions from 2025 hit an eight-second benchmark deadline. The
new plan returned all 290 matches in 0.66–0.75 seconds across three same-host
runs. The IDs matched an independent date filter over the complete all-years
result. These were live-catalogue probes without cache eviction.
