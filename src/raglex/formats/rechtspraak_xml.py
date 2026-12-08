"""Re-use the publisher's XML structure when reparsing held Dutch judgments."""

from .base import ParsedDoc, register


def parse_rechtspraak(data: bytes) -> ParsedDoc:
    from ..adapters.nl_rechtspraak import parse_content

    parsed = parse_content(data)
    return ParsedDoc(text=parsed.text, segments=parsed.segments,
                     relations=parsed.relations, title=parsed.title,
                     decision_date=parsed.decision_date)


register("rechtspraak-xml", parse_rechtspraak)
