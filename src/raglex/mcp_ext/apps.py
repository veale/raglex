"""The interactive reader, served as an MCP App (``io.modelcontextprotocol/ui``).

One ``ui://`` resource — a single self-contained HTML file built from
``frontend/mcp-app`` into ``frontend/dist/mcp-app/reader.html`` — rendered by the host in
a sandboxed iframe when ``open_reader`` is called. The view fetches everything it shows
through the host (``tools/call`` back to this server), so it needs no network access and
no credentials of its own.

It is bound to ONE tool, ``open_reader``, not to ``lookup``/``search_text``: a host
renders an app every time its tool is called, and an agent calls lookup a dozen times
in one piece of research. The reader is for when the person wants to read.

Hosts without MCP Apps get ``open_reader``'s ordinary structured reply — the same data
the underlying tool returns — so the tool is never a dead end.
"""

from __future__ import annotations

import html
import os
from pathlib import Path

from mcp.server.apps import Apps

READER_URI = "ui://raglex/reader.html"
#: Both spellings hosts look for: ``_meta.ui.resourceUri`` (current) and the flat
#: ``ui/resourceUri`` key that ext-apps tells hosts to keep honouring.
TOOL_META = {"ui": {"resourceUri": READER_URI}, "ui/resourceUri": READER_URI}

_FALLBACK = """<!doctype html><html><head><meta charset="utf-8"><title>RagLex reader</title>
</head><body style="font:14px system-ui;padding:12px">
<p>The RagLex reader has not been built on this server (<code>npm run build</code> in
<code>frontend/</code>). The reply above carries the same information as text.</p>
</body></html>"""


def _dist() -> Path | None:
    """Same search as the web app's ``_frontend_dist`` — kept separate so a stdio MCP
    server never has to import the FastAPI application to find one HTML file."""
    candidates = [os.environ.get("RAGLEX_FRONTEND_DIST"), "/app/frontend/dist",
                  str(Path(__file__).resolve().parents[3] / "frontend" / "dist")]
    for c in candidates:
        if c and (Path(c) / "mcp-app" / "reader.html").exists():
            return Path(c)
    return None


def reader_html(web_base: str | None) -> str:
    dist = _dist()
    page = (dist / "mcp-app" / "reader.html").read_text(encoding="utf-8") if dist else _FALLBACK
    # The web reader's address is configuration, not build output: the same image
    # serves different hosts, so it is injected when the page is served.
    meta = (f'<meta name="raglex-web-base" content="{html.escape(web_base, quote=True)}">'
            if web_base else "")
    return page.replace("<!--RAGLEX_WEB_BASE-->", meta)


def extension(web_base: str | None) -> Apps:
    apps = Apps()
    apps.add_html_resource(READER_URI, reader_html(web_base), name="raglex-reader",
                           title="RagLex reader",
                           description="Read a document at a pinpoint, browse who cites it, "
                                       "and page full-text results, inside the chat.",
                           prefers_border=True)
    return apps
