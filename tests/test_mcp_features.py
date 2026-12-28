"""The 2026 MCP surface: typed replies, raglex:// resources, web links, elicitation,
the MCP Apps reader, prompts and the Tasks extension.

Most of these run through a real SDK client over the in-memory transport, because
the failures they guard against live in the seams — a schema the SDK publishes but
the reply does not meet, a resource template that matches the wrong id, a task id a
second client can read — not in any one function.
"""

from __future__ import annotations

import asyncio
import os
import tempfile
from datetime import date
from typing import Any, Literal

import pytest
from pydantic import ConfigDict

from raglex.config import Config
from raglex.core.models import DocType, ExtractedVia, Record
from raglex.mcp_ext import contract, elicit, resources, tasks, web

JUDGMENT = ("[1] Introduction.\n\n[2] The duty of care owed by a data controller is not "
            "displaced by contract.\n\n[3] Appeal dismissed.")
SID = "ewhc/admin/2016/2768"


def _put(f, stable_id: str, text: str, title: str) -> str:
    with f._open() as (cat, _rs, ts):
        rec = Record(source="uk-caselaw", stable_id=stable_id, doc_type=DocType.JUDGMENT,
                     title=title, decision_date=date(2016, 1, 1), text=text,
                     raw_bytes=text.encode(), extracted_via=ExtractedVia.STRUCTURED)
        rec.ensure_payload_hash()
        cat.upsert_document(rec, text_path=str(ts.put(rec.payload_hash, text)))
        return rec.payload_hash


@pytest.fixture()
def server(monkeypatch):
    monkeypatch.setenv("RAGLEX_DATA_DIR", tempfile.mkdtemp())
    monkeypatch.setenv("RAGLEX_PUBLIC_URL", "https://raglex.example.org")
    from raglex.mcp_server import build_server

    srv = build_server(Config.from_env())
    from raglex.facade import Facade
    facade = Facade(Config.from_env())
    srv._test_facade = facade
    srv._test_hash = _put(facade, SID, JUDGMENT, "Smith v Home Secretary [2016] EWHC 2768 (Admin)")
    _put(facade, "ewca/civ/2020/5", "[1] Unrelated text.", "Brown v Data Ltd [2020] EWCA Civ 5")
    return srv


def run(coro):
    return asyncio.run(coro)


async def _with_client(srv, fn, **kw):
    from mcp.client.client import Client

    async with Client(srv, **kw) as c:
        return await fn(c)


# -- typed replies ---------------------------------------------------------------------

def test_every_tool_publishes_a_schema_requiring_complete_and_gaps(server):
    tools = run(server.list_tools())
    missing = [t.name for t in tools
               if not t.output_schema
               or not {"complete", "gaps"} <= set(t.output_schema.get("required") or [])]
    assert not missing, f"tools without the completeness contract: {missing}"


def test_replies_meet_their_schema_and_text_is_compact(server):
    async def go(c):
        return await c.call_tool("lookup", {"citation": SID, "pincite": "[2]"})
    r = run(_with_client(server, go))
    body = r.structured_content
    assert isinstance(body["complete"], bool) and isinstance(body["gaps"], list)
    text = r.content[0].text
    assert "\n" not in text[:200] and '": ' not in text[:200], "text should be compact JSON"


def test_a_capped_listing_says_it_is_capped():
    gaps = contract.audit("list_documents", {"result": [{}] * 5}, {"limit": 5})
    assert gaps, "a listing that filled its limit must not claim to be complete"
    assert not contract.audit("list_documents", {"result": [{}] * 4}, {"limit": 5})


def test_a_facade_incomplete_flag_survives_with_no_auditor():
    r = contract.finish("overview", {"complete": False}, {})
    assert r.structured_content["complete"] is False
    assert r.structured_content["gaps"], "an incomplete reply must name at least one gap"


def test_citers_floor_is_reported_as_a_gap():
    gaps = contract.audit("citing_documents", {"is_floor": True, "results": []}, {})
    assert any("minimum" in g.reason for g in gaps)


