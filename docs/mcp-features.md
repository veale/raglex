# The MCP surface: protocol features beyond plain tools

RagLex's MCP server (`src/raglex/mcp_server.py`) runs on the Python SDK `mcp` 2.3 and
speaks protocol 2026-07-28 over stateless HTTP. On top of plain tools it uses six
newer protocol features, each in its own module under `src/raglex/mcp_ext/`. Every
one degrades by construction: a client that does not support a feature gets the
same reply it always got.

| Feature | Module | What a client gets |
|---|---|---|
| Typed replies | `contract.py` | an `outputSchema` per tool, and `complete` + `gaps` in every reply |
| Resources | `resources.py` | `raglex://` links to a document, to the exact version quoted, and to a provision |
| Web links | `web.py` | a `web` field linking to the RagLex reader at the pinpoint |
| Elicitation | `elicit.py` | a question to the person: which case, or whether to run a destructive op |
| MCP Apps | `apps.py` + `frontend/mcp-app/` | an interactive reader rendered inside the chat |
| Prompts | `prompts.py` | four research workflows offered as slash commands |
| Tasks | `tasks.py` | a long maintenance job returned as a pollable, cancellable task |

Tests: `tests/test_mcp_features.py` (Python) and `frontend/mcp-app/model.test.ts` (Vitest).

---

## Typed replies: `complete` and `gaps`

This is the feature that matters most for RagLex. Its typical failure is a reply
that looks finished but is not (see `CLAUDE.md`). Every tool's reply carries two
required fields:

- `complete: bool`
- `gaps: [{where, reason, remedy?}]`

Each gap says what is missing and how to get it. A listing that filled its `limit`
gets a gap. So does a body window that stopped early, a pincite that resolved only
to its parent provision, a citer count that is a floor, or a legislative status that
contradicts the text.

To make a new limit visible, write an auditor for it:

```python
@audits("my_tool")
def _(body: dict, args: dict) -> list[Gap]:
    if body.get("truncated"):
        return [Gap(where="results", reason="…", remedy="call again with offset=…")]
    return []
```

The rules:

- **A reply that drops data must have an auditor that says so.** Without one, the
  model reports a partial answer as the whole one.
- **Reply models must be imported into `mcp_server`'s module globals.** The SDK
  resolves string annotations against that module. An import inside
  `build_server` fails only when the tool is first listed.
- **A facade result with `complete: False` stays incomplete.** `finish()` adds a
  generic gap if no auditor names one.

The text block is compact JSON. The SDK's default rendering is indented, which
costs about a third more tokens and adds nothing.

## `raglex://` resources

| URI | Returns |
|---|---|
| `raglex://doc/{+stable_id}{?offset}` | the current text, in 120k-character windows; each window names the next |
| `raglex://version/{payload_hash}/{+stable_id}{?offset}` | the text at one payload: the exact bytes a quotation came from |
| `raglex://provision/{label}/{+stable_id}` | one provision, with its heading path |

Replies from `lookup`, `get_provision` and `get_document_body` include up to three
`resource_link` blocks:

- a link to the document;
- a link to the exact version quoted;
- a link to the provision.

A link costs about 40 tokens; the text it points to can cost thousands.

A version is read only if its hash has belonged to that document, either as the
current version or an archived one. The text store is content-addressed, so without
that check any stored text could be read under any document's name.

## Web links

Every single-document reply carries `web`. It looks like this:

```
https://…/#/article/ewhc/admin/2016/2768/section/%5B7%5D
```

The server instructions state the URL pattern once, so a model can also build a link
for a document it found in a list. Rows in a listing carry no link, which is what
keeps this cheap in tokens.

Two encoding rules:

- Slashes in the id stay as they are.
- The pinpoint is percent-encoded in full.

Watch for one SDK behaviour: the SDK parses a JSON-looking argument before the tool
sees it. So `pincite="[7]"` arrives as the list `[7]`. `_one_pinpoint` undoes that.

## Elicitation (the multi-round-trip retry)

The server asks the person a question in two cases:

- **A citation matches several cases** (`lookup`). The person picks one from a
  labelled list.
- **A maintenance op changes or deletes corpus state.** This covers every op in
  `elicit.ALWAYS_CONFIRM`, and any op called with `apply: true`. A dry run is never
  confirmed: asking before a harmless call teaches people to click through.

