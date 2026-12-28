"""European Court of Human Rights adapter — HUDOC (echr.coe.int).

Harvest ECtHR judgments by **either** their ECLI (``ECLI:CE:ECHR:2021:0525JUD005817013``)
**or** their application number (``58170/13``) — the two ways human-rights cases are cited.
The trick that unifies them: the ECHR ECLI *embeds* the application number
(``…JUD005817013`` → app no. 58170/13), so we resolve both through HUDOC's well-supported
``appno`` query, which returns the document ``itemid`` used to fetch the full text.

HUDOC API (no key):
- metadata: ``/app/query/results?query=contentsitename:ECHR AND <field>:"<value>"&select=…``
- full text: ``/app/conversion/docx/html/body?library=ECHR&id=<itemid>`` (HTML)

The stable_id is the ECLI when HUDOC gives one (the canonical, citable key), else a
fallback ``echr/<appno>`` slug. The application number(s) + itemid ride in ``extra``.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import date as _date
from typing import Iterator

from bs4 import BeautifulSoup

from ..core.adapter import BaseAdapter
from ..core.errors import FetchError
from ..core.http import RateLimitedClient
from ..core.case_title import titlecase_case_name
from ..core.models import DocType, ExtractedVia, Record, Stub
from ..core.segmentation import assemble

log = logging.getLogger(__name__)

BASE = "https://hudoc.echr.coe.int"
# Pull the rich HUDOC metadata, not just the bare keys — importance level, the
# conclusion/outcome, the Convention articles engaged, violations found, the respondent
# state, separate opinions, keywords (kpthesaurus), representation, etc. — and keep all
# of it in the document's meta_json (nothing the source gives is discarded).
_META_FIELDS = (
    "itemid", "ecli", "appno", "extractedappno", "docname", "doctype", "doctypebranch",
    "importance", "conclusion", "article", "violation", "nonviolation", "scl",
    "respondent", "separateopinion", "representedby", "issue", "kpthesaurus",
    "judgementdate", "kpdate", "originatingbody", "languageisocode", "rulesofcourt", "isplaceholder",
)
_SELECT = ",".join(_META_FIELDS)

# ECHR ECLI → application number: ECLI:CE:ECHR:YYYY:MMDD{JUD|DEC|…}{7-digit no}{2-digit yr}
_ECLI_APPNO = re.compile(r"ECHR:\d{4}:\d{4}[A-Z]{2,4}(?P<num>\d{5,7})(?P<yr>\d{2})$", re.IGNORECASE)
_APPNO = re.compile(r"^\d{1,5}/\d{2,4}$")
_ITEMID = re.compile(r"^00[0-9]-\d+$")

# the canonical English Court judgment among the many HUDOC docs for one case
# (judgment vs. legal summary "CLIN" vs. resolution "…RES…").
_JUDGMENT_DOCTYPES = {"HEJUD", "HFJUD", "GRANDCHAMBER", "CHAMBER", "COMMITTEE", "DECGRANDCHAMBER"}


def appno_from_ecli(ecli: str) -> str | None:
    """The application number an ECHR ECLI encodes, e.g.
    ``ECLI:CE:ECHR:2021:0525JUD005817013`` → ``58170/13``."""
    m = _ECLI_APPNO.search(ecli or "")
    if not m:
        return None
    return f"{int(m.group('num'))}/{m.group('yr')}"


def _hudoc_query(value_field: str, value: str) -> str:
    from urllib.parse import quote
    q = f'contentsitename:ECHR AND {value_field}:"{value}"'
    return (f"{BASE}/app/query/results?query={quote(q)}"
            f"&select={_SELECT}&sort={quote('kpdate Descending')}&start=0&length=20")


# -- the recency feed (§keep-current) ---------------------------------------
# The Court's own "latest judgments" RSS (``/app/transform/rss?…``) is a *rendering* of
# this same query endpoint, and a lossy one: it carries a title, an RFC-822 date and an
# itemid, but no ECLI — which is precisely the identifier this adapter files judgments
# under. Following the RSS would mean a second HUDOC round trip per case merely to learn
# its stable_id. So take the query the feed is built from and read it as JSON, where
# ecli/appno/kpdate/doctypebranch all arrive in the same response.
_FEED_COLLECTIONS = ("GRANDCHAMBER", "CHAMBER")
# Press releases and the old Commission series are not judgments of the Court.
_FEED_EXCLUDE_DOCTYPES = ("PR", "HFCOMOLD", "HECOMOLD")
_FEED_PAGE = 500
# HUDOC is Elasticsearch underneath and enforces its default max_result_window: any
# ``start`` at or past 10,000 answers 200 OK with an EMPTY result set and
# ``resultcount: 0`` — not an error, just silence. The Chamber + Grand Chamber corpus is
# 71,067 documents, so a backfill that only pages ``start`` would stop dead at 2018 and
# report success. :meth:`_feed_pages` therefore re-anchors the query to a date window
# whenever it approaches the ceiling instead of paging through it.
_MAX_RESULT_WINDOW = 10000


def _feed_query(
    collections: tuple[str, ...], *, before: str | None = None, extra: str | None = None,
) -> str:
    """The Court's recency query: judgments of the Chamber/Grand Chamber, newest first.

    ``before`` bounds the window at the top (``kpdate:[… TO <date>]``), which is how the
    crawl gets past the 10,000-row ceiling. HUDOC accepts a bracketed range but rejects
    ``kpdate>=…``, so both ends are always given.
    """
    parts = ["contentsitename:ECHR"]
    if _FEED_EXCLUDE_DOCTYPES:
        excluded = " OR ".join(f"doctype={d}" for d in _FEED_EXCLUDE_DOCTYPES)
        parts.append(f"(NOT ({excluded}))")
    if collections:
        wanted = " OR ".join(f'(documentcollectionid="{c}")' for c in collections)
        parts.append(f"({wanted})")
    if before:
        parts.append(f"kpdate:[1959-01-01T00:00:00Z TO {before}T00:00:00Z]")
    if extra:
        parts.append(f"({extra})")
    return " AND ".join(parts)


def _feed_url(query: str, start: int, length: int) -> str:
    from urllib.parse import quote
    return (f"{BASE}/app/query/results?query={quote(query)}"
            f"&select={_SELECT}&sort={quote('kpdate Descending')}"
            f"&start={start}&length={length}")


def _hudoc_json(payload: bytes | str) -> dict:
    """Decode HUDOC JSON returned directly or rendered inside a browser ``<pre>``.

    Chromium wraps a top-level JSON response in a tiny HTML document. The fallback used
    for HUDOC's WAF therefore cannot assume that ``page.content()`` is the raw response.
    Treat malformed success bodies as failures, never as an empty register.
    """
    if isinstance(payload, bytes):
        payload = payload.decode("utf-8", errors="replace")
    try:
        data = json.loads(payload)
    except (TypeError, ValueError):
        data = json.loads(BeautifulSoup(payload or "", "html.parser").get_text())
    if not isinstance(data, dict):
        raise ValueError("HUDOC response is not an object")
    return data


def _kpdate(columns: dict) -> str:
    """The ISO date HUDOC sorts and filters on (``2026-07-23T00:00:00`` → ``2026-07-23``).

    Strictly ``kpdate`` and never ``judgementdate``, even though the latter is the date a
    lawyer means: kpdate is HUDOC's *publication* date, it is what the feed is ordered by,
    and a cursor has to be denominated in the same units as the ordering it follows.
    They genuinely differ — Big Brother Watch was decided 25/05/2021 and its supervision
    document published 11/12/2024 — so a cursor kept in judgment dates would let a newly
    published document about an old case slip past unseen. ``decision_date`` on the
    record still comes from ``judgementdate`` (see :meth:`fetch`).
    """
    return str(columns.get("kpdate") or "")[:10]


def _case_key(columns: dict) -> str:
    """What makes two HUDOC rows the SAME case rather than two documents.

    A judgment is published as several documents — the English text, the French text,
    sometimes a translation — each with its own itemid but ONE ECLI. Grouping on that is
    what stops the crawl storing a case twice under two ids, and what lets the French
    rendition serve as the fallback body when the English one will not convert.
    """
    return (str(columns.get("ecli") or "").strip()
            or str(columns.get("appno") or "").split(";")[0].strip()
            or str(columns.get("itemid") or "").strip())


def _rank_judgments(rows: list[dict]) -> list[dict]:
    """HUDOC's result set for one case, best document first: the authoritative English
    Court judgment, then the other renditions of the same case (the French text, a
    translation, a legal summary). The tail matters — see :meth:`ECHRAdapter.fetch`."""
    def score(c: dict) -> tuple:
        name = (c.get("docname") or "").upper()
        return (
            (c.get("doctype") or "").upper() in _JUDGMENT_DOCTYPES,  # a judgment doctype
            name.startswith("CASE OF"),                              # the English judgment
            bool(c.get("ecli")),                                     # has an ECLI
            (c.get("languageisocode") or "") == "ENG",
        )
    cols = [r["columns"] for r in rows if r.get("columns")]
    # An English placeholder has metadata but permanently answers 204 for its body.
    # Prefer the actual French judgment rather than navigating the empty rendition.
    cols = [c for c in cols if str(c.get("isplaceholder", "false")).lower() != "true"
            and not (c.get("docname") or "").upper().startswith(("[", "INFORMATION NOTE"))
            and "LEGAL SUMMARY" not in (c.get("docname") or "").upper()]
    return sorted(cols, key=score, reverse=True)


def _pick_judgment(rows: list[dict], appno: str | None) -> dict | None:
    """Choose the authoritative English Court judgment from HUDOC's result set."""
    ranked = _rank_judgments(rows)
    return ranked[0] if ranked else None