def test_search_within_document_accepts_a_bounded_batch(server):
    result = run(server.call_tool("search_within_document", {
        "stable_id": [SID, "ewca/civ/2020/5", "missing"],
        "query": "duty of care",
    })).structured_content
    first, second, missing = result["items"]
    assert first["matches"][0]["anchor"] == "[2]"
    assert second["total"] == 0
    assert missing["error"]
    assert result["gaps"][0]["where"] == "items[2].reply"


# -- web links -------------------------------------------------------------------------

def test_reader_url_encodes_the_pinpoint_but_keeps_id_slashes():
    url = web.reader_url(SID, "[7]", base="https://r.example")
    assert url == "https://r.example/#/article/ewhc/admin/2016/2768/section/%5B7%5D"
    assert web.reader_url(SID, None, base="https://r.example").endswith("/#/article/" + SID)
    assert web.reader_url("eu/reg/2016/679", "Article 15(1)", base="https://r.example") \
        .endswith("/section/Article%2015%281%29")


def test_the_url_pattern_is_stated_once_in_the_instructions():
    line = web.instructions_line("https://r.example")
    assert "https://r.example/#/article/" in line
    assert web.instructions_line(None) == ""


def test_a_pincite_the_sdk_parsed_as_a_list_still_links_to_the_section(server):
    """`"[2]"` looks like JSON, so the SDK hands the tool the LIST [2]."""
    async def go(c):
        return await c.call_tool("lookup", {"citation": SID, "pincite": "[2]"})
    body = run(_with_client(server, go)).structured_content
    assert body["web"].endswith("/section/%5B2%5D")


# -- raglex:// resources ----------------------------------------------------------------

def test_resource_templates_are_listed(server):
    uris = {t.uri_template for t in run(server.list_resource_templates())}
    assert {"raglex://doc/{+stable_id}{?offset}",
            "raglex://version/{payload_hash}/{+stable_id}{?offset}",
            "raglex://provision/{label}/{+stable_id}"} <= uris


def test_document_and_version_read_back_the_exact_text(server):
    f, h = server._test_facade, server._test_hash
    assert JUDGMENT in resources.read_document(f, SID)
    assert JUDGMENT in resources.read_version(f, h, SID)


def test_a_version_hash_from_another_document_is_refused(server):
    """The text store is content-addressed: without the check, any held hash would be
    readable under any document's name."""
    f, h = server._test_facade, server._test_hash
    with pytest.raises(resources.NotAVersionOf):
        resources.read_version(f, h, "ewca/civ/2020/5")


def test_a_long_document_is_windowed_with_a_next_link(server, monkeypatch):
    monkeypatch.setattr(resources, "WINDOW", 20)
    page = resources.read_document(server._test_facade, SID)
    assert resources.doc_uri(SID, 20) in page


def test_quoting_tools_link_the_exact_version(server):
    async def go(c):
        return await c.call_tool("lookup", {"citation": SID, "pincite": "[2]"})
    r = run(_with_client(server, go))
    links = [b.uri for b in r.content if getattr(b, "type", None) == "resource_link"]
    assert resources.version_uri(server._test_hash, SID) in [str(u) for u in links]


# -- prompts -----------------------------------------------------------------------------

def test_research_prompts_are_listed(server):
    names = {p.name for p in run(server.list_prompts())}
    assert {"good_law", "provision_case_law", "phrase_survey", "verify_quotation"} <= names


# -- MCP Apps reader ------------------------------------------------------------------------

def test_open_reader_carries_the_ui_resource_and_the_resource_is_an_app(server):
    from raglex.mcp_ext import apps

    tool = {t.name: t for t in run(server.list_tools())}["open_reader"]
    assert tool.meta["ui"]["resourceUri"] == apps.READER_URI
    content = list(run(server.read_resource(apps.READER_URI)))[0]
    assert content.mime_type == "text/html;profile=mcp-app"