How a confirmation works:

- **It is bound to a fingerprint of the exact op and arguments.** A "yes" to one
  call cannot authorise a different one.
- **The admin gate runs before the question.** A reader is never asked to confirm
  something they cannot run.
- **A client that cannot ask the person runs the op as before.** That includes older
  clients, and agents with no person behind them.

Request state is signed with a key derived from the deployment's session secret, so
a retry survives a redeploy.

Every name in `ALWAYS_CONFIRM` must be a real op. A misspelt name is never asked
about, and nothing would say so. The test checks the names against the live registry.
It already caught two invented names.

## MCP Apps: the reader

`open_reader(target, view=document|citers|search, pincite, query, jurisdiction)` is
linked to `ui://raglex/reader.html`. Supporting hosts render the reader as an
interactive view; other hosts get the ordinary reply. The reader lets the person:

- read a document from the pinpoint, with the pinpoint highlighted;
- click a paragraph to see who cites it;
- follow a citer, then come back;
- filter citers by jurisdiction;
- send a quotation into the conversation with **Cite**. It includes the version
  link, so the model can check it later.

The reader is built by `npm run build` (`vite.mcp-app.config.ts`) into
`frontend/dist/mcp-app/reader.html`. It is a single self-contained file, because
hosts render it in a sandboxed iframe that cannot fetch other assets. The server
reads it from the same places the web app looks for `dist`. If the build is missing,
the server serves a fallback page; it never fails to start.

The view logic lives in `frontend/mcp-app/model.ts` as pure functions, so the
Vitest tests can cover it without a host.

## Prompts

There are four: `good_law`, `provision_case_law`, `phrase_survey` and
`verify_quotation`. Each prompt describes a workflow that uses the tools in the
intended order. Each also tells the model to check `complete` before stating a count.

## Tasks (`io.modelcontextprotocol/tasks`)

A `maintenance` call that starts a job returns a task, if the client declared the
Tasks extension at protocol 2026-07-28 or later. The client then calls:

- `tasks/get`, which reads the job;
- `tasks/cancel`, which stops it.

A Tasks-capable client's `search` or `search_text` runs as a reader-authorized
job. If it finishes within 1.5 seconds the call returns its ordinary search
reply. Otherwise it returns a task and `tasks/get` delivers the same search
reply when the job finishes. Clients without the extension can pass
`background=true` and poll `search_result(task_id)`. Synchronous searches keep
their short database budget. Background search statements can run for up to
300 seconds and two reader searches can run alongside maintenance jobs.
A search interrupted by a restart reports that it needs to be submitted again.

Other maintenance clients receive the original synchronous reply with `job_id`.

**The server stores no tasks.** The task id is an HMAC-signed token. It holds:

- the job's root id;
- the caller's OAuth client id;
- the creation time;
- the TTL.

Because the job row in the catalogue is already durable, a task survives a restart.
Under OAuth, the signing key derives from the session secret. A stdio server uses a
random key, so its tasks end when the process does. A forged task id gets the same
`-32602 Unknown task` as one belonging to another client, an expired one, or one
whose job was pruned. Using one error for all four reveals nothing to a stranger.

How job statuses map to task statuses:

| Job status | Task status |
|---|---|
| `queued`, `running` | `working`, with the progress line as `statusMessage` |
| `done` | `completed` |
| `done` with an `error` in its result | `completed`, `isError` |
| `error` | `completed`, `isError` |
| `interrupted`, and no newer attempt exists | `completed`, `isError`, with the remedy |
| `cancelled` | `cancelled` |

Two of these rows need explaining:

- **An error hidden inside `done`.** This is how a resume `TypeError` once hid
  (`CLAUDE.md` §1). A task must not report it as success.
- **An `interrupted` job.** Auto-resume starts a *new* job in the same chain. So
  `tasks/get` follows the chain from the root id to its newest attempt, rather than
  reporting the original row as dead.

The spec reserves `failed` for JSON-RPC errors, so a job that failed is a completed
task with `isError`.

The tests validate every status against the published schema, vendored at
`tests/data/mcp_tasks_schema_2026-07-28.json`. The integration follows mcp-testkit's
reference skeleton (MIT, AgentSpan). If the SDK ships its own Tasks support, replace
`tasks.py` with it. The job mapping above is the part worth keeping.
