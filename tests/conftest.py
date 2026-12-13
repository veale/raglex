from __future__ import annotations

import os
from datetime import date

import pytest


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path):
    """The settings store deliberately writes into os.environ (apply_to_env); snapshot
    and restore it around every test so those writes don't leak between tests."""
    saved = dict(os.environ)
    # A temporary data directory alone leaves a deployment DSN in effect.
    # PostgreSQL integration tests request their own DSN explicitly.
    for key in ("RAGLEX_DB_URL", "RAGLEX_CATALOGUE", "RAGLEX_SETTINGS",
                "RAGLEX_RAW_DIR", "RAGLEX_TEXT_DIR"):
        os.environ.pop(key, None)
    os.environ["RAGLEX_DATA_DIR"] = str(tmp_path)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)

from raglex.core.models import DocType, Record, RelationshipType, TypedRelation
from raglex.storage import Catalogue, RawStore


@pytest.fixture(autouse=True)
def _reset_shorthand_cache():
    """The corpus-wide shorthand store is cached per PROCESS (it must be, or the rescan
    would query it once per document). Each test gets its own in-memory catalogue, so
    without this a shorthand learned in one test would still be live in the next."""
    from raglex.citations.stage import reset_shorthand_cache

    reset_shorthand_cache()
    yield
    reset_shorthand_cache()


@pytest.fixture
def catalogue() -> Catalogue:
    cat = Catalogue(":memory:")
    yield cat
    cat.close()


@pytest.fixture
def rawstore(tmp_path) -> RawStore:
    return RawStore(tmp_path / "raw")


def make_record(stable_id: str = "uksc/2024/1", **overrides) -> Record:
    defaults = dict(
        source="uk-caselaw",
        stable_id=stable_id,
        doc_type=DocType.JUDGMENT,
        title="Doe v Data Controller",
        court="uksc",
        decision_date=date(2024, 1, 15),
        language="en",
        raw_bytes=b"<akomaNtoso>data protection personal data</akomaNtoso>",
        raw_ext="xml",
        text="This case concerns data protection and personal data under the GDPR.",
        relations=[
            TypedRelation(
                relationship_type=RelationshipType.MENTIONS,
                raw_citation_string="Case C-311/18 (Schrems II)",
            )
        ],
    )
    defaults.update(overrides)
    rec = Record(**defaults)
    rec.ensure_payload_hash()
    return rec