def test_open_reader_views(server):
    for args, key in (({"target": SID, "pincite": "[2]"}, "text"),
                      ({"target": SID, "view": "citers"}, "results")):
        body = run(server.call_tool("open_reader", args)).structured_content
        assert key in body or "passages" in body or "total" in body, (args, sorted(body))
    bad = run(server.call_tool("open_reader", {"target": SID, "view": "nope"})).structured_content
    assert bad.get("error") and bad["complete"] is False


# -- elicitation ------------------------------------------------------------------------------

def test_every_always_confirm_name_is_a_real_maintenance_op(server):
    ops = set(run(server.call_tool("maintenance", {"op": "help"})).structured_content["ops"])
    assert not (elicit.ALWAYS_CONFIRM - ops), "a misspelt op is never confirmed, silently"


def _elicit_with(action: str, content: dict | None):
    from mcp.types import ElicitResult

    asked: list[str] = []

    async def cb(_ctx, params):
        asked.append(params.message)
        return ElicitResult(action=action, content=content)
    return cb, asked


@pytest.mark.parametrize("action,content,ran", [
    ("accept", {"confirm": True}, True),
    ("accept", {"confirm": False}, False),
    ("decline", None, False),
])
def test_a_destructive_op_is_confirmed_first(server, action, content, ran):
    cb, asked = _elicit_with(action, content)

    async def go(c):
        return await c.call_tool("maintenance", {"op": "delete_watch", "args": {"watch_id": 999}})
    body = run(_with_client(server, go, elicitation_callback=cb)).structured_content
    assert asked and "delete_watch" in asked[0]
    refused = "declined" in str(body.get("error") or "")
    assert refused is (not ran), body


def test_a_client_that_cannot_be_asked_is_not_blocked(server):
    """Elicitation is a courtesy to a person; a client with no person behind it runs
    the op as it always did, under the admin gate."""
    async def go(c):
        return await c.call_tool("maintenance", {"op": "delete_watch", "args": {"watch_id": 999}})
    body = run(_with_client(server, go)).structured_content
    assert "declined" not in str(body.get("error") or "")


def test_a_confirmation_does_not_carry_over_to_a_different_call():
    class Ctx:
        input_responses = {elicit.CONFIRM_MAINTENANCE: {"action": "accept",
                                                       "content": {"confirm": True}}}
        request_state = None

    q = elicit.confirm_maintenance("delete_watch", {"watch_id": 1}, "")
    Ctx.request_state = q.request_state
    assert elicit.maintenance_verdict(Ctx, "delete_watch", {"watch_id": 1}) is None
    assert elicit.maintenance_verdict(Ctx, "delete_watch", {"watch_id": 2}) is not None
    assert elicit.maintenance_verdict(Ctx, "delete_alias", {"watch_id": 1}) is not None


def test_dry_runs_are_not_confirmed_but_applying_is():
    assert not elicit.needs_confirmation("merge_westlaw_duplicates", {})
    assert elicit.needs_confirmation("merge_westlaw_duplicates", {"apply": True})


# -- Tasks -------------------------------------------------------------------------------------

def _tasks_client_extension(log: list):
    from mcp.client.extension import ClientExtension, ResultClaim
    from mcp_types import CallToolResult, Request, Result

    class CreateTask(Result):
        model_config = ConfigDict(extra="allow")
        result_type: Literal["task"]
        task_id: str
        status: str

    class TaskGet(Request[dict, Literal["tasks/get"]]):
        name_param = "taskId"

    class Raw(Result):
        model_config = ConfigDict(extra="allow")

    async def resolve(task, ctx):
        log.append(task.model_dump(by_alias=True, mode="json", exclude={"meta"}))
        for _ in range(200):
            got = await ctx.session.send_request(
                TaskGet(method="tasks/get", params={"taskId": task.task_id}), Raw)
            d = got.model_dump(by_alias=True, mode="json", exclude={"meta"})
            log.append(d)
            if d["status"] != "working":
                break
            await asyncio.sleep(0.05)
        return CallToolResult.model_validate(d["result"])

    class Tasks(ClientExtension):
        identifier = tasks.TASKS_EXTENSION

        def claims(self):
            return [ResultClaim(result_type="task", model=CreateTask, resolve=resolve)]
    return Tasks()


