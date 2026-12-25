"""Merge and tidy what ordinary writes leave behind in the document search index.

Harvesting leaves two kinds of debris that every search pays for, and neither was being
cleared by anything else in time:

* **Pending lists on the four document GIN indexes.** GIN queues new entries in a list that every
  scan reads in full, and asks writers to merge it once it passes 4 MB. Merging into a
  several-hundred-gigabyte index outlasts any request timeout: each writer that tried was
  killed after 180 s, took its document's whole upsert with it, and left the list longer.
  By 2026-12-25 it held 2 GB, a phrase search read all of it, and harvests were silently
  losing documents. ``storage.install`` now stops writers attempting it; this merges it.
* **Dead entries in the two small partial indexes.** A rewrite moves a row's version
  1 -> 0 -> 1, and the table is too large to vacuum often. The readiness check every
  search runs first walked 312 MB of dead entries and took 35 s to return nothing.
"""

from __future__ import annotations

from ..storage._postgres import is_postgres_dsn

BODY_KEYS = "doc_search_body_keys_idx"
OTHER_GIN_INDEXES = ("doc_search_body_terms_idx", "doc_search_heading_terms_idx",
                     "doc_search_heading_keys_idx")
GIN_INDEXES = (BODY_KEYS, *OTHER_GIN_INDEXES)
# Keep the smaller term and heading lists near the old 4 MiB threshold.
OTHER_MERGE_PAGES = 512

#: 64 MB of pending entries — every phrase search reads all of them
MERGE_PAGES = 8192
#: 512 MB pending means upkeep is not running; raise an alert
ALERT_PAGES = 65536
#: refresh planner statistics only after a merge this large
ANALYZE_PAGES = 65536
#: an empty partial index is a few pages; this much is dead entries
BLOATED_BYTES = 32 * 1024 * 1024
PARTIAL_INDEXES = ("doc_search_stale_v1_idx", "doc_search_pending_idx")

_PENDING = "SELECT pending_pages FROM pgstatginindex('doc_search_body_keys_idx'::regclass)"


def pending_pages_on(db) -> int | None:
    """Pending pages read over a plain psycopg connection, or ``None`` if unavailable."""
    try:
        with db.transaction():
            row = db.execute(_PENDING).fetchone()
        return row[0] if isinstance(row, tuple) else row["pending_pages"]
    except Exception:  # noqa: BLE001 — a size report must never break the merge it reports
        return None


def pending_by_index(cat) -> dict[str, int] | None:
    """Read the four metapages. Missing pgstattuple triggers hourly fallback upkeep."""
    if cat.backend != "postgres":
        return None
    for attempt in (1, 2):
        try:
            with cat.conn.transaction():
                rows = cat.conn.execute(
                    "SELECT name, (pgstatginindex(name::regclass)).pending_pages AS pages "
                    "FROM unnest(?::text[]) AS name", [list(GIN_INDEXES)]).fetchall()
            return {row["name"]: row["pages"] for row in rows}
        except Exception:  # noqa: BLE001
            if attempt == 2:
                return None
            try:
                with cat.conn.transaction():
                    cat.conn.execute("CREATE EXTENSION IF NOT EXISTS pgstattuple")
            except Exception:  # noqa: BLE001 — no privilege: the size stays unknown
                return None
    return None


def pending_pages(cat) -> int | None:
    return (pending_by_index(cat) or {}).get(BODY_KEYS)


def bloated_indexes(cat) -> list[str]:
    """Partial search indexes that are mostly dead entries."""
    if cat.backend != "postgres":
        return []
    rows = cat.conn.execute(
        "SELECT name FROM unnest(?::text[]) AS name "
        "WHERE pg_relation_size(to_regclass(name)) > ?",
        [list(PARTIAL_INDEXES), BLOATED_BYTES]).fetchall()
    return [row["name"] for row in rows]


def due(cat) -> dict | None:
    """What upkeep is needed now, or ``None``. Reads metadata only."""
    if cat.backend != "postgres" or not cat.conn.execute(
            "SELECT to_regclass('doc_search_body_keys_idx') IS NOT NULL AS present"
            ).fetchone()["present"]:
        return None
    lists, bloated = pending_by_index(cat), bloated_indexes(cat)
    if (lists is None or lists[BODY_KEYS] >= MERGE_PAGES or bloated
            or any(lists[name] >= OTHER_MERGE_PAGES for name in OTHER_GIN_INDEXES)):
        return {"pending_pages": (lists or {}).get(BODY_KEYS),
                "pending_by_index": lists, "bloated": bloated}
    return None


def run(facade, on_progress, cancel_check) -> dict:
    """Merge the pending list, then rebuild whichever partial index has bloated."""
    from .hpc_publish import merge_phrase_index

    result = merge_phrase_index(facade, on_progress, cancel_check,
                                analyze_min_pages=ANALYZE_PAGES, include_terms_and_headings=True)
    if result.get("error") or cancel_check():
        return result
    dsn = str(facade.config.catalogue_path)
    if not is_postgres_dsn(dsn):
        return result
    with facade._open() as (cat, _rs, _ts):
        bloated = bloated_indexes(cat)
    if not bloated:
        return result
    import psycopg

    with psycopg.connect(dsn, autocommit=True,
                         options="-c application_name=raglex-search-upkeep "
                                 "-c statement_timeout=0") as db:
        # A rebuild cut short (deploy, cancel) leaves an invalid copy that every write
        # then maintains for nothing. Only drop one when no build is in progress.
        if not db.execute("SELECT 1 FROM pg_stat_progress_create_index "
                          "WHERE relid = 'doc_search_index'::regclass").fetchone():
            leftovers = db.execute(
                "SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                "WHERE i.indrelid = 'doc_search_index'::regclass AND NOT i.indisvalid "
                "AND (c.relname LIKE '%\\_ccnew%' OR c.relname LIKE '%\\_ccold%')").fetchall()
            for (name,) in leftovers:
                db.execute(f'DROP INDEX CONCURRENTLY IF EXISTS "{name}"')
        for done, name in enumerate(bloated):
            if cancel_check():
                break
            on_progress(stage="rebuilding bloated search index", item=name,
                        done=done, total=len(bloated))
            db.execute(f'REINDEX INDEX CONCURRENTLY "{name}"')
            result.setdefault("reindexed", []).append(name)
    return result
