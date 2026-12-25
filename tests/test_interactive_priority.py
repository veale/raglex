"""Interactive-priority throttle, the bounded embed queue, and the resume-attempt cap —
the guards added after a background embed job OOM-looped and doc opens hung behind a rebuild.
"""

import asyncio
import importlib
import threading

import raglex.interactive as I


def _reset():
    # each test controls the clock via note_interactive; start from "never active"
    importlib.reload(I)
    return I


def test_throttle_is_noop_when_idle(monkeypatch):
    mod = _reset()
    monkeypatch.setenv("RAGLEX_JOB_QUIET_WINDOW_S", "0.2")
    # no interactive request has ever been noted → nothing to yield to
    assert mod.throttle_for_interactive() == 0.0


def test_throttle_parks_while_recently_active_then_releases(monkeypatch):
    mod = _reset()
    monkeypatch.setenv("RAGLEX_JOB_QUIET_WINDOW_S", "0.3")
    monkeypatch.setenv("RAGLEX_JOB_MAX_YIELD_S", "5")
    mod.note_interactive()
    slept = mod.throttle_for_interactive()
    # parked roughly for the quiet window, then released on its own
    assert 0.2 <= slept <= 2.0
    # once quiet, the next call is a no-op again
    assert mod.throttle_for_interactive() == 0.0


def test_throttle_respects_the_yield_cap(monkeypatch):
    mod = _reset()
    monkeypatch.setenv("RAGLEX_JOB_QUIET_WINDOW_S", "100")  # would park ~forever
    monkeypatch.setenv("RAGLEX_JOB_MAX_YIELD_S", "0.3")     # …but the cap bounds it
    mod.note_interactive()
    slept = mod.throttle_for_interactive()
    assert slept <= 1.0  # a job is never starved past the cap


def test_throttle_can_be_disabled(monkeypatch):
    mod = _reset()
    monkeypatch.setenv("RAGLEX_INTERACTIVE_PRIORITY", "0")
    monkeypatch.setenv("RAGLEX_JOB_QUIET_WINDOW_S", "5")
    mod.note_interactive()
    assert mod.throttle_for_interactive() == 0.0


def test_throttle_stops_on_cancel(monkeypatch):
    mod = _reset()
    monkeypatch.setenv("RAGLEX_JOB_QUIET_WINDOW_S", "100")
    monkeypatch.setenv("RAGLEX_JOB_MAX_YIELD_S", "100")
    mod.note_interactive()
    # a cancelled job must not keep waiting for the user to go quiet
    slept = mod.throttle_for_interactive(cancel_check=lambda: True)
    assert slept <= 1.0


def test_resume_attempt_cap():
    from raglex import jobs
    assert jobs._resume_exhausted({"attempt": jobs.MAX_RESUME_ATTEMPTS, "kind": "embed",
                                   "job_id": "x"}) is True
    assert jobs._resume_exhausted({"attempt": 1, "kind": "embed", "job_id": "y"}) is False


def test_a_search_in_another_process_parks_jobs(monkeypatch, tmp_path):
    # the scheduler runs in its own container; the shared data directory is how it hears
    mod = _reset()
    monkeypatch.setenv("RAGLEX_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("RAGLEX_JOB_QUIET_WINDOW_S", "0.1")
    monkeypatch.setenv("RAGLEX_JOB_MAX_YIELD_S", "0.1")
    monkeypatch.setenv("RAGLEX_JOB_MAX_SEARCH_YIELD_S", "0.5")
    (tmp_path / ".interactive-search").touch()  # what the API writes while a search runs
    slept = mod.throttle_for_interactive()
    # held past the ordinary cap, and released at the longer one for running searches
    assert 0.4 <= slept <= 1.5


def test_a_running_search_parks_other_threads_but_not_its_own(monkeypatch):
    mod = _reset()
    monkeypatch.setenv("RAGLEX_JOB_QUIET_WINDOW_S", "0.1")
    monkeypatch.setenv("RAGLEX_JOB_MAX_SEARCH_YIELD_S", "0.3")
    waited = []
    with mod.searching():
        assert mod.throttle_for_interactive() == 0.0  # an MCP search job is the search
        other = threading.Thread(target=lambda: waited.append(mod.throttle_for_interactive()))
        other.start()
        other.join(timeout=5)
    assert waited and waited[0] >= 0.25


def test_middleware_marks_reader_requests_for_their_whole_run(monkeypatch, tmp_path):
    mod = _reset()
    seen = {}

    async def app(scope, receive, send):
        seen[(scope["method"], scope["path"])] = mod._inflight

    middleware = mod.ReaderRequestPriority(app)
    for method, path in [("POST", "/mcp"), ("GET", "/mcp"), ("GET", "/api/search"),
                         ("GET", "/api/jobs"), ("GET", "/api/health"), ("GET", "/")]:
        asyncio.run(middleware({"type": "http", "method": method, "path": path}, None, None))
    assert seen == {("POST", "/mcp"): 1, ("GET", "/mcp"): 0, ("GET", "/api/search"): 1,
                    ("GET", "/api/jobs"): 0, ("GET", "/api/health"): 0, ("GET", "/"): 0}
    assert mod._inflight == 0


def test_idle_mcp_subscription_does_not_hold_search_priority(monkeypatch, tmp_path):
    mod = _reset()
    monkeypatch.setenv("RAGLEX_DATA_DIR", str(tmp_path))
    seen = []

    async def app(scope, receive, send):
        seen.append(mod._inflight)
        if scope["headers"][0][1] == b"subscriptions/listen":
            assert not mod.search_in_flight()
            await middleware({**scope, "headers": [(b"mcp-method", b"tools/call")]}, receive, send)
            seen.append(mod._inflight)

    middleware = mod.ReaderRequestPriority(app)
    asyncio.run(middleware({"type": "http", "method": "POST", "path": "/mcp/",
                            "headers": [(b"mcp-method", b"subscriptions/listen")]}, None, None))
    assert seen == [0, 1, 0]
    assert mod._inflight == 0
