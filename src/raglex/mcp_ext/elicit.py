"""Asking the person instead of guessing — elicitation over the 2026 MRTR flow.

Two places where RagLex used to choose for the caller, or act without asking:

* **An ambiguous citation.** A US reporter citation can match several real cases.
  RagLex rightly refuses to pick one (attaching citing edges to the wrong authority is
  worse than not attaching them), but it then handed the choice to the MODEL, which
  has no better idea than the server which case the person meant. The person usually
  does.
* **A maintenance op that applies.** ``apply=True`` merges documents, deletes probe
  rows, rewrites settings. An agent that has decided to do it is exactly the party
  least able to notice it should not.

The mechanism is the 2026-07-28 multi round-trip request: the tool returns an
``InputRequiredResult`` carrying an ``elicitation/create`` form; the client shows it,
then retries the SAME call with the answer in ``inputResponses``. The server holds
no session between the rounds — anything it needs to remember travels in
``requestState``, which the SDK seals (AES-GCM, bound to this request and audience),
so a client cannot forge a "the person already confirmed" state.

A client that cannot elicit gets exactly today's behaviour: the candidates in the
reply, the op run as asked. Elicitation only ever adds a question; it never removes a
path that worked.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

from mcp.types import ElicitRequest, ElicitRequestFormParams, InputRequiredResult
from mcp.types.version import MODERN_PROTOCOL_VERSIONS

CHOOSE_AUTHORITY = "raglex-choose-authority"
CONFIRM_MAINTENANCE = "raglex-confirm-maintenance"

#: Maintenance ops that change or delete existing corpus state whatever their arguments.
#: Ops with an ``apply`` flag (the ``merge_*`` folds among them) are confirmed only when
#: it is set — their dry run is the safe way to see what they would do, and asking
#: before a dry run would train people to click through the question.
#: Every name must be a real op: a misspelt one is never asked about, and nothing says
#: so. ``tests/test_mcp_features.py`` checks them against the live registry.
ALWAYS_CONFIRM = frozenset({
    "repair_probe", "set_settings", "cancel_job", "correct_citation", "set_freetext_scope",
    "delete_alias", "delete_manual_link", "delete_provision_mapping", "delete_watch",
})


def can_elicit(ctx: Any) -> bool:
    """Only a 2026-07-28 client that declared elicitation can be asked.

    A legacy-handshake client over this server's stateless HTTP has no back-channel for
    a server-to-client request, and an MRTR result is not part of its protocol."""
    if ctx is None:
        return False
    try:
        if ctx.protocol_version not in MODERN_PROTOCOL_VERSIONS:
            return False
        caps = ctx.client_capabilities
    except (AttributeError, LookupError, RuntimeError):
        return False
    return bool(caps is not None and getattr(caps, "elicitation", None) is not None)


def answer(ctx: Any, key: str) -> tuple[str, dict] | None:
    """(action, content) for the response to ``key``, or None on the first round."""
    responses = getattr(ctx, "input_responses", None) or {}
    resp = responses.get(key)
    if resp is None:
        return None
    action = getattr(resp, "action", None) or (resp.get("action") if isinstance(resp, dict) else None)
    content = getattr(resp, "content", None) if not isinstance(resp, dict) else resp.get("content")
    return str(action or "cancel"), dict(content or {})


def state(ctx: Any) -> dict:
    raw = getattr(ctx, "request_state", None)
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return {}


def ask(key: str, message: str, schema: dict, remember: dict) -> InputRequiredResult:
    return InputRequiredResult(
        input_requests={key: ElicitRequest(params=ElicitRequestFormParams(
            message=message, requested_schema=schema))},
        request_state=json.dumps(remember, separators=(",", ":")))


# -- an ambiguous citation ------------------------------------------------------------
def choose_authority(citation: str, candidates: list[dict]) -> InputRequiredResult:
    options = [str(c.get("cluster_id") or c.get("stable_id") or i)
               for i, c in enumerate(candidates)]
    names = [" · ".join([str(c.get("title") or opt),
                        *(str(c[field]) for field in
                          ("court", "decision_date", "docket_number", "precedential_status") if c.get(field)),
                        f"CourtListener {c['cluster_id']}" if c.get("cluster_id") else opt])
             for c, opt in zip(candidates, options)]
    schema = {
        "type": "object",
        "properties": {"authority": {
            "type": "string", "title": "Which case?",
            # titled enum (oneOf const/title) is the form clients render as a labelled
            # picker; a bare enum would show the person CourtListener cluster numbers
            "oneOf": [{"const": o, "title": n} for o, n in zip(options, names)],
        }},
        "required": ["authority"],
    }
    return ask(CHOOSE_AUTHORITY,
               f"“{citation}” matches {len(candidates)} different cases. Which one do "
               "you mean?", schema, {"citation": citation, "options": options})


def apply_choice(result: dict, ctx: Any) -> dict:
    """Narrow an ambiguous lookup reply to the case the person chose."""
    got = answer(ctx, CHOOSE_AUTHORITY)
    if got is None:
        return result
    action, content = got
    if action != "accept":
        result["note"] = ("The person declined to choose between the candidates; "
                          "ask them which case they mean before relying on any of them.")
        return result
    pick = str(content.get("authority") or "")
    chosen = [c for c in result.get("candidates") or []
              if str(c.get("cluster_id") or c.get("stable_id")) == pick]
    if chosen:
        result["candidates"] = chosen
        result["chosen_by_person"] = chosen[0]
        result["note"] = (f"Call lookup with stable_id {chosen[0]['stable_id']} as the citation."
                          if chosen[0].get("stable_id") else
                          f"The person chose {chosen[0].get('title') or pick}. Read it at its URL.")
    return result


# -- a maintenance op that changes the corpus --------------------------------------------
def needs_confirmation(op: str, args: dict) -> bool:
    return op in ALWAYS_CONFIRM or bool(args.get("apply"))


def _fingerprint(op: str, args: dict) -> str:
    """Binds a confirmation to the exact call. A confirmation for a dry-run-sized request
    must not authorise a different op, or the same op with wider arguments, on retry."""
    raw = json.dumps([op, args], sort_keys=True, default=str).encode()
    return hashlib.sha256(raw).hexdigest()


def confirm_maintenance(op: str, args: dict, summary: str) -> InputRequiredResult:
    shown = json.dumps(args, sort_keys=True, default=str)
    if len(shown) > 400:
        shown = shown[:400] + "…"
    schema = {"type": "object",
              "properties": {"confirm": {"type": "boolean", "title": "Run it",
                                         "description": "Changes the corpus."}},
              "required": ["confirm"]}
    return ask(CONFIRM_MAINTENANCE,
               f"Run maintenance op {op!r} with {shown}? {summary}".strip(),
               schema, {"op": op, "fp": _fingerprint(op, args)})


def maintenance_verdict(ctx: Any, op: str, args: dict) -> str | None:
    """None to proceed; otherwise why not. Only meaningful on the retry round."""
    got = answer(ctx, CONFIRM_MAINTENANCE)
    if got is None:
        return "not confirmed"
    action, content = got
    remembered = state(ctx)
    if remembered.get("fp") != _fingerprint(op, args):
        return "the confirmation was given for a different call"
    if action != "accept" or content.get("confirm") is not True:
        return "the person declined"
    return None


# -- sealing ------------------------------------------------------------------------------
def request_state_security(secret: bytes | None):
    """A stable key for ``requestState`` when the server has a signing secret.

    The SDK's default key lives in process memory, so a redeploy between the question
    and the answer would turn every pending confirmation into an unreadable state. The
    key is DERIVED, not the OAuth secret itself: one secret, two purposes, two keys."""
    from mcp.server.request_state import RequestStateSecurity
    if not secret:
        return None
    key = hmac.new(secret, b"raglex/mcp/request-state/v1", hashlib.sha256).digest()
    return RequestStateSecurity(keys=[key], audience="raglex")
