"""The MCP Tasks extension (``io.modelcontextprotocol/tasks``, protocol 2026-07-28).

Long maintenance in RagLex already runs as a *job*: a durable row in the catalogue
that survives restarts, resumes from a checkpoint and can be cancelled. A
``maintenance`` op that starts one used to answer ``{"job_id": ...}`` and leave the
client to poll ``jobs_list`` by hand. To a client that declares this extension, the
same call now answers with a task, and ``tasks/get`` / ``tasks/cancel`` read and
stop the job behind it.

Why the task holds no state of its own
--------------------------------------
The task id is a sealed token: the job's *root* id, the caller's OAuth client, when
it was created and how long it lives, signed with HMAC. The server keeps no task
table, so:

* a task outlives a redeploy exactly as long as its job does (the spec forbids
  returning a task before it is durably created — the job row is that record);
* the HTTP transport stays stateless, and any process can answer ``tasks/get``;
* an id cannot be guessed or forged, and one client's task is refused to another
  (the spec requires both).

The *root* id is stored, not the job id, because an interrupted job is resumed as
a NEW job in the same chain. Polling the original id would report "interrupted"
for work that is in fact still going — the same silent wrong answer CLAUDE.md §1
records for resume cursors. ``tasks/get`` follows the chain to its newest attempt.

Mapping (the spec reserves ``failed`` for JSON-RPC errors; a tool's own failure is
``completed`` with ``isError``):

=================  ===============================================================
job status         task
=================  ===============================================================
queued, running    working (statusMessage: the job's progress)
done               completed — unless the result carries ``error``, which is how a
                   resume ``TypeError`` once hid inside a "done" job (CLAUDE.md §1);
                   then completed with ``isError``
error              completed, ``isError``
interrupted        completed, ``isError``, with the remedy — only once no newer
                   attempt exists, i.e. auto-resume did not or could not take it
cancelled          cancelled
row gone           unknown task (-32602): the job table was pruned
=================  ===============================================================

Every other tool, and every client that does not declare the extension, gets the
ordinary synchronous result, which the spec also accepts from a Tasks server.

The shape of ``TaskIdParams``, ``methods()``, ``intercept_tool_call`` and the
capability check follows mcp-testkit's ``task_tools.py`` (MIT, Copyright 2026
AgentSpan), the reference integration of this extension with the Python SDK 2.3.
If the SDK ships its own Tasks support, replace this module with it.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from contextvars import ContextVar

import anyio
from datetime import datetime, timezone
from typing import Any

from mcp.server.extension import Extension, MethodBinding
from mcp.server.mcpserver import require_client_extension
from mcp.shared.exceptions import MCPError
from mcp.types import INVALID_PARAMS, CallToolResult, RequestParams

from . import contract, resources

TASKS_EXTENSION = "io.modelcontextprotocol/tasks"
# Versions are dates, so they compare as strings. An older session cannot carry a
# flat ``resultType: "task"`` result, so it always gets the synchronous answer.
TASKS_PROTOCOL_VERSION = "2026-07-28"
SEARCH_TOOLS = frozenset({"search", "search_text"})
TASK_TOOLS = SEARCH_TOOLS | {"maintenance"}
_search_as_task = ContextVar("search_as_task", default=False)
SEARCH_GRACE_SECONDS = 1.5

# A task is readable for a week. Long backfills run for days; a shorter TTL would
# make a client lose sight of a job that is still running. The job table is pruned to
# its newest 200 rows regardless, which ends a task sooner on a busy box.
DEFAULT_TTL_MS = 7 * 24 * 3600 * 1000
# Jobs report progress every few seconds at most; polling faster only costs requests.
POLL_INTERVAL_MS = 5000
KEY_LABEL = b"raglex/mcp/tasks/v1"
_SIG_BYTES = 16  # 128 bits: unguessable, and keeps the id short

CANCELLED_BY_CLIENT = "Cancelled by client"


class TaskIdParams(RequestParams):
    task_id: str


class TaskUpdateParams(TaskIdParams):
    # RagLex jobs never ask for input, so no task is ever input_required; the field
    # is accepted so a well-formed tasks/update validates and gets its ack.
    input_responses: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# Sealed task ids
# ---------------------------------------------------------------------------

def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def derive_key(secret: str | bytes | None) -> bytes:
    """The signing key: derived from the deployment secret so ids survive a restart,
    or random for a process with none (stdio), whose tasks end with it anyway."""
    if not secret:
        return secrets.token_bytes(32)
    if isinstance(secret, str):
        secret = secret.encode()
    return hmac.new(secret, KEY_LABEL, hashlib.sha256).digest()


def seal(key: bytes, claims: dict) -> str:
    body = json.dumps(claims, separators=(",", ":"), sort_keys=True).encode()
    sig = hmac.new(key, body, hashlib.sha256).digest()[:_SIG_BYTES]
    return f"{_b64(body)}.{_b64(sig)}"


def unseal(key: bytes, task_id: str) -> dict | None:
    try:
        body_b64, sig_b64 = task_id.split(".")
        body, sig = _unb64(body_b64), _unb64(sig_b64)
    except (ValueError, TypeError):
        return None
    good = hmac.new(key, body, hashlib.sha256).digest()[:_SIG_BYTES]
    if not hmac.compare_digest(sig, good):
        return None
    try:
        claims = json.loads(body)
    except ValueError:
        return None
    return claims if isinstance(claims, dict) else None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _iso(value: float | str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        try:
            ts = datetime.fromisoformat(value)
        except ValueError:
            return None
    else:
        ts = datetime.fromtimestamp(value, timezone.utc)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _caller() -> str:
    """Who owns a task: the OAuth client id, or "" with no auth (stdio, or an
    unauthenticated deployment, which trusts every caller anyway)."""
    try:
        from mcp.server.auth.middleware.auth_context import get_access_token
    except ImportError:  # pragma: no cover
        return ""
    token = get_access_token()
    return (token.client_id or "") if token else ""


def declares_tasks(ctx) -> bool:
    """True if this request may get a task: protocol 2026-07-28 or later, with the
    extension declared by the client."""
    version = getattr(ctx, "protocol_version", None)
    if not version or version < TASKS_PROTOCOL_VERSION:
        return False
    session = getattr(ctx, "session", None)
    caps = getattr(session, "client_capabilities", None)
    return bool(caps and caps.extensions and TASKS_EXTENSION in caps.extensions)


def _job_id_of(result: Any) -> str | None:
    if not isinstance(result, CallToolResult) or result.is_error:
        return None
    body = result.structured_content
    if not isinstance(body, dict):
        return None
    job_id = body.get("job_id")
    return job_id if isinstance(job_id, str) and job_id else None


def _progress_message(row: dict) -> str:
    from ..jobs import fmt_progress

    label = row.get("label") or row.get("kind") or "job"
    if row.get("status") == "queued":
        return f"{label}: queued, waiting for a slot"
    progress = fmt_progress(row.get("progress") or {})
    note = " (stalled: its process stopped reporting)" if row.get("stalled") else ""
    return f"{label}: {progress}{note}" if progress else f"{label}{note}"


def _job_reply(row: dict, *, failure: str | None = None) -> dict:
    """A completed task's tool result: the maintenance reply for a finished job."""
    body = {
        "job_id": row.get("id"), "kind": row.get("kind"), "label": row.get("label"),
        "status": row.get("status"), "started_at": row.get("started_at"),
        "finished_at": row.get("finished_at"), "progress": row.get("progress"),
        "result": row.get("result"),
        "attempt": (row.get("resume") or {}).get("attempt"),
    }
    if failure:
        body["error"] = failure
    result = contract.finish("maintenance", body, {})
    if failure:
        result.is_error = True
    data = result.model_dump(by_alias=True, mode="json", exclude_none=True)
    data.pop("resultType", None)
    data.pop("_meta", None)
    return data