def test_a_job_starting_op_becomes_a_task_for_a_declaring_client(server):
    log: list[dict] = []

    async def go(c):
        return await c.call_tool("maintenance", {"op": "build_freetext_index", "args": {}})
    final = run(_with_client(server, go, extensions=[_tasks_client_extension(log)]))
    created, last = log[0], log[-1]
    assert created["resultType"] == "task" and created["status"] == "working"
    assert {"taskId", "createdAt", "lastUpdatedAt", "ttlMs", "pollIntervalMs"} <= set(created)
    _check_schema("CreateTaskResult", created)
    _check_schema("GetTaskResult", last)
    assert last["status"] == "completed"
    # build-fts with no scope fails as a JOB: that is a tool error inside a completed
    # task, never `failed` (reserved for JSON-RPC errors) and never a clean success
    assert final.is_error and "free-text scope" in final.structured_content["error"]
    assert final.structured_content["complete"] is False


def test_a_plain_client_gets_the_job_id_synchronously(server):
    async def go(c):
        return await c.call_tool("maintenance", {"op": "build_freetext_index", "args": {}})
    body = run(_with_client(server, go)).structured_content
    assert body.get("job_id") and body["complete"] is True


def test_a_quick_op_is_never_a_task(server):
    log: list[dict] = []

    async def go(c):
        return await c.call_tool("maintenance", {"op": "help"})
    body = run(_with_client(server, go, extensions=[_tasks_client_extension(log)])).structured_content
    assert not log and "ops" in body


def test_task_ids_are_sealed_and_bound_to_their_owner(monkeypatch):
    key = tasks.derive_key("deployment-secret")
    tid = tasks.seal(key, {"j": "abc", "o": "client-1", "c": 0, "t": 1000})
    assert tasks.unseal(key, tid)["j"] == "abc"
    assert tasks.unseal(tasks.derive_key("other-secret"), tid) is None
    # claims rewritten to another owner, signature kept: rejected
    _body, sig = tid.split(".")
    stolen = tasks.seal(key, {"j": "abc", "o": "client-2", "c": 0, "t": 1000}).split(".")[0]
    assert tasks.unseal(key, f"{stolen}.{sig}") is None
    # the same secret derives the same key, so ids survive a restart
    assert tasks.unseal(tasks.derive_key("deployment-secret"), tid) is not None


class _FakeCtx:
    protocol_version = tasks.TASKS_PROTOCOL_VERSION

    class session:  # noqa: N801 — mirrors the SDK attribute
        class client_capabilities:  # noqa: N801
            extensions = {tasks.TASKS_EXTENSION: {}}


def _job(facade, status: str, *, result: Any = None, root: str | None = None,
         job_id: str = "j1", attempt: int = 1) -> None:
    import json
    with facade._open() as (cat, _rs, _ts):
        cat.create_job(job_id, "build-fts", "build full-text index", {}, origin="mcp",
                       root_job_id=root, attempt=attempt, status="running")
        cat.conn.execute("UPDATE jobs SET status = ?, result_json = ? WHERE job_id = ?",
                         (status, json.dumps(result) if result is not None else None, job_id))
        cat.conn.commit()


def _get(ext, tid):
    return run(ext._tasks_get(_FakeCtx, tasks.TaskIdParams(task_id=tid)))


@pytest.fixture()
def ext(server):
    return tasks.TasksExtension(server._test_facade, secret="s")


def _tid(ext, root="j1", owner="", created=None, ttl=None):
    import time as _t
    return tasks.seal(ext._key, {"j": root, "o": owner, "c": int(created or _t.time()),
                                 "t": ttl or ext._ttl_ms})


