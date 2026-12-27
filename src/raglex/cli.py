"""RagLex command-line entry point.

    raglex run <source> [--backfill] [--since YYYY-MM-DD] [--max-pages N]
    raglex sources                     # list registered adapters
    raglex status <source>             # watermark + run-state for a source

The ops UI (§8) is the eventual front end; this CLI is the day-one operator
surface and what cron drives (§5).
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import logging
import sys
from pathlib import Path

from . import interactive
from .adapters.registry import ADAPTERS, get_adapter
from .config import Config
from .pipeline import Pipeline
from .resolve import Resolver
from .storage import Catalogue, RawStore, TextStore
from .tagging import RuleEngine


def _open(config: Config) -> tuple[Catalogue, RawStore, TextStore]:
    cat = Catalogue(config.catalogue_path)
    return (
        cat,
        RawStore(config.raw_dir),
        TextStore(config.text_dir, on_write=cat.invalidate_document_search),
    )


def _parse_opts(pairs: list[str] | None) -> dict[str, object]:
    """Generic KEY=VALUE adapter options. Scope is config, not code: e.g. `--opt
    legislation_celex=32004R0139` points eu-cellar at the Merger Regulation. Digit
    strings coerce to int."""
    opts: dict[str, object] = {}
    for pair in pairs or []:
        key, _, value = pair.partition("=")
        opts[key.strip()] = int(value) if value.strip().isdigit() else value.strip()
    return opts


def cmd_run(args: argparse.Namespace) -> int:
    config = Config.from_env()
    catalogue, rawstore, textstore = _open(config)
    try:
        adapter = get_adapter(args.source, **_parse_opts(args.opt))
        pipeline = Pipeline(catalogue, rawstore, textstore=textstore)
        stats = pipeline.run(
            adapter,
            backfill=args.backfill,
            since=args.since,
            max_pages=args.max_pages,
        )
        print(stats.summary())
        for note in stats.notes:
            print(f"  note: {note}")
        # Re-run resolution after the ingest cycle (§5b): citations to freshly
        # harvested targets become live edges now.
        if not args.no_resolve:
            print(Resolver(catalogue).run().summary())
        # Re-run enabled tag rules over the corpus (§4a on-ingest tagging).
        if not args.no_tag:
            results = RuleEngine(catalogue).run_all(enabled_only=True)
            print(f"[tag] ran {len(results)} rules")
        return 0
    finally:
        catalogue.close()


def cmd_resolve(_: argparse.Namespace) -> int:
    config = Config.from_env()
    catalogue, *_ = _open(config)
    try:
        print(Resolver(catalogue).run().summary())
        return 0
    finally:
        catalogue.close()


def cmd_worklist(args: argparse.Namespace) -> int:
    """The §8 harvest worklist: most-cited citations not yet in the corpus."""
    config = Config.from_env()
    catalogue, *_ = _open(config)
    try:
        rows = catalogue.resolution_worklist(limit=args.limit)
        if not rows:
            print("no pending citations")
            return 0
        for row in rows:
            print(f"{row['cite_count']:>4}×  {row['raw_citation_string']}")
        return 0
    finally:
        catalogue.close()


def cmd_sources(_: argparse.Namespace) -> int:
    for key in sorted(ADAPTERS):
        print(key)
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    config = Config.from_env()
    catalogue, *_ = _open(config)
    try:
        state = catalogue.source_state(args.source)
        if state is None:
            print(f"{args.source}: no runs recorded")
            return 0
        print(f"{args.source}:")
        for key in state.keys():
            print(f"  {key}: {state[key]}")
        return 0
    finally:
        catalogue.close()


def cmd_dashboard(_: argparse.Namespace) -> int:
    """The §8 ops dashboard: source health + pipeline queues + alerts."""
    from .ops import check_alerts, pipeline_queues, source_dashboard

    config = Config.from_env()
    catalogue, *_ = _open(config)
    try:
        print("=== sources ===")
        for s in source_dashboard(catalogue):
            flags = "".join(f for f, on in [("J", s.requires_js), ("P", s.requires_proxy)] if on)
            print(
                f"  {s.key:<16} docs={s.documents:<6} fails={s.consecutive_failures} "
                f"watermark={s.watermark or '-'} last_yield={s.last_yield_at or '-'} {flags}"
            )
        print("\n=== pipeline queues ===")
        for name, depth in pipeline_queues(catalogue).items():
            print(f"  {name:<22} {depth}")
        alerts = check_alerts(catalogue)
        print(f"\n=== alerts ({len(alerts)}) ===")
        for a in alerts:
            print(f"  [{a.severity.upper()}] {a.code} ({a.subject}): {a.message}")
        if not alerts:
            print("  none — all healthy")
        return 0
    finally:
        catalogue.close()


def cmd_stats(_: argparse.Namespace) -> int:
    from .ops import corpus_stats

    config = Config.from_env()
    catalogue, *_ = _open(config)
    try:
        st = corpus_stats(catalogue)
        print(f"total documents: {st.total}")
        cov = st.resolution.get("coverage", 0.0)
        print(f"citation resolution: {st.resolution.get('resolved', 0)}/{st.resolution.get('total', 0)} ({cov:.0%})")
        for label, d in [
            ("by doc_type", st.by_doc_type), ("by source", st.by_source),
            ("by tag", st.by_tag), ("by upstream_status", st.by_upstream_status),
        ]:
            print(f"\n{label}:")
            for k, n in d.items():
                print(f"  {k:<22} {n}")
        return 0
    finally:
        catalogue.close()


def cmd_alerts(_: argparse.Namespace) -> int:
    from .ops import LogNotifier, push_alerts

    config = Config.from_env()
    catalogue, *_ = _open(config)
    try:
        alerts = push_alerts(catalogue, LogNotifier(sink=print))
        if not alerts:
            print("no alerts — all healthy")
        return 0
    finally:
        catalogue.close()


def cmd_serve(args: argparse.Namespace) -> int:
    try:
        import uvicorn
    except ImportError:
        print("install the web extra:  uv sync --extra web")
        return 1
    from .web import serve_app

    uvicorn.run(serve_app(), host=args.host, port=args.port)
    return 0


def cmd_hash_password(args: argparse.Namespace) -> int:
    """Print a scrypt hash for a web-auth password (store it hashed, not in plaintext)."""
    from .web.auth import hash_password

    password = args.password
    if not password:
        import getpass
        password = getpass.getpass("password: ")
    if not password:
        print("no password given")
        return 1
    print(hash_password(password))
    return 0


def cmd_maintain(args: argparse.Namespace) -> int:
    """Run (or preview) the serial DB-maintenance + repair pass."""
    from .facade import Facade
    from .maintenance import run_maintenance, build_plan

    facade = Facade(Config.from_env())
    params = {"no_repairs": args.no_repairs, "no_rescans": args.no_rescans,
              "no_rollups": args.no_rollups}
    if args.plan:
        for s in build_plan(facade, params):
            print(s)
        return 0
    result = run_maintenance(
        facade, params,
        on_progress=lambda **p: print(f"\r  {p.get('stage')} {p.get('step','')} "
                                      f"{p.get('done','')}/{p.get('total','')}", end="", flush=True),
        cancel_check=lambda: False)
    print(f"\ndone: {result.get('total')} step(s)")
    for r in result.get("results", []):
        print(f"  {r['step']}: {r['result']}")
    return 0


def cmd_schedule(args: argparse.Namespace) -> int:
    """List or toggle recurring scheduler tasks."""
    from .facade import Facade

    facade = Facade(Config.from_env())
    if args.action == "list" or not args.name:
        data = facade.list_scheduled_tasks()
        print(f"scheduler_paused={data['scheduler_paused']}")
        for t in data["tasks"]:
            flag = "on " if t["enabled"] else "OFF"
            cad = f"{t['every_minutes']}m" if t["every_minutes"] else "every-tick"
            print(f"  [{flag}] {t['name']:16} {cad:12} {t['description']}")
        return 0
    if args.action == "on":
        facade.set_scheduled_task(args.name, enabled=True)
    elif args.action == "off":
        facade.set_scheduled_task(args.name, enabled=False)
    elif args.action == "every":
        facade.set_scheduled_task(args.name, every_minutes=args.minutes)
    elif args.action == "reset":
        facade.set_scheduled_task(args.name, remove=True)
    print(f"{args.action} {args.name}: ok")
    return 0


def cmd_export_static(args: argparse.Namespace) -> int:
    """Write a self-contained law + incoming-citations edition."""
    from .static_export import StaticLawExporter

    config = Config.from_env()
    exporter = StaticLawExporter(config)

    def progress(done: int, total: int) -> None:
        print(f"\rreading citing documents: {done:,}/{total:,}", end="", flush=True)

    result = exporter.build(
        args.stable_id, max_snippets=args.max_snippets, progress=progress)
    output = Path(args.output) if args.output else config.data_dir / "exports" / result.filename
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(result.html)
    print(
        f"\nwrote {output} ({result.documents:,} documents, "
        f"{result.mentions:,} mentions, {len(result.html) / 1_048_576:.1f} MiB)")
    return 0


def cmd_hpc_embed(args: argparse.Namespace) -> int:
    """Drive the Myriad bulk-embed relay end-to-end (dry-run unless --go)."""
    from .facade import Facade
    from .hpc_orchestrator import run_hpc_embed

    facade = Facade(Config.from_env())
    params = {"go": args.go, "pilot": args.pilot, "model": args.model,
              "dimensions": args.dimensions, "ntasks": args.ntasks, "out": args.out}
    result = run_hpc_embed(
        facade, {k: v for k, v in params.items() if v is not None},
        on_progress=lambda **p: None, cancel_check=lambda: False)
    for line in result.get("log", []):
        print(line)
    if result.get("error"):
        print(f"\n✗ {result['error']}")
        return 1
    if not args.go:
        print("\n(dry-run — re-run with --go to execute; first real run should be supervised)")
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    """Run the MCP server — exposes every API operation as MCP tools."""
    try:
        from .mcp_server import build_server
    except ImportError:
        print("install the web extra:  uv sync --extra web")
        return 1
    server = build_server()
    server.run(transport="streamable-http" if args.http else "stdio")
    return 0


def cmd_extract(args: argparse.Namespace) -> int:
    """Extract citations from document text → hanging edges, then resolve (§5)."""
    from .facade import Facade

    use_llm = True if args.llm else (False if args.no_llm else None)
    res = Facade(Config.from_env()).extract_citations(
        stable_id=args.doc, limit=args.limit, use_llm=use_llm)
    print(f"[cite-extract] documents={res['documents']} citations={res['citations']} "
          f"reclassified={res['reclassified']} resolved={res['resolved_edges']} "
          f"llm={'on' if res.get('llm') else 'off'}")
    return 0


@contextmanager
def _watch_step(name):
    """An upstream failure must not skip unrelated maintenance in this tick."""
    try:
        yield
    except Exception:
        logging.getLogger(__name__).exception("[watch] %s failed", name)


def cmd_watch(args: argparse.Namespace) -> int:
    """Saved harvest plans (§5a): keep a source current / discover citing cases, scheduled."""
    import time

    from .facade import Facade

    f = Facade(Config.from_env())
    sub = args.watch_command
    if sub == "list":
        rows = f.list_watches()
        if not rows:
            print("no watches — add one with: raglex watch add --name … --source …")
            return 0
        for w in rows:
            sp = w["spec"]
            plan = sp.get("source") or (f"citing {sp['discover']['citing']}" if sp.get("discover") else "?")
            print(f"#{w['watch_id']} {'·' if w['enabled'] else '✗'} {w['name']}  "
                  f"{plan} kw={sp.get('keywords') or []} "
                  f"enrich={sp.get('enrich', True)} every {w['cadence_minutes']}m  last={w['last_run_at'] or 'never'}")
        return 0
    if sub == "add":
        spec: dict = {"max_pages": args.max_pages, "enrich": not args.no_enrich}
        if args.source:
            spec["source"] = args.source
        if args.keywords:
            spec["keywords"] = [k.strip() for k in args.keywords.split(",") if k.strip()]
        if args.citing:
            spec["discover"] = {"citing": args.citing, "via": args.via}
        if args.tag:
            spec["tag"] = args.tag
        w = f.create_watch(name=args.name, spec=spec, cadence_minutes=args.cadence)
        print(f"created watch #{w['watch_id']}: {w['name']}")
        return 0
    if sub == "run":
        print(json.dumps(f.run_watch(watch_id=args.id), indent=1, default=str))
        return 0
    if sub == "tick":
        print(json.dumps(f.tick_watches(), indent=1, default=str))
        return 0
    if sub == "delete":
        print(json.dumps(f.delete_watch(watch_id=args.id), indent=1, default=str))
        return 0
    if sub == "serve":
        import os

        from .jobs import MAX_CONCURRENT_JOBS, JobManager

        def _last_started_epoch(facade, kind: str, *, label: str | None = None) -> float:
            """When a recurring job of this kind last STARTED, as an epoch seconds — the
            durable answer an in-process timestamp cannot give across a restart. 0.0 when
            it has never run, so a genuinely new task still fires at once."""
            try:
                with facade._open() as (cat, _rs, _ts):
                    rows = list(cat.recent_jobs(kind, limit=40))
            except Exception:  # noqa: BLE001 — never let this kill the boot
                return 0.0
            for row in rows:
                if label and label.lower() not in str(row["label"] or "").lower():
                    continue
                started = str(row["started_at"] or "")
                try:
                    from datetime import datetime as _dt
                    return _dt.fromisoformat(started).timestamp()
                except ValueError:
                    return 0.0
            return 0.0

        def _harvest_ran_today(facade) -> bool:
            """Did a full routable drain already start today? Read off the durable jobs
            table so a scheduler restart doesn't re-trigger the night's harvest."""
            today = time.strftime("%Y-%m-%d", time.localtime())
            try:
                with facade._open() as (cat, _rs, _ts):
                    rows = list(cat.recent_jobs("harvest-all", limit=5))
            except Exception:  # noqa: BLE001 — never let this kill the tick
                return False
            for r in rows:
                started = (r["started_at"] or "")[:10]
                if started >= today:
                    return True
            return False

        print(f"[watch] scheduler up; ticking every {args.interval}s")
        # The scheduler's own work is recorded as jobs, in the same table the API reads —
        # so a scheduled harvest appears in the jobs panel with its outcome. A drain
        # quietly storing zero documents for a fortnight was invisible before.
        jobs = JobManager(f, origin="scheduler")
        # the scheduler runs in its OWN container, so its warnings would otherwise never
        # reach the review queue the API's do (§8, ops/errorlog)
        from .ops.errorlog import install as _install_errorlog
        _install_errorlog(f)
        jobs.reap_orphans(auto_resume=True)
        from .schedule import (
            every_minutes as _sched_min,
            in_window as _sched_window,
            is_enabled as _sched_on,
        )
        last_hygiene = 0.0
        analyze_label = "daily planner statistics"
        last_analyze = _last_started_epoch(f, "maintenance-run", label=analyze_label)
        last_maint = time.time()  # don't fire the maintenance pass at boot; wait a cadence
        from .static_bundle import last_full_refresh_epoch
        bundle_label = "scheduled static export to folder"
        # A redeploy must neither postpone an overdue rebuild nor run one again
        # just because a recent attempt was interrupted. Render-only edits never
        # advance the recorded full refresh.
        last_static_bundle = max(
            _last_started_epoch(f, "static-bundle", label=bundle_label),
            last_full_refresh_epoch(f.config),
        ) or time.time()
        # Same durable read as the pending docket below, for the opposite failure: seeded
        # to time.time(), a WEEKLY sweep never ran at all on a box that is redeployed more
        # often than weekly, because every restart pushed it another seven days out.
        last_eu_consolidations = _last_started_epoch(f, "harvest-source",
                                                     label="EU consolidation sweep")
        # The pending C/T docket's cadence has to survive a restart. It used to start at
        # 0.0 ("seed at boot"), and because the timestamp lives only in this loop, every
        # scheduler start — every deploy — began another hour-long pass over the same
        # ~700 decisions. Read the last one out of the durable jobs table instead, so a
        # daily task is daily however often the container is recreated.
        last_eu_pending_cases = _last_started_epoch(f, "harvest-source",
                                                    label="EU pending C/T cases")
        last_eu_enrich = time.time()
        last_eu_case_names = time.time()  # credentialed webservice — wait a cadence too
        last_fulltext = _last_started_epoch(f, "queue-fulltext")
        last_backfill = 0.0
        last_effects = 0.0
        last_counts = _last_started_epoch(f, "rebuild-citation-counts")
        last_gazetteer = 0.0
        # A weekly timer seeded on boot never fired on a frequently deployed host.
        last_authority = _last_started_epoch(f, "rebuild-authority")
        last_resolve = 0.0
        resolve_cursor = None  # relation id the frequent resolve has reached
        last_sweep = _last_started_epoch(f, "resolve-sweep")
        last_canlii = 0.0
        last_search_upkeep = 0.0
        # first alert check an hour after a restart, not during it
        last_alerts = time.time() - (_sched_min("alerts") or 360) * 60 + 3600
        eurlex_broken_until = 0.0
        last_night_harvest_day = -1  # tm_yday of the last overnight idle-harvest kick-off
        pushed_alerts: set = set()  # (code, subject) already notified — don't nag
        while True:
            try:
                # Refresh settings→env each tick so a UI change to max-concurrent / pause
                # takes effect in this (separate) process, then promote any queued jobs into
                # free slots — belt-and-suspenders with the per-job-finish promotion, and the
                # cross-process path for jobs queued by the API. Promotion runs even when
                # paused: pause holds the scheduler's OWN recurring work (enforced in
                # JobManager.start by origin), not the manual queue.
                Config.from_env()
                try:
                    jobs.promote_queued()
                except Exception as exc:  # noqa: BLE001
                    # Never silent. A swallowed failure here is indistinguishable from
                    # "nothing to promote", and that is exactly how a stalled queue hid.
                    print(f"[watch] promote error: {exc}")
                # Merge what harvesting leaves in the search index before it slows every
                # search (fulltext/upkeep.py). Early and in its own try, so a later task
                # failing cannot skip it, as ticks were failing on 2026-12-25.
                if _sched_on("search-upkeep"):
                    try:
                        needed = f.search_upkeep_due()
                        # where the backlog cannot be measured, merge hourly instead
                        if needed and (needed["pending_pages"] is not None or needed["bloated"]
                                       or time.time() - last_search_upkeep >= 3600):
                            last_search_upkeep = time.time()
                            jobs.start("merge-document-phrase-index", "search index upkeep", {})
                    except Exception as exc:  # noqa: BLE001
                        print(f"[watch] search upkeep error: {exc}")
                # Job-table hygiene every ~15 min: reap jobs whose process stopped pulsing
                # (slept/woke or crashed container) and prune the finished-job backlog, so
                # ghosts don't linger and the jobs table (scanned by the panel + worklist)
                # stays small. Cross-process safe — keyed on the lease heartbeat, not origin.
                if time.time() - last_hygiene >= 900:
                    last_hygiene = time.time()
                    try:
                        reaped = jobs.reap_stalled()
                        if reaped:
                            print(f"[watch] hygiene: reaped {reaped} stalled job(s)")
                            # A reap frees the slot its ghost was holding — fill it now
                            # rather than a tick later.
                            jobs.promote_queued()
                    except Exception as exc:  # noqa: BLE001
                        print(f"[watch] hygiene error: {exc}")
                with _watch_step("danish-acquisition"):
                    if _sched_on("danish-acquisition"):
                        from .danish_acquisition import schedule_acquisition
                        schedule_acquisition(f, jobs)
                # Start a background job per due watch (so each shows in the Jobs panel
                # with progress) instead of running them inline where nothing can see them.
                with _watch_step("watches"):
                    due = f.due_watch_ids() if _sched_on("watches") else []
                    launched = 0
                    for wid in due:
                        w = f.get_watch(wid)
                        started = jobs.start("run-watch", f"watch: {w.get('name', wid)}", {"watch_id": wid})
                        if started.get("already_running"):
                            # Dedup covers running AND queued, so this is often a watch still
                            # WAITING from an earlier tick. Saying "still running" of a job
                            # that has not started sent me looking in the wrong place.
                            print(f"[watch] watch {wid} already {started.get('state', 'in flight')}"
                                  f"; skipping")
                        elif not started.get("paused"):
                            launched += 1
                    if launched:
                        print(f"[watch] started {launched} due watch job(s)"
                              + (f" ({len(due) - launched} already in flight)"
                                 if len(due) > launched else ""))
                # Overnight harvest: once per night, from 02:00 local, drain the WHOLE
                # routable hanging-reference queue. This is now the ONLY scheduled harvest —
                # the every-tick auto-drain is gone, because a drain that runs four times an
                # hour drags the whole post-process chain (counts, then a corpus-wide
                # PageRank rebuild) behind it, and the box spent its day rebuilding the
                # authority graph over a handful of newly-fetched documents.
                #
                # It still yields to user work: if an import or a manual harvest is running
                # it defers to a later tick — the window is "02:00 or later, if it hasn't
                # run today", so a busy 02:00 becomes 02:15 rather than a skipped night.
                # Singleton + resumable, so a multi-hour drain continues the next night if
                # it doesn't finish. Disable with RAGLEX_NIGHTLY_HARVEST=0.
                #
                # "Has it run today" is answered from the JOBS TABLE, not from a variable
                # in this process: the marker has to survive a restart, or every deploy
                # after 02:00 kicks off a fresh full drain (the first one did exactly that).
                now_local = time.localtime()
                with _watch_step("nightly harvest"):
                    if (now_local.tm_hour >= 2
                            and last_night_harvest_day != now_local.tm_yday
                            and _sched_on("nightly-harvest")
                            and int(os.environ.get("RAGLEX_NIGHTLY_HARVEST", "1") or 0)
                            and not _harvest_ran_today(f)):
                        busy = [j for j in jobs.list(limit=MAX_CONCURRENT_JOBS * 2)
                                if j["status"] == "running" and j["origin"] != "scheduler"]
                        if busy:
                            print(f"[watch] 02:00 nightly harvest: {len(busy)} user job(s) "
                                  f"running ({', '.join(sorted({j['kind'] for j in busy}))}); deferring")
                        else:
                            last_night_harvest_day = now_local.tm_yday
                            started = jobs.start(
                                "harvest-all", "overnight harvest — all routable references",
                                {"limit": int(os.environ.get("RAGLEX_NIGHTLY_HARVEST_LIMIT") or 100000),
                                 "min_citing": 1})
                            if started.get("already_running"):
                                print("[watch] 02:00 nightly harvest: a harvest-all is still running; skipping")
                            elif started.get("error"):
                                print(f"[watch] 02:00 nightly harvest: {started['error']}")
                            else:
                                print("[watch] 02:00 nightly harvest: draining all routable references")
                Config.from_env()  # refresh settings → env
                # Harvests index their own delta immediately. This daily source
                # reconciliation also picks up imports and newly introduced sources.
                with _watch_step("fulltext"):
                    if (_sched_on("fulltext") and _sched_window("fulltext")
                            and time.time() - last_fulltext >= (_sched_min("fulltext") or 1440) * 60):
                        started = jobs.start("queue-fulltext", "reconcile full-text coverage",
                                             {"origin": "scheduler"}, queue=True)
                        if not started.get("error") and not started.get("paused"):
                            last_fulltext = time.time()
                # Slow index drain: embed a bounded batch each tick so search coverage grows
                # on its own instead of waiting for someone to press the button. Same shape as
                # the worklist drain — bounded, resumable, and a singleton, so a long tick
                # simply continues next time rather than stacking passes over one queue.
                with _watch_step("auto-embed"):
                    embed_batch = int(os.environ.get("RAGLEX_AUTOEMBED") or 0)
                    if embed_batch > 0 and _sched_on("auto-embed"):
                        started = jobs.start("embed", f"auto-embed ({embed_batch}/tick)",
                                             {"limit": embed_batch})
                        if started.get("already_running"):
                            print("[watch] auto-embed: previous tick still running; skipping")
                        elif started.get("error"):
                            print(f"[watch] auto-embed: {started['error']}")
                # CanLII metadata/citator enrichment drains a few Canadian decisions each
                # pass — but the CanLII key is hard rate-limited (free tier), so one manual
                # click only ever does a handful before the budget ledger says stop, leaving
                # the backlog stranded. Drain it on a cadence instead: a singleton job every
                # ~15 min (RAGLEX_CANLII_ENRICH = batch size), metered by the budget — spent
                # ticks return fast without real API calls, replenished ones make progress.
                with _watch_step("canlii-enrich"):
                    canlii_batch = int(os.environ.get("RAGLEX_CANLII_ENRICH") or 0)
                    if canlii_batch > 0 and _sched_on("canlii-enrich") and time.time() - last_canlii >= 900:
                        last_canlii = time.time()
                        started = jobs.start("canlii-enrich",
                                             f"CanLII enrich ({canlii_batch}/pass)",
                                             {"limit": canlii_batch})
                        if started.get("error"):
                            print(f"[watch] canlii-enrich: {started['error']}")
                # Link whatever has become linkable since the last tick. Resolution is a
                # set-based SQL pass — ~9s to flip 64k edges — but it only ran at the END
                # of a job, so during a multi-hour extraction every freshly-extracted
                # citation sat pending even when its target was already held. That is why
                # ECHR judgments could hold 67k unresolved references to each other and to
                # Convention articles the corpus had all along. Cheap enough to just do
                # regularly, which keeps the graph live rather than back-filled in lumps.
                if time.time() - last_resolve >= 300:
                    last_resolve = time.time()
                    # inline work yields to readers just as jobs do
                    interactive.throttle_for_interactive()
                    try:
                        res = f.resolve_new(after_id=resolve_cursor,
                                            pause=interactive.throttle_for_interactive)
                        resolve_cursor = res["cursor"]
                        if res.get("resolved"):
                            print(f"[watch] resolve: linked {res['resolved']} edge(s)")
                    except Exception as exc:  # noqa: BLE001 — never kill the tick loop
                        print(f"[watch] resolve failed: {exc}")
                with _watch_step("resolve-sweep"):
                    if (_sched_on("resolve-sweep") and _sched_window("resolve-sweep")
                            and time.time() - last_sweep
                            >= (_sched_min("resolve-sweep") or 1380) * 60):
                        last_sweep = time.time()
                        jobs.start("resolve-sweep", "nightly citation resolution", {})
                # Once a day: pull EU case names/subjects from the EUR-Lex webservice
                # (batched, skipping known-empty CELEXes). No-op without creds. The service
                # 500s for days at a time; when it does, stop asking until tomorrow rather
                # than grinding the whole batch against it every tick.
                with _watch_step("title backfill"):
                    if time.time() - last_backfill >= 86400 and time.time() >= eurlex_broken_until:
                        last_backfill = time.time()
                        bf = f.backfill_titles()
                        if bf.get("provider_down"):
                            eurlex_broken_until = time.time() + 86400
                            print("[watch] eurlex backfill: service erroring; backing off 24h")
                        elif bf.get("titled") or bf.get("subject_tags_added"):
                            print(f"[watch] eurlex backfill: {bf}")
                # Hourly: re-pull legislation whose outstanding-effects re-check is due
                # (§0). Bounded; usually a no-op (backoff is weeks). Only touches items
                # already flagged stale — never the whole corpus.
                #
                # This was the one recurring task in this loop that consulted neither its
                # enable toggle nor its cadence: the settings UI offered a switch for
                # "effects" that did nothing, because the interval was hardcoded here.
                with _watch_step("effects"):
                    if (_sched_on("effects")
                            and time.time() - last_effects >= (_sched_min("effects") or 60) * 60):
                        last_effects = time.time()
                        ef = f.refresh_effects(limit=int(os.environ.get("RAGLEX_EFFECTS_BATCH") or 10))
                        if ef.get("checked"):
                            print(f"[watch] effects refresh: checked {ef['checked']}, "
                                  f"cleared {ef['cleared']}, still outstanding {ef['still_outstanding']}")
                        # Affecting-side: scan a few held acts for the changes they make and
                        # push those out to the instruments they affect (flag held affected
                        # acts for re-pull). Bounded; scanned once per ~90d per act.
                        pc = f.propagate_changes(limit=int(os.environ.get("RAGLEX_CHANGES_BATCH") or 3))
                        if pc.get("flagged") or pc.get("edges"):
                            print(f"[watch] changes propagate: scanned {pc['scanned']}, "
                                  f"flagged {pc['flagged']} for re-pull, {pc['edges']} amends edge(s)")
                        # Direct staleness check: HEAD what we hold against what the publisher
                        # now serves. Catches the act revised in place that no changes feed
                        # names and whose effects backlog is already zero — invisible to both
                        # passes above. Header-only, so a few hundred cost almost nothing.
                        cu = f.check_uk_currency(
                            limit=int(os.environ.get("RAGLEX_CURRENCY_BATCH") or 200))
                        if cu.get("stale"):
                            print(f"[watch] uk currency: checked {cu['checked']}, "
                                  f"{cu['stale']} stale → flagged for re-pull")
                # Weekly: refresh the roll-ups the front page + worklist + Unresolved
                # worklist read (citation frequencies, source/shape/leg-type stats, and the
                # ~96s pending-reference worklist). These are corpus-wide aggregates that
                # barely move between page loads but cost a lot to recompute, so an hourly
                # rebuild was a big share of the box's recurring load — weekly, plus the
                # front-page "Refresh" button, keeps reads instant without that churn.
                # Override with RAGLEX_STATS_REFRESH_SECS.
                with _watch_step("counts"):
                    _stats_secs = float(os.environ.get("RAGLEX_STATS_REFRESH_SECS") or 604800)
                    # Route the periodic roll-ups through the job table (not an inline call) so
                    # they share the singleton lock with the post-harvest chain (jobs._chain_
                    # postprocess) — two PageRank walks racing the relations table is exactly the
                    # double-work that made the box sluggish — and show up in the Jobs panel.
                    if (_sched_on("counts") and _sched_window("counts")
                            and time.time() - last_counts >= min(
                                _stats_secs, (_sched_min("counts") or 10080) * 60)):
                        last_counts = time.time()
                        jobs.start("rebuild-citation-counts", "stats roll-up", {})
                # Weekly, at 04:00 by default: recompute the PageRank authority roll-up
                # (design §3a) — search fusion, the citator, related docs and 'most
                # authoritative' sort all read it. It is a whole-graph walk and it feeds
                # RANKING only, so it runs on a clock in the quiet hours rather than
                # chasing each harvest; both cadence and hour are settable per task.
                with _watch_step("authority"):
                    if (_sched_on("authority") and _sched_window("authority")
                            and time.time() - last_authority
                            >= (_sched_min("authority") or 10080) * 60):
                        last_authority = time.time()
                        jobs.start("rebuild-authority", "authority (PageRank) rebuild", {})
                # The whole-database ANALYZE can take minutes. Running it
                # inline at every boot blocked the scheduler and repeatedly
                # hit the request timeout while readers were using the disk.
                with _watch_step("analyze"):
                    if (_sched_on("analyze") and _sched_window("analyze")
                            and time.time() - last_analyze >= (_sched_min("analyze") or 1380) * 60):
                        started = jobs.start("maintenance-run", analyze_label, {"steps": ["analyze"]})
                        if started.get("job_id"):
                            last_analyze = time.time()
                        elif started.get("error"):
                            print(f"[watch] analyze: {started['error']}")
                # Serial DB maintenance + safe repair pass — OFF by default; enable via the
                # schedule toggles. One job, one task at a time (never over-parallelises).
                with _watch_step("maintenance"):
                    if _sched_on("maintenance") and time.time() - last_maint >= (_sched_min("maintenance") or 1440) * 60:
                        last_maint = time.time()
                        started = jobs.start("maintenance-run", "scheduled DB maintenance + repair", {})
                        if started.get("error"):
                            print(f"[watch] maintenance: {started['error']}")
                # Republish the configured static editions into the export folder — OFF by
                # default; enabled (and given its cadence) from Settings ▸ Static exports.
                # Writes the folder only: a scheduled run has no browser to hand a zip to.
                with _watch_step("static-bundle"):
                    if (_sched_on("static-bundle")
                            and time.time() - max(last_static_bundle, last_full_refresh_epoch(f.config))
                            >= (_sched_min("static-bundle") or 10080) * 60):
                        from .static_bundle import load_config as _bundle_config
                        if _bundle_config(f.config).get("items"):
                            started = jobs.start(
                                "static-bundle", bundle_label, {"zip": False, "refresh": True})
                            if started.get("error"):
                                print(f"[watch] static bundle: {started['error']}")
                            elif started.get("job_id"):
                                last_static_bundle = time.time()
                                print("[watch] static bundle: rebuilding the export folder")
                # Weekly reverse sweep of Cellar's finite sector-0 catalogue. This is more
                # efficient than walking every base act and asking whether it happens to
                # have consolidations; held rows deduplicate before any Formex download.
                with _watch_step("eu-consolidations"):
                    if (_sched_on("eu-consolidations")
                            and time.time() - last_eu_consolidations
                            >= (_sched_min("eu-consolidations") or 10080) * 60):
                        last_eu_consolidations = time.time()
                        started = jobs.start(
                            "harvest-source",
                            "scheduled EU consolidation sweep (CELLAR sector-0)",
                            {
                                "source": "eu-legislation",
                                "backfill": True,
                                "max_pages": None,
                                "options": {"consolidations_only": "true"},
                                "force_full": True,
                                "resume_unfinished": True,
                            },
                        )
                        if started.get("error"):
                            print(f"[watch] eu-consolidations: {started['error']}")
                # Daily pending C/T docket: CN/TN OJ application notices remain visible
                # (and carry a Pending: title) until the same CELLAR dossier supplies a
                # full English CJ/CO/TJ/TO decision. The adapter rechecks resolved dossier
                # members so a late English translation retires the notice automatically.
                with _watch_step("eu-pending-cases"):
                    if (_sched_on("eu-pending-cases")
                            and time.time() - last_eu_pending_cases
                            >= (_sched_min("eu-pending-cases") or 1440) * 60):
                        # Retire from what is HELD before harvesting more. The feed can only
                        # retire a notice on a pass that re-enumerates its decision, so a
                        # judgment harvested by the ordinary CJEU watch never reached its
                        # notice; this local sweep closes that gap in both harvest orders.
                        try:
                            swept = f.retire_resolved_pending_notices()
                            if swept.get("retired"):
                                print(f"[watch] eu-pending-cases: retired "
                                      f"{swept['retired']} resolved notice(s)")
                        except Exception as exc:  # noqa: BLE001 — never kill the tick
                            print(f"[watch] eu-pending-cases: retirement sweep failed: {exc}")
                        # …then the joins, which same-number pairing cannot see at all: a
                        # judgment in joined cases carries only the LEAD case's CELEX, so the
                        # member cases' notices stay "Pending:" for ever unless CELLAR is
                        # asked who was joined into whom.
                        try:
                            joined = f.retire_joined_pending_notices()
                            if joined.get("retired"):
                                print(f"[watch] eu-pending-cases: retired "
                                      f"{joined['retired']} joined-case notice(s)")
                        except Exception as exc:  # noqa: BLE001 — never kill the tick
                            print(f"[watch] eu-pending-cases: joined-case sweep failed: {exc}")
                        started = jobs.start(
                            "harvest-source", "EU pending C/T cases (CELLAR)",
                            {
                                "source": "eu-cellar",
                                "backfill": False,
                                "max_pages": None,
                                "options": {"pending_cases": True},
                                "watermark_key": "eu-pending-cases",
                                "resume_unfinished": True,
                            },
                        )
                        if started.get("error"):
                            print(f"[watch] eu-pending-cases: {started['error']}")
                        elif started.get("already_running"):
                            print("[watch] eu-pending-cases: matching harvest still running; retrying next tick")
                        elif started.get("paused"):
                            print("[watch] eu-pending-cases: scheduler paused; retrying next tick")
                        else:
                            last_eu_pending_cases = time.time()
                            print(f"[watch] eu-pending-cases: started {started['job_id']}")
                # EU legislative-change enrichment — harvest act-to-act CDM relations so old
                # directives learn they were repealed/recast. Off by default; enable via toggles.
                with _watch_step("eu-legislation-enrich"):
                    if _sched_on("eu-legislation-enrich") and time.time() - last_eu_enrich >= (_sched_min("eu-legislation-enrich") or 1440) * 60:
                        last_eu_enrich = time.time()
                        started = jobs.start("enrich-eu-legislation", "EU legislation enrich (CELLAR)",
                                             {"limit": int(os.environ.get("RAGLEX_EU_ENRICH_BATCH") or 300)})
                        if started.get("error"):
                            print(f"[watch] eu-enrich: {started['error']}")
                # CJEU case names + subject tags from the EUR-Lex webservice. Off by default:
                # it needs credentials, and without them it is a no-op. As a JOB, not an
                # inline call — it makes one external call per 50 cases and used to block
                # whatever triggered it until the whole batch came back.
                with _watch_step("eu-case-names"):
                    if _sched_on("eu-case-names") and time.time() - last_eu_case_names >= (_sched_min("eu-case-names") or 1440) * 60:
                        last_eu_case_names = time.time()
                        started = jobs.start("backfill-eu-case-names", "EU case names + subjects (EUR-Lex)",
                                             {"limit": int(os.environ.get("RAGLEX_EU_TITLE_BATCH") or 500)})
                        if started.get("error"):
                            print(f"[watch] eu-case-names: {started['error']}")
                # Weekly: top up the statute gazetteer from legislation.gov.uk, so acts
                # passed after the vendored lists were cut still confirm by name.
                with _watch_step("gazetteer"):
                    if _sched_on("gazetteer") and time.time() - last_gazetteer >= (_sched_min("gazetteer") or 10080) * 60:
                        last_gazetteer = time.time()
                        gz = f.refresh_statute_gazetteer()
                        if gz.get("added"):
                            print(f"[watch] statute gazetteer: +{gz['added']} new act(s)")
                # Push the alerts a solo operator can't get by watching a dashboard —
                # to RAGLEX_ALERT_WEBHOOK if set, otherwise the log. Deduped by (code,
                # subject) so a standing condition isn't re-pushed every check.
                with _watch_step("alerts"):
                    if _sched_on("alerts") and time.time() - last_alerts >= (_sched_min("alerts") or 360) * 60:
                        last_alerts = time.time()
                        interactive.throttle_for_interactive()
                        for alert in f.push_alerts(seen=pushed_alerts):
                            print(f"[watch] ALERT {alert['code']} {alert['subject']}: {alert['message']}")
            except Exception as exc:  # noqa: BLE001 — a scheduler must not die on one error
                print(f"[watch] tick error: {exc}")
            time.sleep(args.interval)
    return 0


def cmd_frontier(args: argparse.Namespace) -> int:
    """The citation frontier (§5a): forms the corpus cites but doesn't yet hold,
    grouped by (form, jurisdiction, adapter) and ranked by frequency."""
    from .facade import Facade

    rows = Facade(Config.from_env())._citation_frontier(limit=args.limit, only_unharvestable=args.needs_adapter)
    if not rows:
        print("no unresolved citation frontier — corpus holds everything it cites")
        return 0
    print(f"{'occ':>5} {'cands':>5} {'docs':>4}  form / jurisdiction / adapter")
    for r in rows:
        flag = r["adapter"] or "⚠ no adapter — build one"
        print(f"{r['occurrences']:>5} {r['candidates']:>5} {r['documents']:>4}  "
              f"{r['form']} [{r['jurisdiction'] or '?'}] → {flag}   e.g. {r['sample']}")
    return 0


def cmd_import_bailii(args: argparse.Namespace) -> int:
    """Bulk-import the BAILII full-text corpus, recovering case names from the index CSV
    and keying each judgment by the neutral citation its path encodes (§5b)."""
    from .facade import Facade

    f = Facade(Config.from_env())
    print(f"importing {args.jsonl} (names from {args.csv or 'text headers only'})…")
    st = f.import_bailii_corpus(
        jsonl_path=args.jsonl, names_csv=args.csv, out_jsonl=args.out,
        batch=args.batch, limit=args.limit, match_reports=args.match_reports,
        on_progress=lambda **p: None,
    )
    print(f"  total={st['total']} imported={st['imported']} secondary={st['secondary']} "
          f"named={st['named']} no_slug={st['no_slug']}")
    print(f"  aliases minted={st['aliases']} citation_mismatch={st['citation_mismatch']} "
          f"extracted={st['extracted']} resolved_edges={st['resolved_edges']}")
    if "report_matched" in st:
        print(f"  report citations linked={st['report_matched']}")
    return 0


def cmd_import_westlaw(args: argparse.Namespace) -> int:
    """Import a folder (or zip) of Westlaw ``.rtf`` case exports, keying each by its
    strongest identity (neutral-citation slug → ECLI → Westlaw-id) and minting every
    parallel report citation as an alias (§5b)."""
    import os

    from .facade import Facade

    f = Facade(Config.from_env())
    is_zip = args.path.lower().endswith(".zip") or os.path.isfile(args.path)
    print(f"importing Westlaw RTFs from {args.path}…")
    if is_zip and args.path.lower().endswith(".zip"):
        st = f.import_westlaw_zip(zip_path=args.path, limit=args.limit,
                                  on_progress=lambda **p: None)
    else:
        st = f.import_westlaw_dir(dir_path=args.path, limit=args.limit,
                                  on_progress=lambda **p: None)
    print(f"  total={st['total']} imported={st['imported']} superseded={st['superseded']} "
          f"merged={st['merged']} secondary={st['secondary']} unparseable={st['unparseable']}")
    print(f"  aliases minted={st['aliases']} extracted={st['extracted']} "
          f"resolved_edges={st['resolved_edges']}")
    return 0


def cmd_map_assimilated(args: argparse.Namespace) -> int:
    """Map assimilated UK regulations' articles onto their EU originals."""
    from .facade import Facade

    st = Facade(Config.from_env()).map_assimilated_provisions(
        stable_id=args.id, apply=args.apply, limit=args.limit,
        on_progress=lambda **p: None)
    verb = "wrote" if args.apply else "would write"
    print(f"instruments={st['instruments']} {verb}={st['mappings']} mappings "
          f"(+{st['predecessor_mappings']} predecessor, "
          f"{st['skipped_no_segments']} skipped for lack of segments)")
    for e in st["plan"][:25]:
        print(f"  {e['uk']} \u2190 {e['eu']}: {e['articles']} articles "
              f"(EU-only {e['dropped_in_uk']}, UK-only {e['uk_only']})")
    if not args.apply and st["mappings"]:
        print("\n(dry run \u2014 re-run with --apply)")
    return 0


