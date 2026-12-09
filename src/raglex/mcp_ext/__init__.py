"""Protocol-level features of the RagLex MCP server, kept out of ``mcp_server``.

``mcp_server`` declares the tools; this package holds what the 2026-07-28 protocol
lets those tools carry beyond a JSON blob:

* ``contract`` — every reply says whether it is complete, and what is missing if not.
  RagLex's characteristic failure is a result that looks whole and is not; the output
  schema makes "I am partial" a required field instead of a prose note.
* ``resources`` — ``raglex://`` documents, provisions and payload-pinned versions, so a
  reply can point at text instead of pasting it, and a quotation can name the exact
  version it came from.
* ``elicit`` — asking the person, through the client, when the server would otherwise
  guess (an ambiguous citation) or act irreversibly (a maintenance op that applies).
* ``apps`` — the interactive reader rendered inside the chat (MCP Apps extension).
* ``tasks`` — long work as pollable, cancellable tasks (``io.modelcontextprotocol/tasks``).
* ``prompts`` — research workflows a client can offer as slash commands.

Deliberately not named ``raglex.mcp``: an import of the SDK from inside this package
would still resolve correctly, but a reader should never have to work that out.
"""