def test_a_done_job_with_an_error_in_its_result_is_not_reported_as_success(ext):
    """CLAUDE.md §1: a resume TypeError once hid inside a job recorded 'done'."""
    _job(ext.facade, "done", result={"error": "TypeError: unexpected keyword 'start_offset'"})
    got = _get(ext, _tid(ext))
    assert got["status"] == "completed" and got["result"]["isError"] is True
    assert "start_offset" in got["result"]["structuredContent"]["error"]


def test_an_interrupted_job_is_followed_to_its_resumed_attempt(ext):
    _job(ext.facade, "interrupted", job_id="j1")
    _job(ext.facade, "running", job_id="j2", root="j1", attempt=2)
    assert _get(ext, _tid(ext))["status"] == "working"


def test_an_interrupted_job_nobody_resumed_is_an_error_with_a_remedy(ext):
    _job(ext.facade, "interrupted")
    got = _get(ext, _tid(ext))
    assert got["result"]["isError"] and "Jobs panel" in got["result"]["structuredContent"]["error"]


def test_cancel_reaches_the_job_and_reads_back_cancelled(ext):
    _job(ext.facade, "running")
    tid = _tid(ext)
    assert run(ext._tasks_cancel(_FakeCtx, tasks.TaskIdParams(task_id=tid))) == {"resultType": "complete"}
    with ext.facade._open() as (cat, _rs, _ts):
        assert cat.get_job("j1")["cancel"], "the job's cooperative cancel flag was not set"


@pytest.mark.parametrize("why", ["forged", "foreign", "expired", "pruned"])
def test_unknown_tasks_are_invalid_params(ext, why):
    from mcp.shared.exceptions import MCPError
    from mcp.types import INVALID_PARAMS

    _job(ext.facade, "running")
    tid = {"forged": _tid(ext)[:-2] + "AA",
           "foreign": _tid(ext, owner="someone-else"),
           "expired": _tid(ext, created=1, ttl=1000),
           "pruned": _tid(ext, root="gone")}[why]
    with pytest.raises(MCPError) as err:
        _get(ext, tid)
    assert err.value.error.code == INVALID_PARAMS


def test_a_client_that_did_not_declare_tasks_is_refused_task_methods(ext):
    from mcp.shared.exceptions import MCPError

    class Plain(_FakeCtx):
        class session:  # noqa: N801
            class client_capabilities:  # noqa: N801
                extensions = {}

    with pytest.raises(MCPError) as err:
        run(ext._tasks_get(Plain, tasks.TaskIdParams(task_id=_tid(ext))))
    assert err.value.error.code == -32021


def _check_schema(name: str, value: dict) -> None:
    """Validate against the ext-tasks repository's published schema
    (schema/2026-07-28/schema.json in github.com/modelcontextprotocol/ext-tasks),
    vendored so the test runs offline and a spec revision is a visible diff."""
    import json
    from pathlib import Path

    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads((Path(__file__).parent / "data" / "mcp_tasks_schema_2026-07-28.json")
                        .read_text())
    assert name in schema["$defs"]
    jsonschema.validate(value, {**schema, "$ref": f"#/$defs/{name}"})


@pytest.mark.parametrize("status,result", [
    ("running", None), ("queued", None), ("done", {"ok": True}), ("error", {"error": "x"}),
    ("cancelled", None), ("interrupted", None)])
def test_task_wire_shapes_match_the_published_schema(ext, status, result):
    _job(ext.facade, status, result=result)
    _check_schema("GetTaskResult", _get(ext, _tid(ext)))


def test_slow_reader_search_returns_native_task_with_original_result(server, monkeypatch):
    import threading

    ready = threading.Event()
    release = threading.Event()
    monkeypatch.setattr(tasks, "SEARCH_GRACE_SECONDS", 0.05)

    def search(query, **kwargs):
        assert kwargs["timeout_ms"] > 15_000
        ready.set()
        assert release.wait(5)
        return {"query": query, "items": [{"id": SID}], "total": 1, "shown": 1}

    from raglex.facade import Facade

    monkeypatch.setattr(Facade, "freetext_for_agent", lambda self, **args: search(**args))
    log: list[dict] = []

    async def go(client):
        async def unblock():
            while not log:
                await asyncio.sleep(0.02)
            release.set()

        unblock_task = asyncio.create_task(unblock())
        try:
            return await client.call_tool("search_text", {"query": "duty of care"})
        finally:
            unblock_task.cancel()

    result = run(_with_client(server, go, extensions=[_tasks_client_extension(log)]))
    assert ready.is_set()
    _check_schema("CreateTaskResult", log[0])
    _check_schema("GetTaskResult", log[-1])
    assert result.structured_content["total"] == 1
    assert any(getattr(item, "uri", None) for item in result.content)