_PARA_NUM = re.compile(r"^(\d{1,4})\s*[.．]\s+")


def _judgment_paragraphs(paras: list[str]) -> dict[int, tuple[int, int]]:
    """Return ``p-index -> (number, marker-end)`` for the principal judgment.

    HUDOC's DOCX converter inconsistently prints the marker as both ``12.`` and
    ``12 .``.  More importantly, judgments quote numbered legislation and append
    separately numbered opinions.  Treating every line-opening number as a Court
    paragraph therefore creates duplicate anchors and makes ``§ 12`` ambiguous.

    The principal reasons are the longest consecutive run beginning at 1 (or, for a
    damaged old conversion, 2).  Off-sequence quoted lists are skipped, while a later
    opinion restarting at 1 competes as a separate, normally much shorter run.  This
    recovers all 536 paragraphs of Big Brother Watch rather than the 484 whose marker
    happened not to contain a space.
    """
    candidates: list[tuple[int, int, int]] = []
    for index, para in enumerate(paras):
        match = _PARA_NUM.match(para)
        if match:
            candidates.append((index, int(match.group(1)), match.end()))
    starts = [i for i, (_, number, _) in enumerate(candidates) if number in (1, 2)]
    best: list[tuple[int, int, int]] = []
    best_score = (0, 0, -10**9)
    for start in starts:
        run: list[tuple[int, int, int]] = []
        expected = candidates[start][1]
        last_candidate_index = start
        for candidate_index, candidate in enumerate(candidates[start:], start):
            if candidate[1] == expected:
                run.append(candidate)
                expected += 1
                last_candidate_index = candidate_index
        skipped = last_candidate_index - start + 1 - len(run)
        score = (len(run), run[-1][1] if run else 0, -skipped)
        if score > best_score:
            best = run
            best_score = score
    return {index: (number, marker_end) for index, number, marker_end in best}


