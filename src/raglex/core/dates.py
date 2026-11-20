"""Presentation dates: an internal year-end sort key is not a judgment date."""
from __future__ import annotations

import json


def date_fields(row) -> dict:
    doc = dict(row or {})
    try:
        meta = json.loads(doc.get("meta_json") or "{}")
    except (ValueError, TypeError):
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    # Some publishers supply a year/month only and adapters use a padded value
    # internally. Preserve their declared precision rather than inventing 1 January.
    precision = doc.get("date_precision") or meta.get("date_precision")
    actual = str(doc.get("decision_date") or "")[:10]
    if actual:
        precision = precision if precision in {"year", "month"} else "day" if len(actual) == 10 else "year"
        return {"date": actual[:4] if precision == "year" else actual[:7] if precision == "month" else actual,
                "date_precision": precision, "date_inferred": precision != "day",
                "date_provenance": "decision_date" if precision == "day" else f"source_{precision}"}
    effective = str(doc.get("effective_date") or "")
    if effective:
        return {"date": effective[:4], "date_precision": "year", "date_inferred": True,
                "date_provenance": doc.get("date_provenance") or "identifier"}
    return {"date": None, "date_precision": "unknown", "date_inferred": False,
            "date_provenance": "none"}


def source_date_fields(row) -> dict:
    return {f"src_{key}": value for key, value in date_fields(row).items()}