def test_background_search_can_be_polled_by_legacy_client(server, monkeypatch):
    from raglex.facade import Facade

    monkeypatch.setattr(Facade, "freetext_for_agent",
                        lambda self, query, **kw: {"query": query, "total": 0, "shown": 0,
                                            "offset": kw["offset"], "year_to": kw["year_to"]})

    async def go(client):
        args = {"query": "anything", "offset": 3, "year_to": 2025}
        inline = await client.call_tool("search_text", args)
        kickoff = await client.call_tool("search_text", {**args, "background": True})
        task_id = kickoff.structured_content["task_id"]
        assert kickoff.structured_content["complete"] is False
        for _ in range(100):
            result = await client.call_tool("search_result", {"task_id": task_id})
            if result.structured_content.get("status") != "working":
                assert inline.structured_content == result.structured_content
                return
            await asyncio.sleep(0.02)
        pytest.fail("Search never completed")

    run(_with_client(server, go))


@pytest.mark.parametrize("candidate_timeout", [False, True])
def test_fulltext_timeout_queues_complete_search(server, monkeypatch, candidate_timeout):
    from raglex.facade import Facade
    from raglex.fulltext.document import VERIFICATION_TIMEOUT

    def search(self, query, *, timeout_ms=15_000, **kwargs):
        assert kwargs["jurisdictions"] == ["eu"]
        assert kwargs["exact"] is False
        if timeout_ms == 15_000:
            error = ("Document search failed: canceling statement due to statement timeout."
                     if candidate_timeout else VERIFICATION_TIMEOUT)
            return {"query": query, "error": error, "timed_out": True}
        return {"query": query, "total": 1, "shown": 1, "items": [{"id": SID}]}

    monkeypatch.setattr(Facade, "freetext_for_agent", search)

    async def go(client):
        kickoff = await client.call_tool("search_text", {
            "query": "profiling NEAR/8 transparency", "jurisdiction": "eu", "exact": False,
        })
        assert kickoff.structured_content["complete"] is False
        task_id = kickoff.structured_content["task_id"]
        for _ in range(100):
            result = await client.call_tool("search_result", {"task_id": task_id})
            if result.structured_content.get("status") != "working":
                assert result.structured_content["complete"] is True
                assert result.structured_content["total"] == 1
                return
            await asyncio.sleep(0.02)
        pytest.fail("Search never completed")

    run(_with_client(server, go))


