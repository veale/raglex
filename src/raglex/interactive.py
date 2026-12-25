"""Interactive-request priority — let UI/MCP reads take precedence over background jobs.

Everything hits one Postgres on one disk, and Postgres has no per-query priority, so a
heavy job's disk IO evicts the pages an interactive read needs — turning a sub-second
citator open into tens of seconds (observed: "Data Protection Act 2018" taking 20-40s
while a graph rebuild ran).

This module is the cooperative lever. Interactive requests stamp activity
(``note_interactive``) and mark themselves in flight (``searching``); job loops call
``throttle_for_interactive`` at their natural yield points (the shared job-progress
callback), which parks the worker while a reader is being served. It is:

* **cross-process** — the signal is also a file in the shared data directory. The
  scheduler runs in its own container and, when this was only a variable in the API
  process, its harvests never once yielded to a search (2026-12-25);
* **bounded** — a job can never be starved longer than ``RAGLEX_JOB_MAX_YIELD_S`` per
  yield point, or ``RAGLEX_JOB_MAX_SEARCH_YIELD_S`` while a request is still running, so
  backlog work still drains during sustained interactive use;
* **cheap** — when nothing is happening it is a clock read and two ``stat`` calls;
* **opt-out** — ``RAGLEX_INTERACTIVE_PRIORITY=0`` restores the old fixed GIL-yield.

High-frequency pollers (the Jobs panel's ``/jobs`` + ``/health``) must NOT stamp activity,
or the ~1 Hz poll would hold the quiet window open forever and jobs would never progress;
the middleware that calls ``note_interactive`` excludes them (see ``web/app.py``).
"""

from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

_ACTIVITY_FILE = ".interactive-activity"
_SEARCHING_FILE = ".interactive-search"
_BEAT_S = 0.5
#: a search beacon older than this is a finished (or dead) process, not a running search
_STALE_S = 3.0

_last_interactive: float = 0.0
_last_touch: float = 0.0
_inflight = 0
_beater: threading.Thread | None = None
_lock = threading.Lock()
_local = threading.local()


def _beacon(name: str) -> Path | None:
    root = os.environ.get("RAGLEX_DATA_DIR")
    return Path(root) / name if root else None


def _touch(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.touch()
    except OSError:  # a missing or read-only data dir only loses the cross-process signal
        pass


def _age(path: Path | None) -> float:
    if path is None:
        return float("inf")
    try:
        return max(0.0, time.time() - path.stat().st_mtime)
    except OSError:
        return float("inf")


def note_interactive() -> None:
    """Record that an interactive (user-facing) request is being served, now."""
    global _last_interactive, _last_touch
    now = time.monotonic()
    with _lock:
        _last_interactive = now
        due = now - _last_touch >= _BEAT_S
        if due:
            _last_touch = now
    if due and enabled():
        _touch(_beacon(_ACTIVITY_FILE))


def seconds_since_interactive() -> float:
    """Seconds since the last interactive request anywhere sharing the data directory;
    ``inf`` if there has never been one."""
    with _lock:
        last = _last_interactive
    own = float("inf") if last == 0.0 else time.monotonic() - last
    return min(own, _age(_beacon(_ACTIVITY_FILE)))


def _beat() -> None:
    while True:
        with _lock:
            busy = _inflight > 0
        if busy:
            _touch(_beacon(_SEARCHING_FILE))
        time.sleep(_BEAT_S)


@contextmanager
def searching():
    """Mark a reader's request as in flight for as long as it runs.

    A search can take many seconds and the quiet window after its arrival is 1.5 s.
    Without this, jobs resume while the reader is still waiting on the disk they are
    competing for. The calling thread never waits on its own request."""
    global _inflight, _beater
    note_interactive()
    with _lock:
        _inflight += 1
        if _beater is None or not _beater.is_alive():
            _beater = threading.Thread(target=_beat, daemon=True, name="interactive-beacon")
            _beater.start()
    _local.depth = getattr(_local, "depth", 0) + 1
    if enabled():
        _touch(_beacon(_SEARCHING_FILE))
    try:
        yield
    finally:
        _local.depth -= 1
        with _lock:
            _inflight -= 1
        note_interactive()


class ReaderRequestPriority:
    """ASGI middleware marking reader requests (web data calls and MCP tool calls).

    Plain ASGI rather than ``@app.middleware("http")``: MCP answers a tool call as an
    event stream whose headers go out before the tool runs, so a response hook sees the
    request "finish" before the search has started."""

    #: the Jobs panel's pollers tick about once a second and are nobody waiting
    POLLERS = ("/api/jobs", "/api/health")

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "") if scope["type"] == "http" else ""
        if path.startswith("/mcp"):
            # Modern MCP also uses POST for long-lived notification streams. An
            # idle subscription can otherwise park every job for five minutes
            # per batch. Legacy tool calls have no Mcp-Method header.
            reader = scope.get("method") == "POST" and not any(
                name.lower() == b"mcp-method" and value == b"subscriptions/listen"
                for name, value in scope.get("headers", ())
            )
        else:
            reader = path.startswith("/api/") and not path.startswith(self.POLLERS)
        if not reader:
            return await self.app(scope, receive, send)
        with searching():
            await self.app(scope, receive, send)


def search_in_flight() -> bool:
    with _lock:
        if _inflight > 0:
            return True
    return _age(_beacon(_SEARCHING_FILE)) < _STALE_S


def _flag(name: str, default: str) -> str:
    return (os.environ.get(name) or default).strip().lower()


def enabled() -> bool:
    return _flag("RAGLEX_INTERACTIVE_PRIORITY", "1") not in ("0", "off", "false", "no")


def _float_env(name: str, default: float) -> float:
    try:
        return max(0.0, float(os.environ.get(name) or default))
    except (TypeError, ValueError):
        return default


def quiet_window_s() -> float:
    """How long after an interactive request jobs keep yielding to it."""
    return _float_env("RAGLEX_JOB_QUIET_WINDOW_S", 1.5)


def max_yield_s() -> float:
    """Cap on how long a single job yield point will park, so jobs can't be starved."""
    return _float_env("RAGLEX_JOB_MAX_YIELD_S", 20.0)


def max_search_yield_s() -> float:
    """The longer cap that applies while a reader's request is still running."""
    return _float_env("RAGLEX_JOB_MAX_SEARCH_YIELD_S", 300.0)


def throttle_for_interactive(cancel_check=None) -> float:
    """Park the calling (job) thread while a request is running or one has just landed,
    bounded by the caps above. Returns the seconds actually slept — 0.0 when priority is
    off or nothing is happening, so the caller can fall back to its normal tiny GIL-yield.
    Honours ``cancel_check`` so a cancelled job stops waiting at once."""
    if not enabled() or getattr(_local, "depth", 0):
        return 0.0
    window = quiet_window_s()
    if window <= 0.0:
        return 0.0
    slept = 0.0
    step = min(0.05, window)
    while True:
        running = search_in_flight()
        if not running and seconds_since_interactive() >= window:
            break
        cap = max_search_yield_s() if running else max_yield_s()
        if slept >= cap or (cancel_check and cancel_check()):
            break
        time.sleep(step)
        slept += step
    return slept