# ---------------------------------------------------------------------------
# The extension
# ---------------------------------------------------------------------------

class TasksExtension(Extension):
    """Serves job-starting ``maintenance`` calls as tasks, plus ``tasks/get``,
    ``tasks/cancel`` and ``tasks/update``."""

    identifier = TASKS_EXTENSION

    def __init__(self, facade, *, secret: str | bytes | None = None,
                 ttl_ms: int = DEFAULT_TTL_MS, clock=time.time):
        self.facade = facade
        self._key = derive_key(secret)
        self._ttl_ms = ttl_ms
        self._clock = clock

    def methods(self):
        return [
            MethodBinding("tasks/get", TaskIdParams, self._tasks_get),
            MethodBinding("tasks/cancel", TaskIdParams, self._tasks_cancel),
            MethodBinding("tasks/update", TaskUpdateParams, self._tasks_update),
        ]

    # -- tools/call ---------------------------------------------------------
    async def intercept_tool_call(self, params, ctx, call_next):
        if params.name not in TASK_TOOLS or not declares_tasks(ctx):
            return await call_next(ctx)
        if params.name in SEARCH_TOOLS:
            token = _search_as_task.set(True)
            try:
                result = await call_next(ctx)
            finally:
                _search_as_task.reset(token)
            body = getattr(result, "structured_content", None) or {}
            task_id = body.get("task_id")
            if not task_id:
                return result
            claims, row = await anyio.to_thread.run_sync(self._owned_row, task_id)
            with anyio.move_on_after(SEARCH_GRACE_SECONDS):
                while row["status"] in ("queued", "running"):
                    await anyio.sleep(0.2)
                    claims, row = await anyio.to_thread.run_sync(self._owned_row, task_id)
            if row["status"] not in ("queued", "running"):
                return self._search_reply(row)
            return {"resultType": "task", **self._view(task_id, claims["c"], row)}

        result = await call_next(ctx)
        job_id = _job_id_of(result)
        if job_id is None:
            return result
        row = await anyio.to_thread.run_sync(self._row, job_id)
        if row is None:
            return result
        root = (row.get("resume") or {}).get("root_job_id") or job_id
        task_id, now = self._issue(root)
        return {"resultType": "task", **self._view(task_id, now, row)}

    def _issue(self, job_id):
        now = int(self._clock())
        return seal(self._key, {"j": job_id, "o": _caller(), "c": now,
                                "t": self._ttl_ms, "n": _b64(secrets.token_bytes(6))}), now

    def start_search(self, tool, args, *, background):
        """Called after the tool SDK validates and normalizes arguments."""
        if not (background or _search_as_task.get()):
            return None
        from ..jobs import JobManager

        job = JobManager(self.facade, origin="mcp").start(
            "mcp-search", tool, {"tool": tool, "args": args})
        if not job.get("job_id"):
            return contract.finish(tool, {"error": "Could not queue the search."}, {})
        task_id, _ = self._issue(job["job_id"])
        return contract.finish(tool, {
            "query": args["query"], "task_id": task_id, "complete": False,
            "status": "working", "hint": "Call search_result with this task_id to get the result.",
        }, {})

    def search_result(self, task_id):
        try:
            _, row = self._owned_row(task_id)
        except MCPError:
            return contract.finish("search_result", {"error": "Unknown or expired search task."}, {})
        if row["kind"] != "mcp-search":
            return contract.finish("search_result", {"error": "Unknown or expired search task."}, {})
        if row["status"] in ("queued", "running"):
            return contract.finish("search_result", {
                "status": "working", "status_message": _progress_message(row),
                "task_id": task_id, "complete": False,
            }, {})
        return self._search_reply(row)

    def _search_reply(self, row):
        payload = row.get("result") or {}
        result = payload.get("search_result")
        if row["status"] != "done" or not isinstance(result, dict):
            result = {"error": {
                "cancelled": "Search cancelled.",
                "interrupted": "Search interrupted by a service restart. Submit the same search again.",
            }.get(row["status"], "Search could not finish. Submit the search again.")}
        tool = payload.get("tool") or "search_result"
        reply = contract.finish(tool, result, {"k": payload.get("k", 10)},
                                resources.links_for(tool, result, {}, self.facade))
        reply.is_error = bool(result.get("error"))
        return reply

    # -- tasks/* --------------------------------------------------------------
    async def _tasks_get(self, ctx, params: TaskIdParams):
        claims, row = await anyio.to_thread.run_sync(self._lookup, ctx, params.task_id)
        return {"resultType": "complete", **self._view(params.task_id, claims["c"], row)}

    async def _tasks_cancel(self, ctx, params: TaskIdParams):
        """Cancel the job if it has not finished; a finished one is left as it is.
        Both get the acknowledgement, as the spec asks."""
        _claims, row = await anyio.to_thread.run_sync(self._lookup, ctx, params.task_id)
        if row.get("status") in ("queued", "running"):
            from ..jobs import JobManager
            await anyio.to_thread.run_sync(JobManager(self.facade, origin="mcp").cancel, row["id"])
        return {"resultType": "complete"}

    async def _tasks_update(self, ctx, params: TaskUpdateParams):
        await anyio.to_thread.run_sync(self._lookup, ctx, params.task_id)
        return {"resultType": "complete"}

    # -- internals -------------------------------------------------------------
    def _row(self, job_id: str) -> dict | None:
        from ..jobs import JobManager
        row = JobManager(self.facade, origin="mcp").get(job_id, tail=0)
        return None if row.get("status") == "unknown" else row

    def _latest(self, root: str) -> dict | None:
        """The newest attempt in a job's resume chain."""
        with self.facade._open() as (cat, _rs, _ts):
            hit = cat.conn.execute(
                "SELECT job_id FROM jobs WHERE job_id = ? OR root_job_id = ? "
                "ORDER BY attempt DESC, started_at DESC LIMIT 1", (root, root)).fetchone()
        return self._row(hit["job_id"]) if hit else None

    def _lookup(self, ctx, task_id: str) -> tuple[dict, dict]:
        require_client_extension(ctx, TASKS_EXTENSION)
        return self._owned_row(task_id)

    def _owned_row(self, task_id: str) -> tuple[dict, dict]:
        claims = unseal(self._key, task_id)
        # One message for forged, foreign, expired and pruned: the spec asks for
        # -32602 on an unknown task, and saying WHICH would confirm to a stranger
        # that someone else's task exists.
        unknown = MCPError(code=INVALID_PARAMS, message=f"Unknown task: {task_id}")
        if claims is None or claims.get("o", "") != _caller():
            raise unknown
        ttl = claims.get("t")
        if isinstance(ttl, int) and self._clock() > claims.get("c", 0) + ttl / 1000:
            raise unknown
        row = self._latest(str(claims.get("j", "")))
        if row is None:
            raise unknown
        return claims, row

    def _view(self, task_id: str, created: int, row: dict) -> dict:
        status = row.get("status")
        task: dict[str, Any] = {
            "taskId": task_id,
            "createdAt": _iso(created),
            "lastUpdatedAt": _iso(row.get("finished_at") or row.get("started_at")) or _iso(created),
            "ttlMs": self._ttl_ms,
        }
        if status in ("queued", "running"):
            task.update(status="working", statusMessage=_progress_message(row),
                        pollIntervalMs=POLL_INTERVAL_MS)
        elif status == "cancelled":
            task.update(status="cancelled", statusMessage=f"{row.get('label') or 'job'}: cancelled")
        elif row.get("kind") == "mcp-search":
            result = self._search_reply(row).model_dump(by_alias=True, mode="json", exclude_none=True)
            result.pop("resultType", None)
            result.pop("_meta", None)
            task.update(status="completed", result=result)
        elif status == "done":
            err = (row.get("result") or {}).get("error") if isinstance(row.get("result"), dict) else None
            task.update(status="completed", result=_job_reply(
                row, failure=f"the job finished but reported an error: {err}" if err else None))
        elif status == "interrupted":
            task.update(status="completed", result=_job_reply(row, failure=(
                "the job was interrupted (its process stopped) and was not resumed; "
                f"restart job {row.get('id')} from the web Jobs panel, or run the same "
                "maintenance op again (a checkpointed job resumes where it stopped)")))
        else:  # "error", or any status this module does not know: never report success
            # The job's own error is in its result; the last log line is often only a
            # "— error —" divider, so it is the fallback, not the message.
            res = row.get("result")
            detail = (res.get("error") if isinstance(res, dict) else None) or row.get("last") or ""
            task.update(status="completed", result=_job_reply(
                row, failure=f"the job ended with status {status!r}: {detail}".rstrip(": ")))
        return task


def extension(facade, *, secret=None) -> TasksExtension:
    return TasksExtension(facade, secret=secret)