def test_large_text_search_can_be_narrowed_by_hudoc_and_eu_metadata(server, monkeypatch):
    import hashlib

    from raglex.core.models import RelationshipType, ResolutionStatus, TypedRelation
    from raglex.fulltext import index

    f = server._test_facade
    documents = [
        ("echr-a", "echr", "echr", DocType.JUDGMENT, date(2020, 1, 1),
         {"respondent": "GBR;IRL", "article": "8;8-1", "violation": "8",
          "doctypebranch": "CHAMBER", "importance": "1"}),
        ("echr-b", "echr", "echr", DocType.JUDGMENT, date(2021, 1, 1),
         {"respondent": "FRA", "article": "8", "nonviolation": "8",
          "doctypebranch": "COMMITTEE"}),
        ("eu-opinion", "eu-cellar", "Advocate General", DocType.OPINION, date(2022, 1, 1),
         {"advocate_general": "Example Advocate", "referring_courts": ["Example referring court"]}),
        ("02016R0679-20160504", "eu-legislation", "EU legislature", DocType.LEGISLATION,
         date(2023, 1, 1), {}),
        ("nl-a", "nl-rechtspraak", "HR", DocType.JUDGMENT, date(2018, 1, 1),
         {"rechtsgebied": "Bestuursrecht; Socialezekerheidsrecht"}),
        ("de-a", "de-openlegaldata", "BGH", DocType.JUDGMENT, date(2019, 1, 1),
         {"court_jurisdiction": "Ordentliche Gerichtsbarkeit", "court_level": "Landgericht",
          "document_type": "Urteil"}),
        ("fr-a", "fr-judilibre", "Cour de cassation / Chambre sociale", DocType.JUDGMENT,
         date(2020, 1, 1),
         {"formation": "Formation restreinte", "solution": "Cassation", "publication": ["Publié"]}),
        ("se-a", "se-domstol", "Högsta domstolen", DocType.JUDGMENT, date(2021, 1, 1),
         {"legal_areas": ["Civilrätt"], "precedential_weight": "VÄGLEDANDE"}),
    ]
    evidence = {}
    with f._open() as (cat, _rs, ts):
        for sid, source, court, kind, day, extra in documents:
            text = f"The phrase personal data appears in {sid}."
            rec = Record(source=source, stable_id=sid, doc_type=kind,
                         title=sid, court=court, decision_date=day,
                         text=text, raw_bytes=text.encode(), extra=extra)
            rec.ensure_payload_hash()
            cat.upsert_document(rec, text_path=str(ts.put(rec.payload_hash, text)))
            evidence[sid] = (rec.payload_hash, hashlib.sha256(text.encode()).hexdigest(), 11, None)
        for sid, anchor in [("echr-a", "Art. 6(1)(f)"), ("echr-a", "art 6(1)(f)"),
                            ("eu-opinion", "Art. 6(1)(f)")]:
            cat.add_relation(sid, TypedRelation(
                relationship_type=RelationshipType.MENTIONS,
                dst_id="02016R0679-20160504", dst_anchor=anchor,
                resolution_status=ResolutionStatus.RESOLVED))
        cat.add_relation("echr-b", TypedRelation(
            relationship_type=RelationshipType.MENTIONS,
            dst_id="02016R0679-20160504", dst_anchor="Art. 6(1)(f)",
            resolution_status=ResolutionStatus.PENDING))

    calls = []

    def search(cat, ts, q, **kwargs):
        calls.append(q)
        assert kwargs["capture_matches"]
        return index.SearchResult(
            matched=list(evidence), match_evidence=evidence, total=len(evidence), verified=len(evidence),
            notes=["Positional ranking exceeded its budget or was unavailable; "
                   "complete matches and counts are retained in stable document-ID order."])

    monkeypatch.setattr(index, "search", search)

    async def go(client):
        async def tool(name, args):
            result = await client.call_tool(name, args)
            return result.structured_content

        initial = await tool("search_text", {"query": '"personal data"', "limit": 1})
        assert initial["match_complete"] and initial["complete"]
        assert initial["ranking_status"] == "unavailable" and initial["order"] == "newest"
        assert not any("stable document-ID order" in warning for warning in initial["warnings"])
        assert initial["items"][0]["id"] == "02016R0679-20160504"
        assert initial["shortlist"][0]["reasons"] == ["recent"]
        assert initial["breakdowns"]["hudoc_violation"]["missing"] == 7
        assert "rows" not in initial and "_agent_rows" not in initial
        handle = {"result_set_id": initial["result_set_id"]}

        violation = initial["breakdowns"]["hudoc_violation"]["values"][0]
        narrowed = await tool("search_text_refine", {
            **handle, "filters": {**violation["filters"], "hudoc_respondent": ["GBR", "FRA"]},
            "facet": "hudoc_branch"})
        assert [row["id"] for row in narrowed["items"]] == ["echr-a"]
        assert narrowed["facet_page"]["values"][0]["label"] == "CHAMBER"

        opinion = await tool("search_text_refine", {
            **handle, "filters": {"jurisdiction": "eu", "doc_type": "opinion",
                                  "eu_referring_court": "Example referring court"}})
        assert opinion["total"] == 1 and opinion["items"][0]["id"] == "eu-opinion"

        for filters, expected in (
            ({"jurisdiction": "nl", "legal_area": "bestuursrecht"}, "nl-a"),
            ({"source": "de-openlegaldata", "court_level": "Landgericht", "decision_form": "Urteil"}, "de-a"),
            ({"jurisdiction": "fr", "formation": "Formation restreinte", "outcome": "Cassation"}, "fr-a"),
            ({"source": "se-domstol", "precedential_weight": "VÄGLEDANDE"}, "se-a"),
        ):
            selected = await tool("search_text_refine", {**handle, "filters": filters})
            assert [row["id"] for row in selected["items"]] == [expected]

        cited = await tool("search_text_refine", {
            **handle, "filters": initial["commonly_cited"][0]["filters"], "limit": 1})
        assert cited["total"] == 2 and cited["next_offset"] == 1
        pinpoint = cited["cited_provisions"][0]
        assert pinpoint["count"] == 2
        pinpointed = await tool("search_text_refine", {
            **handle, "filters": pinpoint["filters"], "offset": 1, "limit": 1})
        assert pinpointed["total"] == 2 and pinpointed["items"][0]["id"] == "echr-a"

        kickoff = await tool("search_text", {"query": '"personal data"', "limit": 1, "background": True})
        for _ in range(100):
            background = await tool("search_result", {"task_id": kickoff["task_id"]})
            if background.get("status") != "working":
                break
            await asyncio.sleep(.02)
        else:
            pytest.fail("The background search never returned its result set.")
        background_refined = await tool("search_text_refine", {
            "result_set_id": background["result_set_id"], "filters": violation["filters"]})
        assert [row["id"] for row in background_refined["items"]] == ["echr-a"]

        # Another façade shares the snapshot through the catalogue. Owner and expiry
        # still gate lookup, including the background worker path.
        forbidden = f.refine_text_result_set(
            initial["result_set_id"], owner="another-client", filters={}, sort="newest",
            offset=0, limit=1, passages=1, facet=None, facet_offset=0)
        assert "expired" in forbidden["error"]

        _put(f, "echr-a", "A replacement rendition.", "Replacement")
        changed = await tool("search_text_refine", {**handle, "filters": violation["filters"]})
        assert changed["total"] == 1 and changed["match_complete"]
        assert changed["items"][0]["passage_status"] == "unavailable"
        assert changed["gaps"][0]["where"] == "passages"
        with f._open() as (cat, _rs, _ts):
            cat.conn.execute("UPDATE mcp_search_result_sets SET expires_at=0")
            cat.commit()
        expired = await tool("search_text_refine", handle)
        assert "expired" in expired["error"]

    run(_with_client(server, go))
    assert calls == ['"personal data"', '"personal data"']


def test_lookup_validation_is_actionable(server):
    async def go(c):
        return await c.call_tool("lookup", {"citation": SID, "max_chars": 1500})
    body = run(_with_client(server, go)).structured_content
    assert "max_chars must be between" in body["error"]
    assert not body["complete"]


@pytest.mark.parametrize("prompt", [False, True])
def test_lookup_does_not_wait_for_a_person_unless_requested(server, monkeypatch, prompt):
    from raglex.facade import Facade

    def ambiguous(self, **kwargs):
        return {"ambiguous": True, "held": False,
                "candidates": [{"stable_id": SID}, {"stable_id": "another-case"}]}
    monkeypatch.setattr(Facade, "lookup", ambiguous)
    cb, asked = _elicit_with("accept", {"authority": SID})

    async def go(c):
        args = {"citation": "Smith"}
        if prompt:
            args["ask_to_choose"] = True
        return await c.call_tool("lookup", args)
    body = run(_with_client(server, go, elicitation_callback=cb)).structured_content
    assert bool(asked) == prompt
    assert len(body["candidates"]) == (1 if prompt else 2)