def parse_body_html(html: bytes | str) -> tuple[str | None, list]:
    """ECHR judgment HTML → flat text + structural segments on the **numbered paragraphs**
    (``1.``, ``2.``, …), the citable units the Court pinpoints with ``§``. So "§ 35"
    deep-links to paragraph 35 (like CJEU ``§``/UK ``[n]`` paragraphs). Text before the
    first number is the header; the operative part ("FOR THESE REASONS") trails it."""
    soup = BeautifulSoup(html, "html.parser")
    for s in soup(["script", "style"]):
        s.extract()
    paras = [re.sub(r"\s+", " ", p.get_text(" ", strip=True)).strip()
             for p in (soup.body or soup).find_all(["p", "li"])]
    paras = [p for p in paras if p]
    if not paras:
        return None, []
    numbered = _judgment_paragraphs(paras)
    blocks: list[tuple[str, str, str]] = []
    label, kind, cur = "Header", "section", []
    for index, p in enumerate(paras):
        marker = numbered.get(index)
        if marker:
            if cur:
                blocks.append((label, kind, "\n".join(cur)))
            number, marker_end = marker
            label, kind, cur = str(number), "paragraph", [p[marker_end:].strip() or p]
        elif re.match(r"^FOR\s+THESE\s+REASONS", p, re.IGNORECASE) and len(p) < 80:
            if cur:
                blocks.append((label, kind, "\n".join(cur)))
            label, kind, cur = "Operative part", "section", []
        else:
            cur.append(p)
    if cur:
        blocks.append((label, kind, "\n".join(cur)))
    return assemble(blocks)