def cmd_merge_assimilated(args: argparse.Namespace) -> int:
    """Fold assimilated EU law held under both legislation.gov.uk paths onto one node."""
    from .facade import Facade

    st = Facade(Config.from_env()).merge_assimilated_duplicates(
        apply=args.apply, limit=args.limit, on_progress=lambda **p: None)
    verb = "folded" if args.apply else "would fold"
    # ``changes`` is truncated for the payload; the COUNT is scanned-minus-untouched, or
    # the run reports "would fold=5000" for an 11,990-row plan.
    planned = st["scanned"] - st["unchanged"]
    merged = st["merged"] if args.apply else sum(
        1 for c in st["changes"] if c["kind"] == "merge")
    print(f"scanned={st['scanned']} {verb}={planned} "
          f"(merged={merged}{'' if args.apply else '+ of the first %d shown' % len(st['changes'])} "
          f"unchanged={st['unchanged']})")
    for c in st["changes"][:30]:
        print(f"  {c['kind']:6} {c['old']}  \u2192  {c['new']}")
    if len(st["changes"]) > 30:
        print(f"  \u2026 and {len(st['changes']) - 30} more")
    if not args.apply and st["changes"]:
        print("\n(dry run \u2014 re-run with --apply)")
    return 0


def cmd_rekey_govuk(args: argparse.Namespace) -> int:
    """Move GOV.UK documents onto the shared ``govuk/<base_path>`` namespace so the
    feeds dedupe. Dry run by default; ``--apply`` performs the re-keys."""
    from .facade import Facade

    st = Facade(Config.from_env()).rekey_govuk_ids(
        apply=args.apply, limit=args.limit, on_progress=lambda **p: None)
    verb = "re-keyed" if args.apply else "would re-key"
    # On a dry run nothing has moved, so the applied counters are all zero — count the
    # plan instead, or the run reports "would re-key=3 (merged=0 renamed=0)".
    merged = st["merged"] if args.apply else sum(
        1 for c in st["changes"] if c["kind"] == "merge")
    renamed = st["rekeyed"] if args.apply else len(st["changes"]) - merged
    print(f"scanned={st['scanned']} {verb}={len(st['changes'])} "
          f"(merged={merged} renamed={renamed} unchanged={st['unchanged']})")
    for c in st["changes"][:40]:
        print(f"  {c['kind']:6} {c['old']}  →  {c['new']}")
    if len(st["changes"]) > 40:
        print(f"  … and {len(st['changes']) - 40} more")
    if not args.apply and st["changes"]:
        print("\n(dry run — re-run with --apply to perform these re-keys)")
    return 0


