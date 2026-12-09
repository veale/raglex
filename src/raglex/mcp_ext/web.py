"""Links from MCP replies into the RagLex web reader.

An MCP reply used to be able to point only at another tool call. A person reading the
answer in a chat had no way to open the judgment at the paragraph being discussed —
they had to find it again by hand. One URL fixes that, and it is cheap: ~20 tokens on a
single-document reply, and NOTHING per row on a listing, because the pattern is stated
once in the server instructions and the model fills in an id when it wants one.

The reader's address is ``#/article/<id>[/section/<pinpoint>]`` (``frontend/src/
links.tsx``). Two details make that work for links built here:

* the id goes in with its slashes RAW. ``viewFromHash`` matches ``article/(.+?)`` lazily
  up to ``/section/`` or the end, so ``ukpga/2018/12`` survives, and the link stays
  readable and short.
* the pinpoint goes in PERCENT-ENCODED, not slugged. The app's own ``slug()`` turns
  "Article 15" into ``article-15``, which ``anchorKey`` cannot parse (it expects a space
  or a dot after the unit word), so a slugged lettered pinpoint opens the document and
  never scrolls. ``viewFromHash`` decodes the whole hash before matching, so
  ``Article%2015`` reaches ``matchSegIndex`` as "Article 15" and resolves exactly as an
  in-app click would.
"""

from __future__ import annotations

from urllib.parse import quote


def base_url() -> str | None:
    from ..web.mcp_oauth import public_base_url
    return public_base_url()


def reader_url(stable_id: str | None, pinpoint: str | int | None = None,
               *, base: str | None = None) -> str | None:
    base = base or base_url()
    if not base or not stable_id:
        return None
    url = f"{base}/#/article/{quote(stable_id, safe='/:')}"
    if pinpoint is not None and str(pinpoint).strip():
        url += "/section/" + quote(str(pinpoint).strip(), safe="")
    return url


def instructions_line(base: str | None = None) -> str:
    """The pattern, stated once, so listings need no per-row URL."""
    base = base or base_url()
    if not base:
        return ""
    return ("\n\nLINKING FOR THE READER: any held document opens in the RagLex web reader "
            f"at {base}/#/article/<id> — <id> is the row's id/stable_id, slashes kept as "
            "they are — and at one provision with /section/<pinpoint> appended, the "
            "pinpoint percent-encoded (Article%2015, %5B42%5D for [42]). Single-document "
            "replies carry the exact link as `web`; offer it when the person may want to "
            "read the passage themselves.")
