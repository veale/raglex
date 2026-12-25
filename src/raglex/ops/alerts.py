"""Alerting (§8) — push, not pull: the real safeguard for a solo operator.

A dashboard only helps when you're looking at it; for a one-person system the
dominant failure mode is **silent** failure. This computes alerts and pushes them
to a pluggable notifier (Slack/Discord/email later; a logging notifier now) on:

- an adapter failing 3 times consecutively;
- a source yielding no new documents in X days — the key signal that an
  HTML-fallback site changed structure and the parser is silently returning
  nothing (per-source X, since "genuinely quiet" sources differ);
- a processing queue backing up past a threshold (ingestion outrunning
  processing);
- an LLM-extraction spike for a source that normally parses structurally
  (upstream format drift).
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol, runtime_checkable

from ..fulltext import upkeep
from ..storage.catalogue import Catalogue
from .views import source_dashboard

log = logging.getLogger("raglex.ops.alerts")

# severities
WARNING = "warning"
CRITICAL = "critical"


@dataclass(slots=True)
class Alert:
    code: str
    severity: str
    subject: str  # the source key or queue name
    message: str

    def to_dict(self) -> dict:
        return {"code": self.code, "severity": self.severity, "subject": self.subject, "message": self.message}


@dataclass(slots=True)
class AlertThresholds:
    consecutive_failures: int = 3
    stale_days: int = 14  # default "no new docs in X days"; tune per source
    queue_backlog: int = 1000
    llm_extract_ratio: float = 0.5
    drain_window: int = 3  # consecutive harvests that stored nothing before alerting


def _days_since(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        ts = datetime.fromisoformat(iso)
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - ts).total_seconds() / 86400.0


def _never_yields_again(source_key: str) -> bool:
    """Sources for which "no new documents" is the CORRECT state, not a symptom.

    Read from the adapter registry rather than a second hand-kept list here, so a
    source declared closed in one place cannot go on alerting from another.
    """
    from ..adapters.registry import INCREMENTAL_MODE

    return INCREMENTAL_MODE.get(source_key) in {"closed", "bulk", "targeted"}


def _source_stale_days(catalogue: Catalogue, default_days: int) -> dict[str, float]:
    """Alert windows widened to fit each source's actual polling cadence.

    A monthly watch cannot prove a parser has silently stopped after fourteen days: it
    has not even been asked to run again. Give watched sources at least one and a half
    cadence windows, while retaining the global floor for daily/weekly feeds.
    """
    limits: dict[str, float] = {}
    for row in catalogue.list_watches():
        if not row["enabled"]:
            continue
        try:
            source = json.loads(row["spec_json"] or "{}").get("source")
        except (TypeError, ValueError):
            continue
        if not source:
            continue
        limit = max(float(default_days), float(row["cadence_minutes"] or 0) / 1440 * 1.5)
        # Multiple watches can cover one source; its fastest polling schedule is the
        # earliest point at which staleness becomes meaningful.
        limits[source] = min(limits.get(source, limit), limit)
    return limits


def check_alerts(catalogue: Catalogue, thresholds: AlertThresholds | None = None) -> list[Alert]:
    t = thresholds or AlertThresholds()
    alerts: list[Alert] = []
    stale_days = _source_stale_days(catalogue, t.stale_days)

    for sh in source_dashboard(catalogue, use_rollup=True):
        if sh.consecutive_failures >= t.consecutive_failures:
            alerts.append(Alert(
                "adapter_failing", CRITICAL, sh.key,
                f"{sh.key} has failed {sh.consecutive_failures} runs in a row",
            ))
        # only flag staleness for sources that have produced before — and that CAN
        # produce again. A closed archive (the Article 29 Working Party wound up in
        # 2018; the House of Lords stopped being a court in 2009) yields nothing new
        # because there is nothing new, and a local-file seed yields nothing because
        # no crawl runs. Alerting "possible silent parser break" on those is a
        # standing false alarm — a29wp and uk-hol between them accounted for 75 of
        # the 56 open error rows — and a queue with permanent noise in it stops
        # being read at all.
        if sh.documents > 0 and not _never_yields_again(sh.key):
            stale = _days_since(sh.last_yield_at)
            stale_limit = stale_days.get(sh.key, float(t.stale_days))
            if stale is not None and stale >= stale_limit:
                alerts.append(Alert(
                    "no_new_documents", WARNING, sh.key,
                    f"{sh.key} has yielded no new documents in {stale:.0f} days "
                    f"(possible silent parser break)",
                ))
        if sh.llm_extracted_ratio >= t.llm_extract_ratio and sh.documents >= 10:
            alerts.append(Alert(
                "llm_extract_spike", WARNING, sh.key,
                f"{sh.key} is extracting {sh.llm_extracted_ratio:.0%} of docs via LLM "
                f"(possible upstream format drift)",
            ))

    pages = upkeep.pending_pages(catalogue)
    if pages is not None and pages >= upkeep.ALERT_PAGES:
        alerts.append(Alert(
            "search_index_backlog", CRITICAL, "doc_search_body_keys_idx",
            f"{pages * 8 // 1024:,} MB of search-index entries await merging and every phrase "
            f"search reads all of them; is the merge-document-phrase-index job failing?",
        ))

    queues = catalogue.queue_depths(cap=max(1, t.queue_backlog))
    for name, depth in queues.items():
        if depth >= t.queue_backlog:
            alerts.append(Alert(
                "queue_backlog", WARNING, name,
                f"queue {name!r} has at least {depth} items pending (ingestion outrunning processing)",
            ))
    alerts.extend(_drain_alerts(catalogue, t))
    return alerts


def _drain_alerts(catalogue: Catalogue, t: AlertThresholds) -> list[Alert]:
    """The nightly harvest is the only thing that shrinks the worklist unattended, and it
    fails *quietly*: every reference it tries can be skipped, or fail, and the run still
    reports success. A drain that has stored nothing across its last N runs is either
    finished or broken — and "broken" once went unnoticed for seventeen days, because
    nothing watched this number. Also flag a drain whose candidates are all cooling off
    after failures, which is the specific shape that bug took."""
    runs = catalogue.recent_job_results("harvest-all", limit=t.drain_window)
    if len(runs) < t.drain_window:
        return []  # not enough history to judge
    import json

    harvested = attempted = skipped = 0
    for r in runs:
        try:
            res = json.loads(r["result_json"] or "{}")
        except (ValueError, TypeError):
            continue
        harvested += int(res.get("harvested") or 0)
        attempted += int(res.get("attempted") or 0)
        skipped += int(res.get("skipped_recent_fail") or 0)
    if harvested:
        return []
    if attempted == 0 and skipped > 0:
        return [Alert(
            "drain_all_cooling_off", CRITICAL, "harvest-all",
            f"the last {len(runs)} harvests attempted nothing: all {skipped} routable "
            f"references are cooling off after earlier failures. Clear the cool-down "
            f"(Unresolved → retry failed) if a source was merely unavailable.",
        )]
    if attempted:
        return [Alert(
            "drain_storing_nothing", WARNING, "harvest-all",
            f"the last {len(runs)} harvests attempted {attempted} references and stored "
            f"none — the worklist may be exhausted, or every fetch is failing",
        )]
    return []


@runtime_checkable
class Notifier(Protocol):
    def notify(self, alert: Alert) -> None: ...


class LogNotifier:
    """Default notifier — logs/prints. A Slack/Discord/email webhook notifier
    implements the same one-method interface and drops in (§8)."""

    def __init__(self, sink=None) -> None:
        self._sink = sink  # callable(str) for tests; defaults to the logger

    def notify(self, alert: Alert) -> None:
        line = f"[{alert.severity.upper()}] {alert.code} ({alert.subject}): {alert.message}"
        if self._sink is not None:
            self._sink(line)
        else:
            log.warning(line)


class WebhookNotifier:
    """POST each alert to a webhook — ntfy.sh, Discord, Slack, anything that takes a
    body. A dashboard only helps when you're looking at it; this is the half of §8 that
    reaches a solo operator who isn't.

    ``RAGLEX_ALERT_WEBHOOK`` is the URL. ntfy takes the plain message as the body, which
    is why the default payload is text rather than JSON.
    """

    def __init__(self, url: str, *, json_field: str | None = None) -> None:
        self.url = url
        self.json_field = json_field or os.environ.get("RAGLEX_ALERT_WEBHOOK_FIELD")

    def notify(self, alert: Alert) -> None:
        import httpx

        line = f"[{alert.severity.upper()}] {alert.code} ({alert.subject}): {alert.message}"
        try:
            if self.json_field:  # Slack: {"text": …}; Discord: {"content": …}
                httpx.post(self.url, json={self.json_field: line}, timeout=10)
            else:
                httpx.post(self.url, content=line.encode("utf-8"),
                           headers={"Title": f"RagLex {alert.severity}"}, timeout=10)
        except Exception:  # noqa: BLE001 — a broken notifier must not break the scheduler
            log.warning("could not push alert to %s: %s", self.url, line)


def default_notifier() -> Notifier:
    url = os.environ.get("RAGLEX_ALERT_WEBHOOK")
    return WebhookNotifier(url) if url else LogNotifier()


def push_alerts(
    catalogue: Catalogue,
    notifier: Notifier | None = None,
    *,
    thresholds: AlertThresholds | None = None,
) -> list[Alert]:
    """Compute alerts and push each to the notifier. Returns them for the dashboard."""
    notifier = notifier or default_notifier()
    alerts = check_alerts(catalogue, thresholds)
    for alert in alerts:
        notifier.notify(alert)
    return alerts