def cmd_refix_westlaw(args: argparse.Namespace) -> int:
    """Repair already-imported Westlaw documents whose id predates the current identity
    rules (opaque ``westlaw:<hash>`` → the report-citation slug), cascading every
    reference. Dry run by default; ``--apply`` performs the re-keys."""
    from .facade import Facade

    st = Facade(Config.from_env()).refix_westlaw_imports(
        apply=args.apply, on_progress=lambda **p: None)
    verb = "re-keyed" if args.apply else "would re-key"
    print(f"scanned={st['scanned']} {verb}={len(st['changes'])} "
          f"(merged={st['merged']} unchanged={st['unchanged']})")
    for c in st["changes"][:40]:
        print(f"  {c['kind']:8} {c['old']}  →  {c['new']}")
    if not args.apply and st["changes"]:
        print("\n(dry run — re-run with --apply to perform these re-keys)")
    return 0


def cmd_repair_ecr(args: argparse.Namespace) -> int:
    """Re-chain dead ECR aliases (``ECR → CELEX`` where the CELEX names no held doc) to the
    held judgment's ECLI, guarded by the report series. Dry run unless ``--apply``."""
    from .facade import Facade

    f = Facade(Config.from_env())
    st = f.repair_ecr_aliases(apply=args.apply, on_progress=lambda **p: None)
    verb = "repaired" if args.apply else "would repair"
    print(f"scanned={st['scanned']} {verb}={len(st['changes'])} "
          f"(already_ok={st['already_ok']} skipped_series={st['skipped_series']} "
          f"skipped_unheld={st['skipped_unheld']})")
    for c in st["changes"][:30]:
        print(f"  {c['alias']}  {c['was']} → {c['now']}")
    if args.apply and len(st["changes"]):
        r = f.resolve()
        print(f"resolve: resolved={r['resolved']} still_pending={r['still_pending']}")
    return 0