class ECHRAdapter(BaseAdapter):
    source = "echr"
    min_interval = 0.5
    requires_js = False
    requires_proxy = False

    def __init__(self, *, ids: str | tuple[str, ...] | None = None,
                 collections: str | tuple[str, ...] | None = None,
                 query: str | None = None,
                 client: RateLimitedClient | None = None, waf_fetcher=None) -> None:
        if isinstance(ids, str):
            ids = tuple(i.strip() for i in ids.split(",") if i.strip())
        self.ids = tuple(ids) if ids else ()
        if isinstance(collections, str):
            collections = tuple(c.strip().upper() for c in collections.split(",") if c.strip())
        self.collections = tuple(collections) if collections else _FEED_COLLECTIONS
        self.query = (query or "").strip() or None
        self._client = client or RateLimitedClient(self.source, min_interval=self.min_interval)
        self._waf_fetcher = waf_fetcher
        # HUDOC currently blocks plain requests from production. Going straight through
        # the already-linked service avoids filing an anti-bot diagnostic on every new
        # scheduler process even though the fallback succeeds. Developer installs with
        # no linked service retain the cheap plain-client-first path.
        self._prefer_waf = bool(os.environ.get("RAGLEX_SCRAPLING_MCP_URL"))

    def _get_json(self, url: str) -> dict:
        """Fetch one HUDOC API response, escalating its WAF to the shared browser.

        HUDOC began returning 403 to the plain client in September 2026. Returning an
        empty list here would advance a watch over a broken source; if both transports
        fail, the original error must propagate so the cursor stays put.
        """
        original_error: FetchError | None = None
        payload: bytes | str | None = None
        if not self._prefer_waf:
            try:
                payload = self._client.get(url).content
            except FetchError as exc:
                if not re.search(r"HTTP\s+(?:403|429|503)\b", str(exc), re.I):
                    raise
                original_error = exc
        if payload is None:
            if self._waf_fetcher is None:
                from ..scraping.fetcher import get_fetcher
                # On production the stealth tier is the linked Scrapling MCP service;
                # unlike a direct local browser it is admitted by HUDOC's current WAF.
                # It retains the bounded local browser fallback for installations that
                # do not configure that service.
                self._waf_fetcher = get_fetcher(
                    "stealth", source=self.source, min_interval=self.min_interval)
            try:
                json_fetch = getattr(self._waf_fetcher, "fetch_json", None)
                if callable(json_fetch):
                    data = json_fetch(url)
                    if not isinstance(data, dict):
                        raise ValueError("HUDOC response is not an object")
                    return data
                page = self._waf_fetcher.fetch(url)
            except Exception as exc:  # noqa: BLE001 — preserve the useful primary failure
                if original_error is not None:
                    raise original_error from exc
                raise FetchError(f"{self.source}: HUDOC stealth fetch failed", transient=True) from exc
            if page.status >= 400 or not page.html:
                if original_error is not None:
                    raise original_error
                raise FetchError(
                    f"{self.source}: HUDOC stealth HTTP {page.status}", transient=True)
            payload = page.html
        try:
            return _hudoc_json(payload)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise FetchError(f"{self.source}: HUDOC returned invalid JSON", transient=True) from exc

    def _lookup(self, ident: str) -> dict | None:
        """Resolve an ECLI / app-number / itemid to a HUDOC judgment's metadata columns."""
        ranked = self._lookup_all(ident)
        return ranked[0] if ranked else None

    def _lookup_all(self, ident: str) -> list[dict]:
        """Every HUDOC document for this identifier, best first (see _rank_judgments)."""
        ident = ident.strip()
        if ident.lower().startswith("echr:"):  # an "echr:<case name>" candidate from the EHRR grammar
            ident = ident[5:].strip()
        appno = None
        if _ITEMID.match(ident):
            field, value = "itemid", ident
        elif (appno := appno_from_ecli(ident) or (ident if _APPNO.match(ident) else None)):
            field, value = "appno", appno
        elif ident.upper().startswith("ECLI:"):
            field, value = "ecli", ident
        else:
            # a case NAME ("Osman v. United Kingdom") — HUDOC has no EHRR-number index, but
            # it does index docname, so we resolve human-rights cases cited only by name/EHRR
            # via a name search. Fuzzier (inferred), but it's the only handle EHRR gives.
            field, value = "docname", re.sub(r"\bv\b\.?", "v.", ident).strip()
        data = self._get_json(_hudoc_query(field, value))
        rows = data.get("results")
        if not isinstance(rows, list):
            raise FetchError(f"{self.source}: HUDOC response omitted results", transient=True)
        ranked = _rank_judgments(rows)
        if ident.upper().startswith("ECLI:"):
            exact = [c for c in ranked if str(c.get("ecli") or "").upper() == ident.upper()]
            if not exact and field != "ecli":
                data = self._get_json(_hudoc_query("ecli", ident))
                rows = data.get("results")
                if not isinstance(rows, list):
                    raise FetchError(f"{self.source}: HUDOC response omitted results", transient=True)
                exact = [c for c in _rank_judgments(rows)
                         if str(c.get("ecli") or "").upper() == ident.upper()]
            return exact
        if not ranked and field == "itemid":
            app = next((r.get("columns", {}).get("appno", "").split(";")[0]
                        for r in rows if r.get("columns", {}).get("appno")), None)
            if app and _APPNO.match(app):
                return self._lookup_all(app)
        return ranked

    def _stub(self, ranked: list[dict]) -> Stub | None:
        """One case's HUDOC documents (best first) → the stub the pipeline fetches."""
        meta = ranked[0] if ranked else None
        if not meta or not meta.get("itemid"):
            return None
        itemid = meta["itemid"]
        ecli = (meta.get("ecli") or "").strip()
        appnos = (meta.get("appno") or "").replace(";", ", ")
        first_app = (meta.get("appno") or "").split(";")[0]
        stable_id = ecli or (f"echr/{first_app}" if first_app else f"echr/{itemid}")
        # keep every non-empty HUDOC field so nothing the source gives is lost
        meta_kept = {k: v for k, v in meta.items() if v not in (None, "", [])}
        day = _kpdate(meta)
        try:
            hint_date = _date.fromisoformat(day) if day else None
        except ValueError:
            hint_date = None
        return Stub(
            stable_id=stable_id,
            title=meta.get("docname"),
            court="echr",
            hint_date=hint_date,
            landing_url=f"{BASE}/?i={itemid}",
            raw_url=f"{BASE}/app/conversion/docx/html/body?library=ECHR&id={itemid}",
            hints={"itemid": itemid, "appno": appnos, "ecli": ecli,
                   # the other HUDOC documents for this same case, in preference
                   # order — the renditions fetch() falls back to (see below)
                   "alt": [{"itemid": c["itemid"],
                            "lang": (c.get("languageisocode") or "").upper(),
                            "docname": c.get("docname")}
                           for c in ranked[1:] if c.get("itemid")],
                   "date": meta.get("judgementdate") or meta.get("kpdate"),
                   "meta": meta_kept},
        )

    def discover(self, since: str | None, *, max_pages: int | None = None) -> Iterator[Stub]:
        """Named ids when given; otherwise the Court's own recency feed.

        Naming ids is a targeted fetch and stays exact. With none, this walks the
        Chamber/Grand Chamber judgment feed newest-first, which is what lets ``echr`` be
        watched rather than only queried — see :func:`_feed_query`.
        """
        if self.ids:
            for ident in self.ids:
                stub = self._stub(self._lookup_all(ident))
                if stub is not None:
                    yield stub
            return
        yield from self._discover_feed(since, max_pages=max_pages)

    def _feed_pages(self, max_pages: int | None) -> Iterator[list[dict]]:
        """Pages of the recency query, newest first, around the 10,000-row ceiling.

        When ``start`` approaches the ceiling the query is re-anchored to end at the
        oldest date already seen and ``start`` resets to zero, so the walk keeps
        descending instead of running into HUDOC's silent empty page. The re-anchored
        window re-serves that whole day; the caller's ``seen`` set absorbs the overlap,
        which is also what stops a day straddling the boundary from being skipped.
        """
        pages = 0
        before: str | None = None
        start = 0
        oldest: str | None = None
        while max_pages is None or pages < max_pages:
            query = _feed_query(self.collections, before=before, extra=self.query)
            data = self._get_json(_feed_url(query, start, _FEED_PAGE))
            rows = data.get("results")
            if not isinstance(rows, list):
                raise FetchError(f"{self.source}: HUDOC feed omitted results", transient=True)
            pages += 1
            if not rows:
                return
            columns = [r["columns"] for r in rows if r.get("columns")]
            yield columns
            page_oldest = min((_kpdate(c) for c in columns if _kpdate(c)), default=None)
            if page_oldest and (oldest is None or page_oldest < oldest):
                oldest = page_oldest
            start += _FEED_PAGE
            if start + _FEED_PAGE > _MAX_RESULT_WINDOW:
                if not oldest or oldest == before:
                    return  # one day alone fills the window; no way to descend further
                before, start = oldest, 0

    def _discover_feed(
        self, since: str | None, *, max_pages: int | None = None,
    ) -> Iterator[Stub]:
        cursor = (since or "")[:10]
        seen: set[str] = set()
        # Renditions of one judgment share a kpdate and therefore arrive together, but a
        # page boundary can split them. Hold each day's rows until the day changes, so a
        # case is grouped from ALL its documents rather than from whichever rendition the
        # page happened to end on.
        day: str | None = None
        pending: dict[str, list[dict]] = {}

        def flush() -> Iterator[Stub]:
            for key, group in pending.items():
                if key in seen:
                    continue
                seen.add(key)
                stub = self._stub(_rank_judgments([{"columns": c} for c in group]))
                if stub is not None:
                    yield stub
            pending.clear()

        for columns in self._feed_pages(max_pages):
            for c in columns:
                this_day = _kpdate(c)
                if this_day != day:
                    yield from flush()
                    day = this_day
                # Newest-first, so the first item at or before the cursor means every
                # remaining item is older still: stop rather than walk the archive.
                if cursor and this_day and this_day < cursor:
                    yield from flush()
                    return
                pending.setdefault(_case_key(c), []).append(c)
        yield from flush()

    def _body(self, itemid: str) -> bytes | None:
        """One HUDOC rendition's HTML, or None if it converts to nothing. HUDOC answers
        204 No Content for an item it holds but cannot render — not an error, just empty.

        Metadata and bodies sit behind the same HUDOC WAF. The metadata path already
        escalated to the linked stealth browser, but fetch() still used the plain client
        for the body, so every otherwise-successful discovery ended in HTTP 403 and the
        source went 36 days without a new judgment. Use the same transport policy here.
        """
        url = f"{BASE}/app/conversion/docx/html/body?library=ECHR&id={itemid}"
        original_error: FetchError | None = None
        if self._prefer_waf and hasattr(self._client, "request"):
            # A browser navigation to HTTP 204 raises ERR_ABORTED, masking a
            # permanently unconvertible rendition as an infrastructure outage.
            # HEAD preserves that explicit status without downloading the body.
            try:
                response = self._client.request("HEAD", url)
                if response.status_code == 204:
                    return None
            except FetchError:
                pass  # the WAF may reject HEAD while admitting the browser
        if not self._prefer_waf:
            try:
                return self._client.get(url).content or None
            except FetchError as exc:
                if not re.search(r"HTTP\s+(?:403|429|503)\b", str(exc), re.I):
                    raise
                original_error = exc
        if self._waf_fetcher is None:
            from ..scraping.fetcher import get_fetcher
            self._waf_fetcher = get_fetcher(
                "stealth", source=self.source, min_interval=self.min_interval)
        try:
            page = self._waf_fetcher.fetch(url)
        except Exception as exc:  # noqa: BLE001 — retain primary transport diagnosis
            if original_error is not None:
                raise original_error from exc
            raise FetchError(f"{self.source}: HUDOC body stealth fetch failed",
                             transient=True) from exc
        if page.status >= 400:
            if original_error is not None:
                raise original_error
            raise FetchError(f"{self.source}: HUDOC body stealth HTTP {page.status}",
                             transient=True)
        if not page.html:
            return None
        return page.html.encode() if isinstance(page.html, str) else bytes(page.html)

    def fetch(self, stub: Stub) -> Record | None:
        try:
            raw = self._body(stub.hints.get("itemid"))
        except FetchError as exc:
            # A transient failure (transport error, 5xx after retries) is NOT an
            # absence — returning None here files a routable reference onto the 90-day
            # harvest-miss list on a blip. Re-raise so the pipeline freezes the cursor
            # and retries; only a genuine 404-class failure counts as "nothing there".
            if exc.transient:
                raise
            return None
        text, segments = parse_body_html(raw) if raw else (None, [])
        lang = str((stub.hints.get("meta") or {}).get("languageisocode") or "ENG").lower()[:2]
        if not text:
            # HUDOC's docx conversion serves 204 No Content for renditions it can't
            # render, and it does so PERMANENTLY — the English text of Singh v. Belgium
            # has never converted, while the French text of the same ECLI converts fine.
            # Retrying the same itemid for ever (it was filed as "transient") harvested
            # nothing; so walk the other documents HUDOC lists for this case and take the
            # first that has a body. A judgment in French is the same judgment.
            for alt in stub.hints.get("alt") or []:
                try:
                    raw = self._body(alt["itemid"])
                except FetchError as exc:
                    if exc.transient:
                        raise
                    continue
                if not raw:
                    continue
                text, segments = parse_body_html(raw)
                if text:
                    lang = (alt.get("lang") or "").lower()[:2] or "en"
                    break
        if not text:
            # Every rendition converted to nothing, and none of them ERRORED — a
            # transient failure re-raises above, so reaching here means HUDOC answered
            # each one affirmatively with 204 No Content. That is absence, not an
            # outage: this module already records that 204 is permanent (it is why the
            # ``alt`` walk exists at all), and 1982 Commission decisions have no full
            # text in HUDOC and never will. Calling it transient made the pipeline
            # freeze the cursor and retry the same unconvertible records on every run
            # for ever — 1,689 warnings in three days, and the same handful of
            # documents blocking the queue each time. Returning None files it as a
            # genuine miss, which is what it is.
            log.info("no convertible rendition for %s (%d tried) — recording as absent",
                     stub.stable_id, 1 + len(stub.hints.get("alt") or []))
            return None
        # HUDOC dates come in two shapes: ``judgementdate`` as "25/05/2021 00:00:00" and
        # ``kpdate`` as ISO. Accept both — reading only the slashed form left every
        # judgment whose judgementdate is absent (HUDOC leaves it empty on some
        # renditions) with no decision_date at all, and an undated judgment drops out of
        # every date filter, every "newest" sort and the retained-EU-law cutoffs.
        date_raw = (stub.hints.get("date") or "")[:10]
        try:
            dec_date = (
                _date.fromisoformat("-".join(reversed(date_raw.split("/"))))
                if "/" in date_raw else
                (_date.fromisoformat(date_raw) if date_raw else None)
            )
        except ValueError:
            dec_date = None
        ecli = stub.hints.get("ecli") or (stub.stable_id if stub.stable_id.startswith("ECLI:") else None)
        itemids = [stub.hints.get("itemid"),
                   *[alt.get("itemid") for alt in (stub.hints.get("alt") or [])]]
        itemid_aliases = [alias for itemid in itemids if itemid
                          for alias in (itemid, f"echr/{itemid}")]
        return Record(
            source=self.source,
            stable_id=stub.stable_id,
            ecli=ecli,
            doc_type=DocType.JUDGMENT,
            # HUDOC ships docname in upper case; the raw form stays in extra["docname"]
            title=titlecase_case_name(stub.title),
            court="echr",
            decision_date=dec_date,
            language=lang,
            source_language=lang,
            landing_url=stub.landing_url,
            raw_bytes=raw,
            raw_ext="html",
            text=text,
            segments=segments,
            extracted_via=ExtractedVia.STRUCTURED,
            extra={**(stub.hints.get("meta") or {}), "itemid": stub.hints.get("itemid"),
                   "appno": stub.hints.get("appno"), "format": "hudoc-html",
                   # PACE committee PDFs link through HUDOC's opaque item IDs. Preserve
                   # every language/rendition ID as an alias of this one ECLI-keyed case.
                   "aliases": itemid_aliases},
        )
