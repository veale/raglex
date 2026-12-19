"""``raglex://`` resources: documents, provisions and payload-pinned versions.

Three templates, each answering a question a tool reply can only point at:

``raglex://doc/{+stable_id}{?offset}``
    The document as served NOW, one window at a time. A window that stops early says
    so in its own header and names the next window's URI, so a client that follows
    links can read a 2.4 MB act without ever being told it has the whole thing.

``raglex://version/{payload_hash}/{+stable_id}{?offset}``
    The document as it was at one PAYLOAD — the exact bytes a quotation came from.
    Documents here are re-harvested and the old version is archived, not overwritten,
    so a quotation taken last month can still be checked against the text it quoted
    even after the source corrected it. The hash must be one this document has actually
    carried (current or archived): the text store is content-addressed, and without
    that check any hash in it would be readable under any document's name.

``raglex://provision/{label}/{+stable_id}``
    One provision, by its citable label, with its heading path.

``{+stable_id}`` because ids carry slashes (``ukpga/2018/12``, ``ewhc/admin/2016/2768``),
and the SDK's template matcher allows exactly one such multi-segment variable, which
is why the hash and label come first.

Tool replies attach these as ``resource_link`` content blocks — a pointer the client
may fetch, not text pasted into the model's context.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING
from urllib.parse import quote

from mcp.types import ResourceLink

if TYPE_CHECKING:
    from ..facade import Facade

#: Characters per resource window. Well under the 1 MB message ceiling once JSON
#: escaping and the header are added; the same budget the body tool defaults to.
WINDOW = 120_000
#: Links attached to one listing reply. Each is ~60 tokens of the model's context; ten
#: covers a page of results without a citer list turning into a link dump.
MAX_LINKS = 10
TEXT_MIME = "text/markdown"


def doc_uri(stable_id: str, offset: int | None = None) -> str:
    uri = f"raglex://doc/{quote(stable_id, safe='/')}"
    return f"{uri}?offset={offset}" if offset else uri


def version_uri(payload_hash: str, stable_id: str, offset: int | None = None) -> str:
    uri = f"raglex://version/{payload_hash}/{quote(stable_id, safe='/')}"
    return f"{uri}?offset={offset}" if offset else uri


def provision_uri(label: str, stable_id: str) -> str:
    return f"raglex://provision/{quote(str(label), safe='')}/{quote(stable_id, safe='/')}"


# -- reading ------------------------------------------------------------------------
class NotAVersionOf(LookupError):
    """A payload hash that this document has never carried."""


def _known_hashes(cat, stable_id: str) -> set[str]:
    doc = cat.get_document(stable_id)
    hashes = {doc["payload_hash"]} if doc is not None and doc["payload_hash"] else set()
    hashes.update(r["payload_hash"] for r in cat.list_versions(stable_id) if r["payload_hash"])
    return hashes


def _window(text: str, offset: int, *, title: str, stable_id: str, payload_hash: str,
            next_uri) -> str:
    """A text window with a header that cannot be mistaken for the whole document.

    The header sits ABOVE a rule and the text below it is byte-for-byte the stored text,
    so a quotation copied from the body is exactly what the payload holds."""
    total = len(text)
    start = max(0, min(int(offset or 0), total))
    end = min(total, start + WINDOW)
    lines = [f"# {title}", "",
             f"- id: `{stable_id}`",
             f"- version: `{payload_hash}`",
             f"- characters {start:,}–{end:,} of {total:,}"
             + ("" if (start == 0 and end == total) else " — PARTIAL")]
    if end < total:
        lines.append(f"- continues at: {next_uri(end)}")
    if start > 0:
        lines.append("- starts mid-document; earlier text is at offset=0")
    return "\n".join(lines) + "\n\n---\n\n" + text[start:end]


def read_document(facade: Facade, stable_id: str, offset: int = 0) -> str:
    target = facade.canonical_read_target(stable_id)["stable_id"]
    with facade._open() as (cat, _rs, ts):
        doc = cat.get_document(target)
        if doc is None or not doc["payload_hash"]:
            raise LookupError(f"{stable_id!r} is not held, or has no text")
        text = ts.get(doc["payload_hash"])
        return _window(text, offset, title=doc["title"] or target, stable_id=target,
                       payload_hash=doc["payload_hash"],
                       next_uri=lambda at: doc_uri(target, at))


def read_version(facade: Facade, payload_hash: str, stable_id: str, offset: int = 0) -> str:
    with facade._open() as (cat, _rs, ts):
        if payload_hash not in _known_hashes(cat, stable_id):
            raise NotAVersionOf(f"{payload_hash} is not a version of {stable_id!r}")
        doc = cat.get_document(stable_id)
        try:
            text = ts.get(payload_hash)
        except OSError as exc:
            # Archived metadata can outlive its bytes. Say so: an empty read would look
            # like a document that was always blank.
            raise LookupError(f"version {payload_hash} of {stable_id!r} is recorded "
                              "but its text is no longer stored") from exc
        return _window(text, offset, title=(doc["title"] if doc else None) or stable_id,
                       stable_id=stable_id, payload_hash=payload_hash,
                       next_uri=lambda at: version_uri(payload_hash, stable_id, at))


def read_provision(facade: Facade, label: str, stable_id: str) -> str:
    target = facade.canonical_read_target(stable_id)["stable_id"]
    result = facade.get_provision(target, label=label, context=0)
    if result.get("error"):
        raise LookupError(f"{label!r} in {target!r}: {result['error']}")
    focus = [s for s in result.get("segments") or [] if s.get("focus")] or \
        (result.get("segments") or [])
    path = " › ".join(p.get("label") or "" for p in result.get("path") or [] if p.get("label"))
    head = [f"# {result.get('title') or target} — {label}", "", f"- id: `{target}`"]
    if path:
        head.append(f"- within: {path}")
    if result.get("anchor_exact") is False:
        head.append(f"- NOTE: {label!r} resolved to its parent provision, not exactly")
    return "\n".join(head) + "\n\n---\n\n" + "\n\n".join(s.get("text") or "" for s in focus)


def register(mcp, facade: Facade) -> None:
    from mcp.server.mcpserver.resources import ResourceSecurity

    # Stable ids are not filesystem paths, but the SDK's defaults would still refuse
    # one that happened to start with "/" — keep the traversal and NUL checks, which
    # are the ones that guard anything here.
    ids = ResourceSecurity(reject_absolute_paths=False)

    @mcp.resource("raglex://doc/{+stable_id}{?offset}", mime_type=TEXT_MIME,
                  name="document", title="RagLex document (current text)",
                  description="A held document's current text, one window at a time; a "
                              "partial window names the next.", security=ids)
    def document(stable_id: str, offset: int = 0) -> str:
        return read_document(facade, stable_id, int(offset or 0))

    @mcp.resource("raglex://version/{payload_hash}/{+stable_id}{?offset}",
                  mime_type=TEXT_MIME, name="document-version",
                  title="RagLex document (exact version)",
                  description="The exact text of one payload version of a document — "
                              "what a quotation pinned to that hash was taken from.",
                  security=ids)
    def version(payload_hash: str, stable_id: str, offset: int = 0) -> str:
        return read_version(facade, payload_hash, stable_id, int(offset or 0))

    @mcp.resource("raglex://provision/{label}/{+stable_id}", mime_type=TEXT_MIME,
                  name="provision", title="RagLex provision",
                  description="One provision of a document by its citable label.",
                  security=ids)
    def provision(label: str, stable_id: str) -> str:
        return read_provision(facade, label, stable_id)


# -- linking --------------------------------------------------------------------------
def _link(uri: str, name: str, title: str | None, description: str) -> ResourceLink:
    return ResourceLink(type="resource_link", uri=uri, name=name, title=title,
                        description=description, mime_type=TEXT_MIME)


def payload_hashes(facade: Facade, ids: Iterable[str]) -> dict[str, str]:
    ids = [i for i in dict.fromkeys(ids) if i]
    if not ids:
        return {}
    with facade._open() as (cat, _rs, _ts):
        rows = cat.conn.execute(
            "SELECT stable_id, payload_hash FROM documents WHERE stable_id IN "
            f"({','.join('?' * len(ids))})", ids).fetchall()
    return {r["stable_id"]: r["payload_hash"] for r in rows if r["payload_hash"]}


def links_for(tool: str, body: dict, args: dict, facade: Facade) -> list[ResourceLink]:
    """The resource links worth attaching to one tool reply.

    A reply that quotes text gets the VERSION link — the citation for what was quoted.
    A listing gets document links for its page. Anything else gets none: a link the
    client has no reason to follow is context spent for nothing."""
    if body.get("error"):
        return []
    if tool in ("lookup", "get_provision", "get_document_body"):
        sid = body.get("stable_id") or (body.get("read_target") or {}).get("stable_id")
        if not sid:
            return []
        ph = body.get("payload_hash") or payload_hashes(facade, [sid]).get(sid)
        out = [_link(doc_uri(sid), sid, body.get("title"), "Current text, windowed")]
        if ph:
            out.append(_link(version_uri(ph, sid), f"{sid}@{ph[:12]}", body.get("title"),
                             "The exact version these passages were read from — cite this "
                             "when quoting"))
        label = args.get("pinpoint")
        if label:
            out.append(_link(provision_uri(str(label), sid), f"{sid} {label}",
                             body.get("title"), f"Provision {label}"))
        if tool == "get_document_body" and body.get("truncated"):
            nxt = (body.get("window") or {}).get("next_offset")
            if nxt:
                out.append(_link(doc_uri(sid, nxt), f"{sid} from {nxt}",
                                 body.get("title"), "The next window of this text"))
        return out
    rows: list[tuple[str, str | None]] = []
    if tool in ("search_text", "search_text_refine"):
        hits = {r["id"]: r for r in [*(body.get("shortlist") or []), *(body.get("items") or [])]
                if r.get("id") and r.get("passage_status") != "unavailable"}
        rows = [(sid, r.get("title")) for sid, r in hits.items()]
    elif tool in ("citing_documents", "search"):
        rows = [(r.get("stable_id"), r.get("title") or r.get("cite"))
                for r in body.get("results") or []]
    return [_link(doc_uri(sid), sid, title if isinstance(title, str) else None,
                  "Full text") for sid, title in rows[:MAX_LINKS] if sid]