def cmd_rescan(args: argparse.Namespace) -> int:
    """Full fresh relink: re-extract every document, then run the whole resolution chain
    (§5). Reports each fix's contribution."""
    import json as _json

    from .facade import Facade

    rep = Facade(Config.from_env()).rescan(
        limit=args.limit, parallel=not args.no_parallel,
        stale_days=getattr(args, "stale_days", None), on_progress=lambda **p: None)
    print(_json.dumps(rep, indent=2))
    return 0


def cmd_match_legislation(args: argparse.Namespace) -> int:
    """Resolve name-only statute references against the titles of held legislation (§5b)."""
    from .facade import Facade

    st = Facade(Config.from_env()).match_named_legislation(limit=args.limit, on_progress=lambda **p: None)
    print(f"  held_titles={st['held_titles']} candidate_refs={st['candidates']} "
          f"aliases minted={st['aliased']} resolved_edges={st['resolved_edges']}")
    return 0


def cmd_match_echr(args: argparse.Namespace) -> int:
    """Link EHRR citations to held ECtHR cases by name+year (§5c)."""
    from .facade import Facade

    st = Facade(Config.from_env()).match_echr_reports(on_progress=lambda **p: None)
    print(f"  ehrr_strings={st['ehrr_strings']} aliases minted={st['aliased']} "
          f"unmatched={st['missing']} resolved_edges={st['resolved_edges']}")
    return 0


