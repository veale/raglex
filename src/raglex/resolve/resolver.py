"""Entity resolution stage (§5b) — turn citation strings into graph nodes.

This is the step that converts a pile of documents into a *traversable graph*.
Extraction leaves a ``raw_citation_string`` on each edge (resolution_status =
pending); this resolver maps it to a stable ``dst_id`` and flips the edge live.

The resolution ladder, cheapest/highest-confidence first:
  1. known-alias lookup (the maintained "Schrems II" → ECLI map);
  2. structured pattern match (ECLI / CELEX / UK neutral citation / legislation URI);
then confirm the candidate is actually a node in the corpus. A candidate that
isn't present *yet* stays pending — usually the target just hasn't been harvested,
so resolution is **retried** after each ingest cycle and the citation becomes a
live edge the moment the target arrives. Unresolved strings rank by ``cite_count``
into a harvest worklist (§8). Fuzzy/semantic and LLM rungs are later build steps.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from ..core.models import sha256_bytes
from ..storage.catalogue import Catalogue
from ..core.text import fold
from .matchers import Candidate, first_candidate

log = logging.getLogger("raglex.resolve")


def string_hash(raw: str) -> str:
    """Stable key for the pending queue — folded so trivial variants coalesce."""
    return sha256_bytes(fold(raw).encode("utf-8"))


@dataclass(slots=True)
class ResolveStats:
    resolved: int = 0
    still_pending: int | None = 0    # None: not counted
    notes: list[str] = field(default_factory=list)
    cursor: int = 0                  # last relation id a batched run has covered

    def summary(self) -> str:
        pending = "" if self.still_pending is None else f" still_pending={self.still_pending}"
        return f"[resolve] resolved={self.resolved}{pending}"


class Resolver:
    """Resolution is now set-based over the persisted ``candidate_id``/``raw_fold``.

    The resolver used to cache every resolved citation string back into
    ``citation_aliases`` so the next identical string took the cheap alias rung. That
    lookup is now an indexed column on the edge itself, so the cache bought nothing and
    cost a million rows. The alias table keeps only the *semantic* mappings — CELEX→ECLI,
    chamber-less slugs, user shorthand — which are rules, not memoisation.
    """

    def __init__(self, catalogue: Catalogue) -> None:
        self.catalogue = catalogue

    def candidate_for(self, raw: str) -> Candidate | None:
        """Run the ladder: alias first (cheapest), then structured patterns."""
        alias_dst = self.catalogue.get_alias(fold(raw))
        if alias_dst:
            return Candidate(value=alias_dst, method="alias")
        return first_candidate(raw)

    def resolve_one(self, raw: str) -> tuple[str | None, Candidate | None]:
        """Return (dst_id_if_present_in_corpus, candidate). dst_id is None when the
        candidate isn't a node yet — a pending state, not a failure (§5b)."""
        cand = self.candidate_for(raw)
        if cand is None:
            return None, None
        return self.catalogue.find_document_id(cand.value), cand

    def run(self, *, count_pending: bool = True) -> ResolveStats:
        """Resolve every pending edge once. Safe to re-run after each ingest (§5b):
        re-running is how citations to newly-harvested targets become live edges.

        Three set-based UPDATEs off the persisted ``candidate_id``/``raw_fold`` and their
        partial indexes — the candidate ladder already ran, once, at extraction time."""
        stats = ResolveStats()
        stats.resolved = self.catalogue.resolve_pending()
        # a full count of the pending edges, so skipped where nothing reads it
        stats.still_pending = self.catalogue.count_pending_relations() if count_pending else None
        log.info(stats.summary())
        return stats

    def run_batched(self, *, batch_size: int = 50000, on_progress=None,
                    cancel_check=None, after_id: int = 0,
                    max_batches: int | None = None,
                    count_pending: bool = True) -> ResolveStats:
        """Resolve a snapshot of the graph in bounded, cancellable set-based ranges.

        Intended for bulk imports. Progress is a relation-id cursor rather than a
        document counter because resolution operates on edges; every completed range
        commits independently and is safe to replay after interruption.
        """
        stats = ResolveStats()
        through_id = self.catalogue.max_relation_id()
        cursor = max(0, int(after_id))
        batches = 0
        while cursor < through_id:
            if max_batches is not None and batches >= max_batches:
                break
            batches += 1
            if cancel_check and cancel_check():
                stats.notes.append("cancelled")
                break
            window = self.catalogue.pending_relation_batch(
                cursor, through_id=through_id, batch_size=batch_size,
            )
            if window is None:
                cursor = through_id
                break
            first_id, last_id = window
            stats.resolved += self.catalogue.resolve_pending_range(first_id, last_id)
            cursor = last_id
            if on_progress:
                on_progress(
                    stage="resolving harvested citations",
                    done=cursor,
                    total=through_id,
                    item=f"relations {first_id}–{last_id}",
                    _checkpoint={
                        "phase": "resolve", "relation_id": cursor,
                        "through_id": through_id,
                    },
                )
        stats.cursor = cursor
        stats.still_pending = None
        if count_pending and not (cancel_check and cancel_check()):
            try:
                stats.still_pending = self.catalogue.count_pending_relations()
            except Exception:  # noqa: BLE001 - the edges are already committed
                # A full count of millions of pending edges can hit the statement
                # timeout; it must not turn a finished resolve into a failed job.
                log.warning("resolve: could not count pending edges", exc_info=True)
        log.info(stats.summary())
        return stats

    def run_for(self, stable_id: str, ecli: str | None = None) -> int:
        """Resolve only the edges that point at one just-harvested document. Nothing else
        can have become resolvable, so the whole-graph pass is wasted work on ingest."""
        return self.catalogue.resolve_pending_for(stable_id, ecli)

    def run_for_documents(self, ids, *, cancel_check=None, on_progress=None) -> ResolveStats:
        """Bounded resolution after a targeted fetch of a KNOWN document set.

        Exactly two edge populations can have become resolvable: the edges these
        documents just emitted (their fresh extractions, resolved by ``src_id``) and
        the pending edges anywhere in the graph that point AT them — directly or via
        the aliases minted with them. Probing those is a handful of indexed lookups
        per document; the whole-graph ``run()`` it replaces re-joined every pending
        edge in the corpus, which at 5.5M pending costs minutes per call — per
        drained reference, per watch tick, per gap-scan item.
        """
        stats = ResolveStats()
        seen: set[str] = set()
        # Concurrent watches visit shared document/alias sets in the same order.
        ordered = sorted({sid for sid in ids if sid})
        for index, sid in enumerate(ordered):
            if not sid or sid in seen:
                continue
            seen.add(sid)
            if cancel_check and cancel_check():
                break
            if on_progress:
                on_progress(stage="resolving document citations", done=index,
                            total=len(ordered), item=sid)
            doc = self.catalogue.get_document(sid)
            if doc is None:
                continue
            stats.resolved += self.catalogue.resolve_pending_from(sid)
            stats.resolved += self.catalogue.resolve_pending_for(sid, doc["ecli"])
        if on_progress and not (cancel_check and cancel_check()):
            on_progress(stage="resolving document citations", done=len(ordered),
                        total=len(ordered))
        return stats
