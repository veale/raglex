"""The completeness contract every RagLex tool reply carries.

RagLex's failures are rarely errors. They are replies that LOOK whole: a citer list cut
at a row cap, a judgment windowed at paragraph 140 that reads as though it ended there,
a search total that is really a lower bound because the candidate budget ran out. Each
of those once existed as a prose ``note`` — and a note is advice a reader may skip,
paraphrase away, or never see when the client renders only structured content.

So completeness is a FIELD, published in every tool's ``outputSchema`` and required:

* ``complete`` — false whenever this reply is known to be missing something the caller
  asked for. True means "nothing is known to be missing", never "proven exhaustive".
* ``gaps`` — one entry per known omission: WHERE in the reply, WHY, and the call that
  gets the rest. Empty exactly when ``complete`` is true.

Paging is not a gap: a reply that says ``has_more`` and gives the next offset has
described the whole answer honestly. A gap is something the reply would otherwise let
the caller believe — the total, the text, the list — that is not so.

The auditors below read signals the facade already emits. They are deliberately
conservative in one direction: a signal they do not recognise produces no gap, so the
guarantee is only as good as the facade's own flags. That is why the facade's flags are
data (``truncated``, ``is_floor``, ``status``) and not sentences.

Replies also leave as COMPACT JSON. The SDK's default text rendering is indented two
spaces, which on a 60 kB citer page is several thousand tokens of whitespace the model
pays for and reads nothing from.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from mcp.types import CallToolResult, ContentBlock, TextContent


# -- the schema ----------------------------------------------------------------
class Gap(BaseModel):
    """One known omission in a reply."""
    model_config = ConfigDict(extra="forbid")
    where: str = Field(description="The part of the reply that is incomplete, e.g. 'total', "
                                   "'text', 'results', 'passages[2]'.")
    reason: str = Field(description="What is missing and why, in one sentence.")
    remedy: str | None = Field(default=None, description="The call that gets the rest, "
                                                         "when there is one.")


_COMPLETE_DOC = ("False whenever this reply is KNOWN to be missing part of what was asked "
                 "for (a capped list, a windowed text, a lower-bound total, an unresolved "
                 "provision). True means nothing is known to be missing — not that the "
                 "corpus is exhaustive. Read `gaps` before relying on a count or quoting text.")
_GAPS_DOC = "Every known omission, with where it is, why, and how to get the rest."


class Reply(BaseModel):
    """Fields every RagLex tool reply carries. Tool-specific fields are declared on the
    subclasses; anything else the facade returns passes through (``extra='allow'``), so a
    new facade field never breaks a reply — it simply is not yet described."""
    model_config = ConfigDict(extra="allow")
    complete: bool = Field(description=_COMPLETE_DOC)
    gaps: list[Gap] = Field(description=_GAPS_DOC)
    error: str | None = Field(default=None, description="Present when the request was "
                              "refused or failed. An error is never an empty result: "
                              "it says nothing about what the corpus holds.")


def _opt(desc: str) -> Any:
    return Field(default=None, description=desc)


class ListReply(Reply):
    """A reply whose payload is a list, kept under ``result`` — the key the SDK itself
    uses for a list-returning tool, so a client that read ``result`` before still does."""
    result: list[dict] = Field(default_factory=list, description="The rows.")


class SearchReply(Reply):
    task_id: str | None = _opt("Handle for search_result when the search runs in the background.")
    query: str | None = _opt("The query as received.")
    results: list[dict] | None = _opt("Matching documents, best first.")
    total_shown: int | None = _opt("How many rows are in `results`.")


class SearchFacetValue(BaseModel):
    label: str
    count: int
    filters: dict[str, str | int] = Field(description="Arguments for the refine tool's filters object.")


class SearchBreakdown(BaseModel):
    values: list[SearchFacetValue]
    missing: int = Field(description="Matching documents without a value for this facet.")
    next_offset: int | None = Field(description="Next offset for this facet, passed as facet_offset.")


class SearchFacetPage(SearchBreakdown):
    facet: str


class SearchShortlistItem(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: str
    reasons: list[Literal["relevance", "most_cited", "recent", "court_example", "matching_example"]]


class SearchTextReply(Reply):
    task_id: str | None = _opt("Handle for search_result when the search runs in the background.")
    offset: int | None = _opt("Offset of this page in the selected order.")
    next_offset: int | None = _opt("Offset to request for the next page, when available.")
    query: str | None = _opt("The query as received.")
    exact: bool | None = _opt("Whether quoted phrases were matched literally.")
    total: int | None = _opt("Documents matching. A LOWER BOUND when `truncated` is true.")
    truncated: bool | None = _opt("More documents matched than the candidate budget "
                                  "could verify; `total` and `facets` then describe only "
                                  "the verified part.")
    shown: int | None = _opt("Rows in `items`.")
    items: list[dict] | None = _opt("The page of matching documents with passages.")
    facets: dict | None = _opt("Counts over the whole result set, keyed by filter name.")
    commonly_cited: list[dict] | None = _opt("Authorities the matching documents cite "
                                             "in common.")
    match_complete: bool | None = _opt("Whether the match count covers the requested indexed scope.")
    ranking_status: str | None = _opt("Whether relevance ranking was available for the verified set.")
    order: str | None = _opt("The order actually used for this page.")
    shortlist: list[SearchShortlistItem] | None = _opt("Starting points with a passage and a reason for each selection.")
    result_set_id: str | None = _opt("Temporary handle for search_text_refine over the same matches.")
    result_set_ttl_seconds: int | None = _opt("How long the handle is valid when first issued.")
    applied_filters: dict | None = _opt("Filters applied to this result set page.")
    breakdowns: dict[str, SearchBreakdown] | None = _opt("Counted facets for the current matches.")
    facet_page: SearchFacetPage | None = _opt("More values of a requested facet, with pagination.")
    cited_provisions: list[SearchFacetValue] | None = _opt("Stored citation pinpoints for the selected authority.")
    citation_summary_status: str | None = _opt("Whether citation facets were available for this scope.")


FacetChoice = str | Annotated[list[str], Field(min_length=1, max_length=12)]


class SearchTextFilters(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    jurisdiction: FacetChoice | None = _opt("RagLex jurisdiction or ISO code.")
    source: FacetChoice | None = _opt("Exact source keys.")
    doc_type: FacetChoice | None = _opt("Stored document types, such as judgment, opinion or legislation.")
    court: FacetChoice | None = _opt("Stored court keys. Pair with source when supplied by the breakdown.")
    language: FacetChoice | None = _opt("Language code of the stored text.")
    legal_area: FacetChoice | None = _opt("Publisher's area of law, such as Rechtspraak's rechtsgebied.")
    court_branch: FacetChoice | None = _opt("Court branch as recorded in the source.")
    court_level: FacetChoice | None = _opt("Court level as recorded in the source.")
    court_region: FacetChoice | None = _opt("Region recorded by the source for the court or decision.")
    formation: FacetChoice | None = _opt("Recorded chamber, panel or decision formation.")
    decision_form: FacetChoice | None = _opt("Publisher's document or decision form.")
    outcome: FacetChoice | None = _opt("Publisher's recorded outcome, such as a French solution.")
    publication: FacetChoice | None = _opt("Recorded publication designation.")
    case_category: FacetChoice | None = _opt("Category supplied by the case publisher.")
    collection: FacetChoice | None = _opt("Publisher's named collection or fund.")
    procedure: FacetChoice | None = _opt("Procedure as recorded by the source.")
    precedential_weight: FacetChoice | None = _opt("Publisher's recorded precedential designation.")
    year_from: int | None = Field(default=None, ge=1, le=9999)
    year_to: int | None = Field(default=None, ge=1, le=9999)
    cites: str | None = _opt("Stable ID of a resolved cited authority, from lookup or commonly_cited.")
    cites_pinpoint: str | None = _opt("Stored pinpoint of cites, as returned by cited_provisions.")
    hudoc_respondent: FacetChoice | None = _opt("HUDOC respondent codes, such as GBR.")
    hudoc_branch: FacetChoice | None = _opt("HUDOC branches, such as CHAMBER or COMMITTEE.")
    hudoc_type: FacetChoice | None = _opt("HUDOC document type codes, such as HEJUD or HEDEC.")
    hudoc_importance: FacetChoice | None = _opt("Publisher's HUDOC importance values.")
    hudoc_article: FacetChoice | None = _opt("HUDOC Convention provision codes, such as 8 or 6-1.")
    hudoc_violation: FacetChoice | None = _opt("HUDOC provision codes with a recorded violation.")
    hudoc_nonviolation: FacetChoice | None = _opt("HUDOC provision codes with a recorded non-violation.")
    eu_version: Literal["base_act", "consolidation"] | None = _opt("Form of the EU legislative rendition.")
    eu_referring_court: FacetChoice | None = _opt("Referring court names expressly recorded in the EU source.")
    eu_advocate_general: FacetChoice | None = _opt("Advocate General names expressly recorded in the EU source.")


class WithinDocumentReply(Reply):
    stable_id: str | None = _opt("The document searched.")
    items: list[dict] | None = _opt("Individual document replies for a batch of stable IDs.")
    matched: bool | None = _opt("Whether the query occurs in the served body.")
    total: int | None = _opt("Every matching passage in the document.")
    matches: list[dict] | None = _opt("This page of matches, with offsets and anchors.")


class HoldingsReply(Reply):
    jurisdictions: list[dict] | None = _opt("Per-jurisdiction holdings.")
    warming: bool | None = _opt("True while counts are still being computed.")


class LookupReply(Reply):
    held: bool | None = _opt("Whether the corpus holds the authority.")
    stable_id: str | None = _opt("RagLex id of the resolved authority.")
    title: str | None = _opt("Document title.")
    payload_hash: str | None = _opt("Hash of the exact text version served — pin a "
                                    "quotation to it via the raglex://version link.")
    text_preview: str | None = _opt("A short preview; see `preview_truncated`.")
    preview_truncated: bool | None = _opt("The preview stops before the end of the text.")
    passage: dict | None = _opt("The pincited provision, when one was asked for.")
    passages: list[dict] | None = _opt("Several pincited provisions, each with a status.")
    ambiguous: bool | None = _opt("The citation identifies several authorities.")
    candidates: list[dict] | None = _opt("The authorities it could mean.")


class LookupManyReply(Reply):
    results: list[dict] | None = _opt("One entry per request, in request order, each "
                                      "with its own status.")


class CitingReply(Reply):
    target: str | None = _opt("The cited authority.")
    provision: str | None = _opt("The provision the list is pinned to, if any.")
    total: int | None = _opt("Distinct citing documents (whole set, not the page).")
    is_floor: bool | None = _opt("The total counts only citations that pinpoint the "
                                 "provision, so it is a minimum.")
    has_more: bool | None = _opt("More rows exist past this page.")
    results: list[dict] | None = _opt("This page of citing documents.")
    facets: dict | None = _opt("Counts over the whole citing set.")


class DocumentReply(Reply):
    document: dict | None = _opt("Document metadata.")
    relations_total: int | None = _opt("Everything this document cites.")
    incoming_total: int | None = _opt("Everything citing this document.")


class BodyReply(Reply):
    text: str | None = _opt("The text window.")
    truncated: bool | None = _opt("Text is missing from the end of this window.")
    text_chars: int | None = _opt("Length of the whole document.")
    char_range: list[int] | None = _opt("[start, end) of the text returned.")
    payload_hash: str | None = _opt("Hash of the exact text version served.")


class ProvisionReply(Reply):
    stable_id: str | None = _opt("The document.")
    segments: list[dict] | None = _opt("The provision and its context segments.")
    passages: list[dict] | None = _opt("For a label list: one entry per label with status.")
    candidates: list[dict] | None = _opt("Offsets and previews for repeated paragraph labels.")


class StatusReply(Reply):
    status: str | None = _opt("Normalised currency status.")
    degraded: bool | None = _opt("In-force is inferred from the absence of recorded "
                                 "changes, not confirmed.")
    text_contradicts_metadata: bool | None = _opt("The served text shows amendments "
                                                  "the metadata does not record.")


class GraphReply(Reply):
    focus: str | None = _opt("The document at the centre.")
    neighbours: list[dict] | None = _opt("One row per neighbour, relationship, direction.")


class RelatedReply(Reply):
    co_cited: list[dict] | None = _opt("Most often cited together with this document.")
    coupled: list[dict] | None = _opt("Rely on the same authorities.")


class CitatorReply(Reply):
    stable_id: str | None = _opt("The authority.")
    cited_by: dict | None = _opt("Citation volume.")


class PreparatoryReply(Reply):
    target: str | None = _opt("The item.")
    count: int | None = _opt("Preparatory documents linked.")
    documents: list[dict] | None = _opt("The documents with their citing passages.")


class FeedbackReply(Reply):
    pass


class MaintenanceReply(Reply):
    pass


MODELS: dict[str, type[Reply]] = {
    "search": SearchReply, "search_text": SearchTextReply, "search_text_refine": SearchTextReply,
    "search_within_document": WithinDocumentReply, "search_coverage": HoldingsReply,
    "overview": HoldingsReply, "report_feedback": FeedbackReply,
    "jurisdictions": ListReply, "lookup": LookupReply, "lookup_many": LookupManyReply,
    "citing_documents": CitingReply, "list_documents": ListReply,
    "get_document": DocumentReply, "preparatory_documents": PreparatoryReply,
    "get_document_body": BodyReply, "get_provision": ProvisionReply,
    "graph_neighbours": GraphReply, "related_documents": RelatedReply,
    "legislative_status": StatusReply, "citator": CitatorReply,
    "maintenance": MaintenanceReply,
}


# -- the auditors ----------------------------------------------------------------
Audit = Callable[[dict, dict], Iterable[Gap]]
AUDITS: dict[str, Audit] = {}


def audits(*names: str):
    def register(fn: Audit) -> Audit:
        for name in names:
            AUDITS[name] = fn
        return fn
    return register


def _generic(result: dict) -> Iterable[Gap]:
    """Signals any reply can carry, whatever tool produced it."""
    if isinstance(result.get("error"), str) and result["error"]:
        yield Gap(where="reply", reason=result["error"],
                  remedy=result.get("hint") if isinstance(result.get("hint"), str) else None)
    if result.get("timed_out"):
        yield Gap(where="reply", reason="the query ran out of its time budget, so no "
                  "complete answer exists", remedy="narrow the query or add filters")
    if result.get("warming"):
        yield Gap(where="counts", reason="counts are still being computed; these figures "
                  "may be partial", remedy="call again shortly")


def _passage_gaps(entries: Any, where: str) -> Iterable[Gap]:
    """Per-provision statuses: anything other than ``ok`` is a provision the caller asked
    for and did not get, whatever the rest of the reply contains."""
    for i, entry in enumerate(entries or []):
        if not isinstance(entry, dict):
            continue
        status = entry.get("status")
        if status in (None, "ok"):
            continue
        label = entry.get("requested") or entry.get("citation") or i
        reason = {
            "not_found": f"{label!r} is not a provision of this document",
            "parent_only": f"{label!r} resolved only to its parent provision, not exactly",
            "omitted": f"{label!r} did not fit the max_chars budget and was left out whole",
            "not_held": f"{label!r} is not held",
            "incomplete": f"{label!r} returned only some of its provisions",
            "error": f"{label!r} failed: {entry.get('error')}",
        }.get(status, f"{label!r} has status {status!r}")
        remedy = {"omitted": "raise max_chars or request it separately",
                  "not_found": "check labels with get_document_body(segments_only=true)",
                  "parent_only": "read the parent and locate the sub-provision in it"
                  }.get(status)
        yield Gap(where=f"{where}[{i}]", reason=reason, remedy=remedy)


@audits("search")
def _search(result: dict, args: dict) -> Iterable[Gap]:
    k = args.get("k", 10)
    if (result.get("total_shown") or 0) >= k:
        yield Gap(where="results", reason=f"the first {k} matches are shown; more may exist",
                  remedy="raise k, or narrow with jurisdiction/kind")


@audits("search_text")
@audits("search_text_refine")
def _search_text(result: dict, args: dict) -> Iterable[Gap]:
    if result.get("truncated"):
        yield Gap(where="total", reason="more documents matched than the candidate budget "
                  "could verify: `total` is a lower bound and `facets` cover only the "
                  "verified part", remedy="narrow the query or add a jurisdiction, court "
                  "or source filter for an exact count")
    for warning in result.get("warnings") or []:
        # A parse note means part of the query was not looked up at all — e.g. a phrase
        # made only of words the index does not store. The results then answer a
        # different question from the one asked.
        if isinstance(warning, str) and warning != result.get("error") and not warning.startswith((
            "Positional ranking exceeded", "No positive lexical ranking", "Stopword-only quotations",
        )):
            yield Gap(where="query", reason=warning)
    if result.get("unavailable_passages"):
        yield Gap(where="passages", reason="Some matching documents changed or could not be read.",
                  remedy="Run search_text again to refresh the snapshot.")


@audits("lookup")
def _lookup(result: dict, args: dict) -> Iterable[Gap]:
    if result.get("ambiguous"):
        yield Gap(where="citation", reason="the citation identifies several authorities "
                  "and none was chosen", remedy="look up one of `candidates` by its id")
    elif result.get("held") is False:
        yield Gap(where="document", reason="the authority is not held"
                  + (f" and could not be fetched ({result['fetch_error']})"
                     if result.get("fetch_error") else ""),
                  remedy="read it at one of `external_links`")
    if result.get("preview_truncated"):
        yield Gap(where="text_preview", reason="a preview only — the text continues",
                  remedy="pass pincite=<label> for one provision, or read with "
                         "get_document_body")
    if result.get("text_truncated"):
        yield Gap(where="text", reason="the full read was capped before the end",
                  remedy="get_document_body with offset/limit for the rest")
    if result.get("outline_truncated"):
        yield Gap(where="outline", reason="the outline lists only part of the structure",
                  remedy="get_document_body(segments_only=true)")
    if passage := result.get("passage"):
        yield from _pinpoint_gap(passage, "passage")
    yield from _passage_gaps(result.get("passages"), "passages")


@audits("lookup_many")
def _lookup_many(result: dict, args: dict) -> Iterable[Gap]:
    yield from _passage_gaps(result.get("results"), "results")
    for i, entry in enumerate(result.get("results") or []):
        inner = (entry or {}).get("result") or {}
        for gap in _passage_gaps(inner.get("passages"), f"results[{i}].passages"):
            yield gap


@audits("search_within_document")
def _within_document(result: dict, args: dict) -> Iterable[Gap]:
    if result.get("next_offset") is not None:
        yield Gap(where="matches", reason="more matching passages remain",
                  remedy="call with the returned next_offset")
    for index, item in enumerate(result.get("items") or []):
        for gap in audit("search_within_document", item, args):
            yield gap.model_copy(update={"where": f"items[{index}].{gap.where}"})


@audits("citing_documents")
def _citing(result: dict, args: dict) -> Iterable[Gap]:
    if result.get("is_floor"):
        yield Gap(where="total", reason="a provision-level count includes only citations "
                  "that pinpoint the provision, so it is a minimum",
                  remedy="drop `anchor` for every document citing the instrument")
    held_back = result.get("withheld_inferred_citers")
    if held_back:
        yield Gap(where="results", reason=f"{held_back} document(s) pin to this provision "
                  "only through a heuristic carry-forward edge and are excluded",
                  remedy="search_text for the provision to confirm them")
    for flag, what in (("truncated", "the citing set"),
                       ("mapped_mentions_truncated", "mapped (assimilated-law) mentions")):
        if result.get(flag):
            yield Gap(where="results", reason=f"{what} hit a row cap; counts and facets "
                      "may be low", remedy="narrow by jurisdiction or kind")


@audits("list_documents", "jurisdictions")
def _listing(result: dict, args: dict) -> Iterable[Gap]:
    limit = args.get("limit")
    rows = result.get("result") or []
    if limit and len(rows) >= limit:
        yield Gap(where="result", reason=f"exactly {limit} rows came back, so the list "
                  "was probably cut at the limit", remedy="raise limit or filter")


@audits("get_document")
def _document(result: dict, args: dict) -> Iterable[Gap]:
    if result.get("citations_loading"):
        yield Gap(where="relations", reason="citations are still being extracted for this "
                  "document; its citation lists are not final", remedy="call again shortly")


@audits("get_document_body")
def _body(result: dict, args: dict) -> Iterable[Gap]:
    window = result.get("window") or {}
    if window.get("recitals_skipped"):
        # `truncated` only speaks for the END of the window. A defaulted window on a long
        # act starts at the first operative provision, so text is missing from the
        # START as well, and nothing else in the reply says so as data.
        yield Gap(where="text", reason=f"the window starts at the first operative "
                  f"provision; {window['recitals_skipped']} recitals before it are not "
                  "included", remedy="call again with offset=0 for the recitals")
    if result.get("truncated"):
        nxt = window.get("next_offset")
        rng = result.get("char_range")
        yield Gap(where="text", reason=f"text {rng} of {result.get('text_chars')} "
                  "characters — the document continues past this window",
                  remedy=f"call again with offset={nxt}" if nxt is not None else
                  "call again with a later offset")


@audits("get_provision")
def _provision(result: dict, args: dict) -> Iterable[Gap]:
    yield from _pinpoint_gap(result, "reply")
    yield from _passage_gaps(result.get("passages"), "passages")


def _pinpoint_gap(passage: dict, where: str) -> Iterable[Gap]:
    if passage.get("error") or passage.get("anchor_exact") is False:
        yield Gap(where=where, reason=passage.get("error") or passage.get("anchor_note")
                  or "only the parent provision was found", remedy=passage.get("hint"))


@audits("legislative_status")
def _status(result: dict, args: dict) -> Iterable[Gap]:
    if result.get("text_contradicts_metadata"):
        yield Gap(where="amended_by", reason="the served text shows inserted provisions "
                  "that no recorded amending instrument explains: amendment data is "
                  "missing, not absent", remedy="read `inserted_provisions_in_text`")
    if result.get("degraded"):
        yield Gap(where="status", reason="in force is inferred from the absence of "
                  "recorded changes, not confirmed by the source")
    if result.get("up_to_date") is False:
        yield Gap(where="text", reason="the source reports amendments not yet applied to "
                  "this text", remedy="read `unapplied_count` and the amending acts")


# -- assembling the reply ----------------------------------------------------------
def audit(tool: str, result: dict, args: dict) -> list[Gap]:
    seen: set[tuple[str, str]] = set()
    out: list[Gap] = []
    for gap in [*_generic(result), *AUDITS.get(tool, lambda r, a: ())(result, args)]:
        key = (gap.where, gap.reason)
        if key not in seen:
            seen.add(key)
            out.append(gap)
    return out


def compact(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str)


def finish(tool: str, result: Any, args: dict,
           links: Iterable[ContentBlock] = ()) -> CallToolResult:
    """Stamp ``complete``/``gaps`` on a facade result and return it as a tool result:
    structured content for the schema, compact JSON text for the model, and any
    ``raglex://`` resource links after it."""
    body: dict = {"result": result} if isinstance(result, list) else dict(result or {})
    gaps = audit(tool, body, args)
    # A facade-level `complete: false` (lookup_many, provision lists) must survive even
    # if no auditor can name the gap — the facade knew something was missing.
    known_incomplete = body.get("complete") is False
    if known_incomplete and not gaps:
        gaps.append(Gap(where="reply", reason="the source of this reply marked it incomplete"))
    body["complete"] = not gaps
    body["gaps"] = [g.model_dump(exclude_none=True) for g in gaps]
    # Validate here, not only in the SDK: a facade field whose type collides with a
    # declared one should fail in this module's tests, naming the tool, not as an opaque
    # "output validation error" in a client.
    MODELS.get(tool, Reply).model_validate(body)
    return CallToolResult(content=[TextContent(type="text", text=compact(body)), *links],
                          structured_content=body)