def cmd_mine_parallel(args: argparse.Namespace) -> int:
    """Mine parallel (co-referent) citations from judgment text and alias each cluster to
    its held case (§5c)."""
    from .facade import Facade

    st = Facade(Config.from_env()).mine_parallel_citations(
        limit_docs=args.limit_docs, coref=not args.no_coref, on_progress=lambda **p: None)
    print(f"  docs scanned={st['docs']} adjacency_groups={st['adjacency_groups']} "
          f"clusters={st['clusters']}")
    print(f"  anchored={st['anchored']} pending_clusters={st['pending_clusters']} "
          f"aliases minted={st['aliased']} resolved_edges={st['resolved_edges']}")
    return 0


def cmd_index(_: argparse.Namespace) -> int:
    """Build the pgvector HNSW index (Postgres only; §7)."""
    from .facade import Facade

    result = Facade(Config.from_env()).create_index()
    if result["created"]:
        print(f"created HNSW index for {result['dimensions']}-dim vectors")
    else:
        print(f"no index created (backend={result['backend']}; pgvector only)")
    return 0


def cmd_migrate(_: argparse.Namespace) -> int:
    """One-off data migration after an upgrade: backfill candidate_id/raw_fold on edges
    written before those columns existed (§5b), then rebuild the citation-frequency
    roll-up. Idempotent — safe to re-run."""
    from .facade import Facade

    f = Facade(Config.from_env())
    print("backfilling edge candidate ids (may take a few minutes over a large graph)…")
    bf = f.backfill_edge_keys(on_progress=lambda **p: None)
    print(f"  backfilled {bf['strings_backfilled']} distinct citation strings")
    print("minting aliases implied by held documents (ECHR appno → ECLI)…")
    with f._open() as (cat, _rs, _ts):
        am = cat.backfill_alias_from_meta()
    print(f"  minted {am.get('echr_appno', 0)} ECHR application-number aliases")
    print(f"  minted {am.get('ca_french_neutral', 0)} Canadian French-neutral aliases")
    print("resolving now-linkable edges…")
    res = f.resolve()
    print(f"  resolved {res.get('resolved', 0)} edge(s)")
    print("rebuilding the citation-frequency roll-up…")
    cc = f.rebuild_citation_counts()
    print(f"  {cc['candidates']} distinct candidates")
    return 0


