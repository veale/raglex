"""Research workflows as MCP prompts — the client offers them as slash commands.

Each is a short procedure over the tools, written down once because the right order is
not obvious and the wrong one produces a confident, partial answer: citing_documents
before lookup counts the wrong unit; a phrase search without search_coverage reads an
unindexed jurisdiction as silence; a currency answer without legislative_status reads a
consolidation's lag as good law. They do not add capability; they encode the order.
"""

from __future__ import annotations

_COMPLETENESS = ("Every reply carries `complete` and `gaps`. Before stating a count or "
                 "quoting text, read the gaps and say plainly what they mean for the "
                 "answer; never present a reply with complete=false as the whole picture.")
_LINKS = ("When the person may want to read a passage themselves, give the `web` link "
          "from the reply. When quoting, cite the version link (raglex://version/…) "
          "that came with the passage, so the quotation can be checked later.")


def register(mcp) -> None:
    @mcp.prompt(name="good_law", title="Is this authority still good law?",
                description="Currency and treatment of a case or provision, with the "
                            "evidence and its limits.")
    def good_law(citation: str) -> str:
        return f"""Assess whether {citation} can still be relied on.

1. lookup(citation={citation!r}) to resolve it and see what is held.
2. If it is legislation: legislative_status(<stable_id>). Read `status`, `degraded`,
   `up_to_date` and `text_contradicts_metadata` — each changes what "in force" means.
3. citator(<stable_id>): read `treatment_cues` and `subsequent_history_cues`; they are
   verbatim language, not classifications, and absence of an appeal is not evidence that
   the decision stands.
4. citing_documents(<stable_id>, sort="newest") for the most recent engagement; open the
   two or three that look most significant with get_provision at their cited paragraph.

Answer in three parts: what the sources show, what they cannot show, and your view.
{_COMPLETENESS} {_LINKS}"""

    @mcp.prompt(name="provision_case_law", title="How have courts read this provision?",
                description="The case law and decisions that cite one provision, with "
                            "the passages that engage with it.")
    def provision_case_law(instrument: str, provision: str,
                           jurisdiction: str = "") -> str:
        scope = f', jurisdiction="{jurisdiction}"' if jurisdiction else ""
        return f"""Find how {provision} of {instrument} has been interpreted.

1. lookup(citation={instrument!r}, pincite={provision!r}) — quote the provision first.
2. citing_documents(<stable_id>, anchor={provision!r}{scope}) — the documents that
   pinpoint THIS provision. The total is a floor (`is_floor`): courts that cite the
   instrument without a pinpoint cannot appear. Say so.
3. For the strongest citers, get_provision(<citer>, label=<paragraph from the snippet>)
   to read the engagement in full rather than relying on the snippet.
4. search_text for a distinctive phrase from the provision, to catch documents that
   discuss it without citing it in a form the citation extractor recognised.

Group the authorities by the reading they adopt, not by court.
{_COMPLETENESS} {_LINKS}"""

    @mcp.prompt(name="phrase_survey", title="Where is this phrase used?",
                description="A literal phrase across the indexed corpus: who uses it, "
                            "how often, and what they cite when they do.")
    def phrase_survey(phrase: str) -> str:
        return f"""Survey the use of the phrase "{phrase}".

1. search_coverage() first: a jurisdiction that is held but not indexed returns nothing,
   which is not the same as nobody using the phrase.
2. search_text(query='"{phrase}"'). Start at the shortlisted passages and read
   the surrounding reasoning. Passage counts can be lower bounds.
3. When there is a `result_set_id`, use search_text_refine with a breakdown's
   `filters` to compare courts, periods, or documents citing the same authority.
   `commonly_cited` counts recorded citations from the matches. Use citator to
   examine how a particular authority is treated.
4. If `truncated` is true, narrow by jurisdiction or court before quoting any count.

{_COMPLETENESS} {_LINKS}"""

    @mcp.prompt(name="verify_quotation", title="Check a quotation against the source",
                description="Confirm a quotation is verbatim, find where it sits, and "
                            "pin it to the exact version.")
    def verify_quotation(citation: str, quotation: str) -> str:
        return f"""Check whether this quotation from {citation} is accurate:

\"{quotation}\"

1. lookup(citation={citation!r}) to resolve the document.
2. search_within_document(<stable_id>, query=<the quotation, quoted>) — it searches the
   complete served text directly, so a miss there is a real miss, not an index gap.
3. If it does not match exactly, search a distinctive half of it to find the passage,
   then quote the source's actual words and show the differences.
4. Report the paragraph it sits in, the `web` link, and the raglex://version link: the
   version link names the exact text checked, so the result stays checkable after the
   document is re-harvested.

{_COMPLETENESS}"""
