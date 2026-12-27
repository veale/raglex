"""Online citation indexes for the laws in the static export bundle."""

from __future__ import annotations

import hashlib
import json
import re

from .storage.catalogue import ANCHOR_INDEX_LENGTH, ANCHOR_NORM_SQL


_INDEX = re.compile(r"relations_export_(?:dst|candidate)_[0-9a-f]{16}\Z")
# Serialize redundant concurrent builds when a scheduled export overlaps a manual one.
_LOCK = 806156461758279307
# PostgreSQL's implication check treats a longer IN list as opaque. Keep each
# branch small enough that dst_id = 'a law' can prove the partial predicate.
_PREDICATE_BATCH_SIZE = 64


def prepare(facade, law_ids, *, on_progress=None, cancel_check=None):
    """Index live evidence for the exported identities and their base acts.

    A partial index is a durable cache of the lookup keys. PostgreSQL updates it
    in the same transaction as the evidence, including removals and corrections
    to older citations. The live reader continues to apply all its own rules.
    """
    with facade._open() as (cat, _rs, _ts):
        if cat.backend != "postgres":
            return {"skipped": True, "backend": cat.backend}
        from psycopg import sql

        connection = cat.conn.raw
        acquired = connection.execute(
            "SELECT pg_try_advisory_lock(%s)", (_LOCK,)).fetchone()
        if not acquired["pg_try_advisory_lock"]:
            return {"skipped": True, "reason": "index preparation already running"}
        try:
            ids = set()
            for law_id in dict.fromkeys(law_ids):
                ids.update(cat.document_identity_ids(law_id))
                base = cat.consolidation_base_for(law_id)
                if base:
                    ids.update(cat.document_identity_ids(base))
            if not ids:
                return {"skipped": True, "reason": "no export targets"}

            targets = sorted(ids)
            digest = hashlib.sha256(json.dumps(
                [ANCHOR_NORM_SQL, ANCHOR_INDEX_LENGTH, _PREDICATE_BATCH_SIZE, targets],
                ensure_ascii=False).encode()).hexdigest()[:16]
            indexes = {f"relations_export_{label}_{digest}": column for label, column
                       in (("dst", "dst_id"), ("candidate", "candidate_id"))}
            states = {row["relname"]: row["indisvalid"] for row in connection.execute(
                "SELECT c.relname, i.indisvalid FROM pg_index i "
                "JOIN pg_class c ON c.oid=i.indexrelid WHERE i.indrelid='relations'::regclass"
            ) if _INDEX.fullmatch(row["relname"])}

            with cat._maintenance_timeout():
                for position, (name, column) in enumerate(indexes.items()):
                    if cancel_check and cancel_check():
                        return {"cancelled": True}
                    if states.get(name):
                        continue
                    if on_progress:
                        on_progress(stage="preparing export citation indexes", done=position,
                                    total=len(indexes), item=column)
                    if name in states:
                        connection.execute(sql.SQL("DROP INDEX CONCURRENTLY {}").format(
                            sql.Identifier(name)))
                    key = sql.Identifier(column)
                    branches = [
                        sql.SQL("{} IN ({})").format(
                            key, sql.SQL(",").join(map(sql.Literal, targets[start:start + _PREDICATE_BATCH_SIZE])),
                        )
                        for start in range(0, len(targets), _PREDICATE_BATCH_SIZE)
                    ]
                    connection.execute(sql.SQL(
                        "CREATE INDEX CONCURRENTLY {name} ON relations "
                        "({column}, (left({anchor}, {length})) text_pattern_ops) WHERE {predicate}"
                    ).format(
                        name=sql.Identifier(name), column=key,
                        anchor=sql.SQL(ANCHOR_NORM_SQL), length=sql.Literal(ANCHOR_INDEX_LENGTH),
                        predicate=sql.SQL(" OR ").join(branches),
                    ))
                # Keep the previous pair available until its replacement is valid.
                for name in states.keys() - indexes.keys():
                    if cancel_check and cancel_check():
                        return {"cancelled": True}
                    connection.execute(sql.SQL("DROP INDEX CONCURRENTLY {}").format(
                        sql.Identifier(name)))
            return {"target_count": len(targets), "indexes": list(indexes)}
        finally:
            connection.execute("SELECT pg_advisory_unlock(%s)", (_LOCK,))


def prepare_for_bundle(facade, items, *, on_progress=None, cancel_check=None, strict=False):
    """Prepare indexes for the full configured set, including subset editions."""
    import logging

    from .storage._postgres import is_postgres_dsn
    if not is_postgres_dsn(str(facade.config.catalogue_path)):
        return {"skipped": True, "backend": "sqlite"}

    from psycopg import Error
    try:
        return prepare(facade, [item["stable_id"] for item in items],
                       on_progress=on_progress, cancel_check=cancel_check)
    except Error as exc:
        if strict:
            raise
        logging.getLogger(__name__).warning(
            "Static editions published, citation indexes could not be prepared (%s)",
            type(exc).__name__)
        return {"error": type(exc).__name__, "live_queries_available": True}