def cmd_embed(args: argparse.Namespace) -> int:
    from .embeddings import EmbedStage

    config = Config.from_env()
    catalogue, _rawstore, textstore = _open(config)
    try:
        provider = config.make_provider()
        if not provider.health():
            print(f"embedding provider {provider.name!r} is not healthy (missing key?)")
            return 1
        stats = EmbedStage(catalogue, provider, textstore=textstore).run(limit=args.limit)
        print(stats.summary())
        return 0
    finally:
        catalogue.close()


def cmd_embed_export(args: argparse.Namespace) -> int:
    """Export chunk shards for the offline (HPC) embed pass — see hpc/README.md."""
    from .embeddings.offline import export_shards

    config = Config.from_env()
    catalogue, _rawstore, textstore = _open(config)
    try:
        stats = export_shards(
            catalogue, textstore, args.out,
            model=args.model, model_version=args.revision, dimensions=args.dimensions,
            chunks_per_shard=args.shard_size, limit=args.limit,
            include_doc_text=not args.no_doc_text, doc_vector=not args.no_doc_vector,
            on_progress=lambda **p: print(
                f"\r  {p.get('stage')} {p.get('done')}/{p.get('total')}", end="", flush=True),
        )
        print(f"\nexported {stats.documents} docs / {stats.chunks} chunks "
              f"into {stats.shards} shards at {args.out}"
              + (f" (skipped {stats.skipped_no_text} with no text)" if stats.skipped_no_text else ""))
        print("next: rsync the directory to the cluster and run the array job — see hpc/README.md")
        return 0
    finally:
        catalogue.close()


def cmd_embed_import(args: argparse.Namespace) -> int:
    """Import vector shards produced on the cluster back into the catalogue."""
    from .embeddings.offline import import_shards

    config = Config.from_env()
    catalogue, *_ = _open(config)
    try:
        stats = import_shards(
            catalogue, args.dir,
            on_progress=lambda **p: print(
                f"\r  {p.get('stage')} {p.get('done')}/{p.get('total')} {p.get('item', '')}",
                end="", flush=True),
        )
        print(f"\nimported {stats.shards_imported} shards "
              f"({stats.documents} docs / {stats.chunks} chunks); "
              f"skipped {stats.shards_skipped} already-imported; "
              f"{stats.shards_missing_vectors} still awaiting vectors")
        if stats.shards_imported and not stats.shards_missing_vectors:
            print("all shards in. Now: set RAGLEX_EMBED_PROVIDER=tei (+ model/dims to match), "
                  "start the serving container, and run `raglex index` to build the HNSW index.")
        return 0
    finally:
        catalogue.close()


def cmd_probes(args: argparse.Namespace) -> int:
    """Corpus-integrity probes (§8) — see ops/probes.py."""
    from .ops.probes import run_probes, run_repair

    config = Config.from_env()
    catalogue, *_ = _open(config)
    try:
        if args.repair:
            print(json.dumps(run_repair(catalogue, args.repair), indent=2))
            print("NB: run rebuild-citation-counts if the repair touched citations.")
            return 0
        results = run_probes(catalogue, only=args.only.split(",") if args.only else None)
        worst = 0
        for p in results:
            flag = {"critical": "✗", "warn": "!", "info": "·"}.get(p.severity, "?")
            print(f"{flag} {p.name}: {p.count}  ({p.severity})"
                  + ("  [repairable]" if p.repairable and p.count > 0 else ""))
            if p.count > 0:
                print(f"    {p.description}")
                for s in p.samples:
                    print(f"    e.g. {s}")
            if p.count > 0 and p.severity == "critical":
                worst = 1
        return worst
    finally:
        catalogue.close()


def cmd_audit_misses(args: argparse.Namespace) -> int:
    """Unconsumed-cue scan: citation-shaped residue the grammars did NOT extract."""
    from .citations.audit import audit_sample

    config = Config.from_env()
    catalogue, _rawstore, textstore = _open(config)
    try:
        report = audit_sample(catalogue, textstore, sample=args.sample,
                              doc_type=args.doc_type, source=args.source, seed=args.seed)
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0
    finally:
        catalogue.close()


def cmd_audit_recall(args: argparse.Namespace) -> int:
    """Text-extraction recall against a source's structured (adapter-supplied) edges."""
    from .citations.audit import audit_structured_recall

    config = Config.from_env()
    catalogue, *_ = _open(config)
    try:
        report = audit_structured_recall(catalogue, source=args.source,
                                         sample=args.sample, seed=args.seed)
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0
    finally:
        catalogue.close()


def cmd_bench(args: argparse.Namespace) -> int:
    """Known-item retrieval benchmark from the corpus's own citations (design §5)."""
    from .retrieval.bench import run_bench

    config = Config.from_env()
    catalogue, _rawstore, textstore = _open(config)
    try:
        provider = config.make_provider()
        if not provider.health():
            print(f"embedding provider {provider.name!r} is not healthy")
            return 1
        report = run_bench(catalogue, textstore, provider,
                           queries=args.queries, k=args.k, seed=args.seed)
        print(json.dumps(report, indent=2))
        out_dir = Path(config.data_dir) / "bench"
        out_dir.mkdir(parents=True, exist_ok=True)
        stamp = report["family"].replace("/", "_") + "-" + report["ran_at"][:19].replace(":", "")
        (out_dir / f"{stamp}.json").write_text(json.dumps(report, indent=2))
        print(f"saved to {out_dir / (stamp + '.json')}")
        return 0
    finally:
        catalogue.close()


def cmd_search(args: argparse.Namespace) -> int:
    from .retrieval import SearchEngine

    config = Config.from_env()
    catalogue, *_ = _open(config)
    try:
        filters: dict = {}
        if args.source:
            filters["source"] = args.source
        if args.doc_type:
            filters["doc_type"] = args.doc_type
        if args.year_from:
            filters["year_from"] = args.year_from
        if args.tag:
            filters["tag"] = args.tag

        engine = SearchEngine(catalogue, config.make_provider())
        hits = engine.search(args.query, k=args.k, filters=filters or None)
        if not hits:
            print("no results (have you run `raglex embed`?)")
            return 0
        for i, h in enumerate(hits, 1):
            label = h.ecli or h.title or h.doc_id
            print(f"\n[{i}] {label}  ({h.source}/{h.court})  score={h.score:.4f}")
            snippet = h.chunk_text[:240].replace("\n", " ")
            print(f"    · {h.structural_unit} chars {h.char_start}-{h.char_end}")
            print(f"    {snippet}")
            if h.neighbours and h.neighbours.neighbours:
                for nb in h.neighbours.neighbours[:3]:
                    arrow = "->" if nb.direction == "out" else "<-"
                    print(f"      {arrow} {nb.relationship_type}: {nb.dst_id}  {nb.title or ''}")
        return 0
    finally:
        catalogue.close()


def cmd_tag(args: argparse.Namespace) -> int:
    config = Config.from_env()
    catalogue, *_ = _open(config)
    engine = RuleEngine(catalogue)
    try:
        if args.tag_command == "list":
            for r in catalogue.list_rules():
                flag = "on " if r["enabled"] else "off"
                print(f"  #{r['rule_id']} [{flag}] {r['tag']:<18} v{r['version']}  {r['note'] or ''}")
        elif args.tag_command == "run":
            results = [engine.run_rule(args.rule)] if args.rule else engine.run_all()
            for res in results:
                print(res.summary())
        elif args.tag_command == "preview":
            rule = catalogue.get_rule(args.rule)
            if rule is None:
                print(f"no rule {args.rule}")
                return 1
            res = engine.preview(rule["tag"], json.loads(rule["condition_tree_json"]),
                                 scope=json.loads(rule["scope_json"]))
            print(res.summary())
            for sid, title in res.sample:
                print(f"    {sid}  {title or ''}")
        elif args.tag_command == "show":
            for t in catalogue.tags_for(args.stable_id):
                print(f"  {t['tag']:<18} method={t['method']} rule={t['assigned_by_rule_id']}")
        elif args.tag_command == "group":
            rows = catalogue.documents_with_tag(args.tag)
            print(f"{len(rows)} documents tagged {args.tag!r}")
            for row in rows[: args.limit]:
                print(f"    {row['stable_id']}  {row['title'] or ''}")
        return 0
    finally:
        catalogue.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="raglex", description=__doc__)
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="harvest one source")
    run.add_argument("source", help="source key (see `raglex sources`)")
    run.add_argument("--backfill", action="store_true", help="ignore watermark, page deep")
    run.add_argument("--since", help="backfill start date YYYY-MM-DD")
    run.add_argument("--max-pages", type=int, default=None, help="bound the backfill")
    run.add_argument(
        "--opt", "-o", action="append", metavar="KEY=VALUE",
        help="adapter option, repeatable (e.g. -o legislation_celex=32004R0139)",
    )
    run.add_argument("--no-resolve", action="store_true", help="skip the post-harvest resolution pass")
    run.add_argument("--no-tag", action="store_true", help="skip the post-harvest tag-rule pass")
    run.set_defaults(func=cmd_run)

    res = sub.add_parser("resolve", help="resolve pending citation edges (§5b)")
    res.set_defaults(func=cmd_resolve)

    wl = sub.add_parser("worklist", help="most-cited citations not yet in the corpus")
    wl.add_argument("--limit", type=int, default=50)
    wl.set_defaults(func=cmd_worklist)

    src = sub.add_parser("sources", help="list registered adapters")
    src.set_defaults(func=cmd_sources)

    st = sub.add_parser("status", help="show a source's watermark and run-state")
    st.add_argument("source")
    st.set_defaults(func=cmd_status)

    dash = sub.add_parser("dashboard", help="ops dashboard: source health + queues + alerts (§8)")
    dash.set_defaults(func=cmd_dashboard)

    stat = sub.add_parser("stats", help="corpus stats: counts by doc_type/source/tag (§8)")
    stat.set_defaults(func=cmd_stats)

    al = sub.add_parser("alerts", help="compute + push alerts (§8)")
    al.set_defaults(func=cmd_alerts)

    srv = sub.add_parser("serve", help="run the ops/research web API (needs the web extra)")
    srv.add_argument("--host", default="127.0.0.1")
    srv.add_argument("--port", type=int, default=8000)
    srv.set_defaults(func=cmd_serve)

    mc = sub.add_parser("mcp", help="run the MCP server (all API ops as tools)")
    mc.add_argument("--http", action="store_true", help="HTTP transport instead of stdio")
    mc.set_defaults(func=cmd_mcp)

    hp = sub.add_parser("hash-password",
                        help="hash a web-auth password for RAGLEX_{ADMIN,READER}_PASSWORD_HASH")
    hp.add_argument("password", nargs="?", help="password (omit to be prompted, not echoed)")
    hp.set_defaults(func=cmd_hash_password)

    mnt = sub.add_parser("maintain",
                         help="serial DB maintenance + safe repair pass (one task at a time)")
    mnt.add_argument("--no-repairs", action="store_true")
    mnt.add_argument("--no-rescans", action="store_true")
    mnt.add_argument("--no-rollups", action="store_true")
    mnt.add_argument("--plan", action="store_true", help="print the step queue and exit")
    mnt.set_defaults(func=cmd_maintain)

    sch = sub.add_parser("schedule", help="list/toggle recurring scheduler tasks (on/off + cadence)")
    sch.add_argument("action", nargs="?", default="list", choices=["list", "on", "off", "every", "reset"])
    sch.add_argument("name", nargs="?", help="task name (for on/off/every/reset)")
    sch.add_argument("minutes", nargs="?", type=int, help="cadence minutes (for 'every')")
    sch.set_defaults(func=cmd_schedule)

    static = sub.add_parser(
        "export-static",
        help="self-contained HTML edition of a held law and the documents mentioning it",
    )
    static.add_argument("stable_id", help="held law/document id (for example 32016R0679)")
    static.add_argument("-o", "--output", help="output .html path (default: data/exports/...)")
    static.add_argument(
        "--max-snippets", type=int, default=4,
        help="citation excerpts kept per citing document (default 4, maximum 12)",
    )
    static.set_defaults(func=cmd_export_static)

    hpc = sub.add_parser("hpc-embed",
                         help="drive the whole Myriad bulk-embed relay in one resumable command")
    hpc.add_argument("--go", action="store_true",
                     help="actually run it (default is dry-run: print the plan + remote commands)")
    hpc.add_argument("--pilot", type=int, help="export only N documents first (a cheap end-to-end trial)")
    hpc.add_argument("--model", help="override RAGLEX_HPC_MODEL / RAGLEX_EMBED_MODEL")
    hpc.add_argument("--dimensions", type=int, help="override vector width")
    hpc.add_argument("--ntasks", type=int, help="array size (must match the jobscript -t range)")
    hpc.add_argument("--out", help="shard/export directory (default data_dir/embed-export)")
    hpc.set_defaults(func=cmd_hpc_embed)

    emb = sub.add_parser("embed", help="embed documents with text (§6)")
    emb.add_argument("--limit", type=int, default=None, help="max documents this run")
    emb.set_defaults(func=cmd_embed)

    exp = sub.add_parser("embed-export",
                         help="export chunk shards for the offline/HPC embed pass (hpc/README.md)")
    exp.add_argument("--out", required=True, help="output directory for shards + manifest")
    exp.add_argument("--model", default="Qwen/Qwen3-Embedding-0.6B",
                     help="HF model id the shards will be embedded with (stamps the family)")
    exp.add_argument("--revision", default="1",
                     help="model revision/version label for the family key")
    exp.add_argument("--dimensions", type=int, default=1024,
                     help="vector width the cluster job will emit (Matryoshka truncation allowed)")
    exp.add_argument("--shard-size", type=int, default=25000, help="chunks per shard")
    exp.add_argument("--limit", type=int, default=None, help="max documents (a pilot export)")
    exp.add_argument("--no-doc-text", action="store_true",
                     help="omit per-document full-text records (smaller shards, but a later "
                          "late-chunking run would need a full re-export)")
    exp.add_argument("--no-doc-vector", action="store_true",
                     help="omit the document-level summary-proxy chunk (chunk_id=-1)")
    exp.set_defaults(func=cmd_embed_export)

    impv = sub.add_parser("embed-import",
                          help="import cluster-computed vector shards into the catalogue")
    impv.add_argument("--dir", required=True, help="the export directory, now containing .vec.bin shards")
    impv.set_defaults(func=cmd_embed_import)

    am = sub.add_parser("audit-misses",
                        help="scan sampled documents for citation-shaped text the grammars missed")
    am.add_argument("--sample", type=int, default=200)
    am.add_argument("--doc-type", default=None)
    am.add_argument("--source", default=None)
    am.add_argument("--seed", type=int, default=7)
    am.set_defaults(func=cmd_audit_misses)

    ar = sub.add_parser("audit-recall",
                        help="text-extraction recall vs a source's structured edges (ground truth)")
    ar.add_argument("--source", required=True, help="e.g. eu-cellar, nl-rechtspraak")
    ar.add_argument("--sample", type=int, default=300)
    ar.add_argument("--seed", type=int, default=7)
    ar.set_defaults(func=cmd_audit_recall)

    prb = sub.add_parser("probes",
                         help="corpus-integrity probes: invariant checks + targeted repairs")
    prb.add_argument("--only", default=None, help="comma-separated probe names")
    prb.add_argument("--repair", default=None,
                     help="run the repair for this probe (inspect samples first)")
    prb.set_defaults(func=cmd_probes)

    ben = sub.add_parser("bench",
                         help="known-item retrieval benchmark from the corpus's own citations (§5)")
    ben.add_argument("--queries", type=int, default=200, help="number of eval queries to sample")
    ben.add_argument("--k", type=int, default=10, help="evaluate recall@k")
    ben.add_argument("--seed", type=int, default=7, help="sampling seed (fix it to compare runs)")
    ben.set_defaults(func=cmd_bench)

    idx = sub.add_parser("index", help="build the pgvector HNSW index (Postgres, §7)")
    idx.set_defaults(func=cmd_index)

    imp = sub.add_parser("import-bailii", help="bulk-import the BAILII full-text corpus (all.jsonl)")
    imp.add_argument("jsonl", help="path to all.jsonl ({id, year, text} per line)")
    imp.add_argument("--csv", default=None, help="BAILII index CSV (case names + citations)")
    imp.add_argument("--out", default=None, help="write an augmented JSONL to this path")
    imp.add_argument("--batch", type=int, default=500, help="commit every N records")
    imp.add_argument("--limit", type=int, default=None, help="import at most N records")
    imp.add_argument("--match-reports", action="store_true",
                     help="after import, link classic law-report citations to the enlarged pool")
    imp.set_defaults(func=cmd_import_bailii)

    wl = sub.add_parser("import-westlaw",
                        help="import a folder (or zip) of Westlaw case .rtf exports")
    wl.add_argument("path", help="a directory of .rtf files, or a .zip of them")
    wl.add_argument("--limit", type=int, default=None, help="import at most N files")
    wl.set_defaults(func=cmd_import_westlaw)

    wlf = sub.add_parser("refix-westlaw",
                         help="repair already-imported Westlaw docs' ids (hash → report-slug)")
    wlf.add_argument("--apply", action="store_true",
                     help="apply the re-keys (default: dry run — just report the plan)")
    wlf.set_defaults(func=cmd_refix_westlaw)

    gvk = sub.add_parser(
        "rekey-govuk",
        help="move GOV.UK docs onto the shared govuk/<base_path> id namespace "
             "(run once before harvesting the widened CMA / policy feeds)")
    gvk.add_argument("--apply", action="store_true",
                     help="apply the re-keys (default: dry run — just report the plan)")
    gvk.add_argument("--limit", type=int, default=None, help="re-key at most N documents")
    gvk.set_defaults(func=cmd_rekey_govuk)

    mas = sub.add_parser(
        "merge-assimilated",
        help="fold assimilated EU law held under both legislation.gov.uk paths "
             "(eur/2016/679 + european/regulation/2016/0679) onto one node")
    mas.add_argument("--apply", action="store_true",
                     help="apply (default: dry run \u2014 just report the plan)")
    mas.add_argument("--limit", type=int, default=None)
    mas.set_defaults(func=cmd_merge_assimilated)

    mapa = sub.add_parser(
        "map-assimilated",
        help="map assimilated UK regulations' articles onto their EU originals "
             "(EU-locked, cut off at exit day)")
    mapa.add_argument("--apply", action="store_true", help="apply (default: dry run)")
    mapa.add_argument("--id", default=None, help="one instrument only")
    mapa.add_argument("--limit", type=int, default=None)
    mapa.set_defaults(func=cmd_map_assimilated)

    ecr = sub.add_parser("repair-ecr",
                         help="re-chain dead European Court Reports aliases to held ECLIs (series-guarded)")
    ecr.add_argument("--apply", action="store_true", help="apply (default: dry run)")
    ecr.set_defaults(func=cmd_repair_ecr)

    rs2 = sub.add_parser("rescan", help="full fresh relink: re-extract all docs + run the whole chain (§5)")
    rs2.add_argument("--limit", type=int, default=None, help="re-extract at most N docs (default: all)")
    rs2.add_argument("--no-parallel", action="store_true", help="skip the heavy parallel-mining pass")
    rs2.add_argument("--stale-days", type=int, default=None,
                     help="only re-extract docs not scanned in the last N days (restart-cheap; "
                          "reads last_extracted_at + newest citation timestamp)")
    rs2.set_defaults(func=cmd_rescan)

    ml = sub.add_parser("match-legislation", help="resolve name-only statutes against held legislation titles (§5b)")
    ml.add_argument("--limit", type=int, default=20000, help="consider at most N distinct references")
    ml.set_defaults(func=cmd_match_legislation)

    me = sub.add_parser("match-echr", help="link EHRR citations to held ECtHR cases by name+year (§5c)")
    me.set_defaults(func=cmd_match_echr)

    mp = sub.add_parser("mine-parallel", help="mine parallel citations from text, alias clusters (§5c)")
    mp.add_argument("--limit-docs", type=int, default=None, help="scan at most N documents")
    mp.add_argument("--no-coref", action="store_true", help="adjacency runs only; skip the name+year rung")
    mp.set_defaults(func=cmd_mine_parallel)

    mig = sub.add_parser("migrate", help="one-off post-upgrade backfill: edge keys + counts (§5b)")
    mig.set_defaults(func=cmd_migrate)

    ex = sub.add_parser("extract", help="extract citations from text into edges (§5)")
    ex.add_argument("--doc", default=None, help="a single stable_id (default: whole corpus)")
    ex.add_argument("--limit", type=int, default=None)
    ex.add_argument("--llm", action="store_true", help="force the LLM extraction/treatment pass on")
    ex.add_argument("--no-llm", action="store_true", help="force grammars/heuristics only")
    ex.set_defaults(func=cmd_extract)

    sn = sub.add_parser("frontier", help="citation frontier: what's cited but not yet harvested (§5a)")
    sn.add_argument("--limit", type=int, default=50)
    sn.add_argument("--needs-adapter", action="store_true", dest="needs_adapter",
                    help="only forms with no adapter yet (the build-an-adapter list)")
    sn.set_defaults(func=cmd_frontier)

    wt = sub.add_parser("watch", help="saved harvest plans: keep a source current / discover citing cases (§5a)")
    wt_sub = wt.add_subparsers(dest="watch_command", required=True)
    wt_sub.add_parser("list", help="list saved watches")
    w_add = wt_sub.add_parser("add", help="create a watch")
    w_add.add_argument("--name", required=True)
    w_add.add_argument("--source", help="source key (e.g. uk-grc)")
    w_add.add_argument("--keywords", help="comma-separated keyword limiters")
    w_add.add_argument("--citing", help="discover NEW cases citing this target via the live source (FCL/CELLAR)")
    w_add.add_argument("--via", default="auto", choices=["auto", "uk-caselaw", "eu-cellar"],
                       help="discovery source for --citing")
    w_add.add_argument("--no-enrich", action="store_true", dest="no_enrich",
                       help="don't fetch what each new case cites (default: fetch one hop)")
    w_add.add_argument("--max-pages", type=int, default=1, dest="max_pages")
    w_add.add_argument("--tag", help="tag everything this watch brings in")
    w_add.add_argument("--cadence", type=int, default=1440, help="minutes between runs")
    w_run = wt_sub.add_parser("run", help="run one watch now")
    w_run.add_argument("--id", type=int, required=True)
    w_del = wt_sub.add_parser("delete", help="delete a watch")
    w_del.add_argument("--id", type=int, required=True)
    wt_sub.add_parser("tick", help="run every due watch once (the scheduler unit)")
    w_serve = wt_sub.add_parser("serve", help="run the scheduler loop (ticks on an interval)")
    w_serve.add_argument("--interval", type=int, default=900, help="seconds between ticks")
    wt.set_defaults(func=cmd_watch)

    se = sub.add_parser("search", help="hybrid search: FTS+vector → RRF → graph (§6c)")
    se.add_argument("query")
    se.add_argument("-k", type=int, default=5, help="results to return")
    se.add_argument("--source", action="append", help="filter by source (repeatable)")
    se.add_argument("--doc-type", action="append", dest="doc_type", help="filter by doc_type")
    se.add_argument("--year-from", dest="year_from", help="only docs from this year onward")
    se.add_argument("--tag", help="filter by a rule/manual tag")
    se.set_defaults(func=cmd_search)

    tag = sub.add_parser("tag", help="rule-based tagging engine (§4a)")
    tag_sub = tag.add_subparsers(dest="tag_command", required=True)
    tag_sub.add_parser("list", help="list tag rules")
    t_run = tag_sub.add_parser("run", help="run one rule (--rule N) or all enabled")
    t_run.add_argument("--rule", type=int, default=None)
    t_prev = tag_sub.add_parser("preview", help="dry-run a stored rule (no writes)")
    t_prev.add_argument("rule", type=int)
    t_show = tag_sub.add_parser("show", help="show a document's tags + provenance")
    t_show.add_argument("stable_id")
    t_grp = tag_sub.add_parser("group", help="list documents carrying a tag (§8)")
    t_grp.add_argument("tag")
    t_grp.add_argument("--limit", type=int, default=50)
    tag.set_defaults(func=cmd_tag)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
