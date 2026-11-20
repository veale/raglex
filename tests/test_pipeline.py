"""End-to-end pipeline tests with an in-memory fake adapter (no network)."""

from __future__ import annotations

from datetime import date
from typing import Iterator

from raglex.core.adapter import BaseAdapter
from raglex.core.errors import FetchError, RateLimitException
from raglex.core.models import DocType, ExtractedVia, Record, Stub
from raglex.pipeline import Pipeline


class FakeAdapter(BaseAdapter):
    source = "fake"
    min_interval = 0.0

    def __init__(self, records: list[Record], *, rate_limit_after: int | None = None):
        self._records = records
        self._rate_limit_after = rate_limit_after
        self._fetched = 0

    def discover(self, since, *, max_pages=None) -> Iterator[Stub]:
        for rec in self._records:
            if since and rec.decision_date and rec.decision_date.isoformat() <= since:
                continue
            yield Stub(
                stable_id=rec.stable_id,
                title=rec.title,
                court=rec.court,
                hint_date=rec.decision_date,
            )

    def fetch(self, stub: Stub) -> Record | None:
        if self._rate_limit_after is not None and self._fetched >= self._rate_limit_after:
            raise RateLimitException(self.source)
        self._fetched += 1
        return next(r for r in self._records if r.stable_id == stub.stable_id)


def _rec(stable_id, text, court="uksc", d=date(2024, 1, 1), raw=None) -> Record:
    rec = Record(
        source="fake",
        stable_id=stable_id,
        doc_type=DocType.JUDGMENT,
        title=stable_id,
        court=court,
        decision_date=d,
        text=text,
        raw_bytes=raw if raw is not None else text.encode(),
        raw_ext="xml",
        extracted_via=ExtractedVia.STRUCTURED,
    )
    rec.ensure_payload_hash()
    return rec


def test_pipeline_stores_everything_no_topic_gate(catalogue, rawstore):
    # Generic service: no topic filtering — every discovered/fetched document is stored.
    records = [
        _rec("a", "This concerns personal data and the GDPR 2016/679."),
        _rec("b", "A contract dispute about bricks and mortar."),
    ]
    pipe = Pipeline(catalogue, rawstore)
    stats = pipe.run(FakeAdapter(records))

    assert stats.stored == 2
    assert catalogue.get_document("a") is not None
    assert catalogue.get_document("b") is not None


def test_regulator_relevance_gate_keeps_placeholder_but_excludes_noise(catalogue, rawstore):
    legal = _rec("reg/legal", "The decision applies [2024] UKSC 1.")
    noise = _rec("reg/noise", "Quarterly staffing update and office opening hours.")
    for rec in (legal, noise):
        rec.extra["require_recognized_legal_citation"] = True

    stats = Pipeline(catalogue, rawstore).run(FakeAdapter([legal, noise]))

    assert stats.stored == 2
    assert catalogue.get_document("reg/legal")["search_excluded"] == 0
    held_noise = catalogue.get_document("reg/noise")
    assert held_noise is not None
    assert held_noise["search_excluded"] == 1
    assert catalogue.document_meta("reg/noise")["search_exclusion_reason"] == (
        "no_recognized_case_or_legislation"
    )
    assert [r["stable_id"] for r in catalogue.search_documents(query="staffing")] == []


def test_pipeline_content_hash_dedup(catalogue, rawstore):
    rec = _rec("a", "personal data GDPR 2016/679 data protection", d=date(2024, 1, 1))
    pipe = Pipeline(catalogue, rawstore)
    pipe.run(FakeAdapter([rec]))
    # identical bytes, later date so it passes the watermark -> deduped on hash
    dup = _rec("a-copy", "personal data GDPR 2016/679 data protection", d=date(2024, 2, 1))
    stats = pipe.run(FakeAdapter([dup]))
    assert stats.deduped == 1
    assert stats.stored == 0


def test_pipeline_full_text_supersedes_held_metadata_stub(catalogue, rawstore):
    """A primary-key hit with no text is not complete: a later official adapter may
    provide the body under the same citation-compatible id."""
    stub = Record(
        source="bulk-metadata", stable_id="uket/2023/3314122_2020",
        doc_type=DocType.JUDGMENT, title="P Kallay v CGI", raw_bytes=b"<stub/>",
        raw_ext="html", text=None, extracted_via=ExtractedVia.STRUCTURED,
    )
    stub.ensure_payload_hash()
    catalogue.upsert_document(stub)

    full = _rec(
        "uket/2023/3314122_2020",
        "EMPLOYMENT TRIBUNAL full judgment with reasons and findings.",
        court="uket",
        raw=b'{"official":"full text"}',
    )
    stats = Pipeline(catalogue, rawstore).run(FakeAdapter([full]))

    assert stats.stored == 1
    doc = catalogue.get_document(full.stable_id)
    assert doc["has_text"] == 1
    assert doc["source"] == "fake"


def test_pipeline_mints_celex_to_ecli_alias(catalogue, rawstore):
    """Every harvest of an ECLI-keyed doc carrying a CELEX mints the CELEX→ECLI
    alias, so EU case-number citations resolve systematically (rec 3, §5b)."""
    rec = Record(
        source="eu-cellar", stable_id="ECLI:EU:C:2020:559", ecli="ECLI:EU:C:2020:559",
        doc_type=DocType.JUDGMENT, decision_date=date(2024, 1, 1),
        text="personal data GDPR 2016/679", raw_bytes=b"judgment",
        extra={"celex": "62018CJ0311"},
    )
    rec.ensure_payload_hash()
    Pipeline(catalogue, rawstore).run(FakeAdapter([rec]))
    assert catalogue.get_alias("62018cj0311") == "ECLI:EU:C:2020:559"


def test_pipeline_mints_chamberless_alias(catalogue, rawstore):
    """Harvesting ukut/aac/2012/440 mints the chamber-less alias ukut/2012/440, so a
    citation that omits the chamber resolves to it (§5b)."""
    rec = _rec("ukut/aac/2012/440", "personal data GDPR 2016/679", court="ukut")
    Pipeline(catalogue, rawstore).run(FakeAdapter([rec]))
    assert catalogue.get_alias("ukut/2012/440") == "ukut/aac/2012/440"
    # find_document_id resolves the bare form via the alias
    assert catalogue.find_document_id("ukut/2012/440") == "ukut/aac/2012/440"


def test_record_extra_metadata_is_persisted(catalogue, rawstore):
    rec = _rec("ECLI:EU:C:2020:559", "A CJEU judgment.", court="cjeu")
    rec.extra = {"celex": "62018CJ0311", "origin_country": "United Kingdom",
                 "referring_courts": ["Upper Tribunal"]}
    Pipeline(catalogue, rawstore).run(FakeAdapter([rec]))
    meta = catalogue.document_meta("ECLI:EU:C:2020:559")
    assert meta["origin_country"] == "United Kingdom"
    assert meta["referring_courts"] == ["Upper Tribunal"]


def test_meta_json_migration_is_idempotent(catalogue):
    # _migrate() runs on every init; calling again must not error or duplicate
    catalogue._migrate()
    cols = {r["name"] for r in catalogue.conn.execute("PRAGMA table_info(documents)")}
    assert "meta_json" in cols


def test_alias_backfill_mints_canadian_french_neutral_codes(catalogue):
    rec = _rec("fca/2016/93", "Canadian Federal Court of Appeal judgment", court="fca")
    rec.source = "ca-caselaw"
    catalogue.upsert_document(rec)
    rec2 = _rec("scc/2008/9", "Supreme Court of Canada judgment", court="scc")
    rec2.source = "ca-caselaw"
    catalogue.upsert_document(rec2)

    first = catalogue.backfill_alias_from_meta()
    assert first["ca_french_neutral"] == 2
    assert catalogue.get_alias("caf/2016/93") == "fca/2016/93"
    assert catalogue.get_alias("csc/2008/9") == "scc/2008/9"
    # Idempotent: conflicts are not reported as newly minted.
    assert catalogue.backfill_alias_from_meta()["ca_french_neutral"] == 0


def test_pipeline_records_outstanding_effects_queue(catalogue, rawstore):
    rec = _rec("ukpga/2018/12", "Data protection law.", court=None)
    rec.doc_type = DocType.LEGISLATION
    rec.extra = {"unapplied_effects": {"outstanding": 2, "affecting": ["ukpga/2025/8"]}}
    Pipeline(catalogue, rawstore).run(FakeAdapter([rec]))
    rows = catalogue.list_effects_refresh()
    assert [(r["stable_id"], r["outstanding"]) for r in rows] == [("ukpga/2018/12", 2)]
    # a later re-pull with everything incorporated drops it from the queue (the
    # refresh worker uses backfill=True to bypass the watermark, as here)
    rec.extra = {"unapplied_effects": {"outstanding": 0, "affecting": []}}
    # refetch_held: the effects worker re-pulls a HELD doc to re-read its state
    Pipeline(catalogue, rawstore).run(FakeAdapter([rec]), backfill=True, refetch_held=True)
    assert catalogue.list_effects_refresh() == []
    assert catalogue.document_meta("ukpga/2018/12")["unapplied_effects"]["outstanding"] == 0


def test_pipeline_watermark_advances_on_clean_run(catalogue, rawstore):
    rec = _rec("a", "personal data GDPR 2016/679", d=date(2024, 5, 1))
    pipe = Pipeline(catalogue, rawstore)
    pipe.run(FakeAdapter([rec]))
    assert catalogue.get_watermark("fake") == "2024-05-01"


def test_watermark_advances_even_when_every_stub_is_deduped(catalogue, rawstore):
    # A run where everything is already held (e.g. after a bulk import pre-populated the
    # docs) still SAW each stub — the cursor must advance past them, or every later
    # incremental run re-pages the same ever-growing feed window from the stale cursor.
    v1 = _rec("a", "personal data GDPR 2016/679", d=date(2024, 1, 1))
    pipe = Pipeline(catalogue, rawstore)
    pipe.run(HintedAdapter([v1]))
    assert catalogue.get_watermark("fake") == "2024-01-01"

    # re-discover the same held doc with a newer feed date and no content change
    later = _rec("a", "personal data GDPR 2016/679", d=date(2024, 6, 1))
    ad = HintedAdapter([later])
    stats = pipe.run(ad)
    assert stats.deduped == 1 and ad.fetched == []        # deduped BEFORE any fetch
    assert catalogue.get_watermark("fake") == "2024-06-01"  # cursor still moved forward


class SinceCapturingAdapter(BaseAdapter):
    """Records the ``since`` it was asked to discover from — so a test can assert what
    overlap window the pipeline requested."""

    source = "fake"
    min_interval = 0.0

    def __init__(self, records):
        self._records = records
        self.seen_since: str | None = "__unset__"

    def discover(self, since, *, max_pages=None) -> Iterator[Stub]:
        self.seen_since = since
        for rec in self._records:
            yield Stub(stable_id=rec.stable_id, title=rec.title, court=rec.court,
                       hint_date=rec.decision_date,
                       hints={"watermark": rec.decision_date.isoformat()} if rec.decision_date else {})

    def fetch(self, stub):
        return next(r for r in self._records if r.stable_id == stub.stable_id)


def test_incremental_overlap_rolls_since_back(catalogue, rawstore):
    catalogue.set_watermark("fake", "2024-06-10")
    ad = SinceCapturingAdapter([_rec("a", "x", d=date(2024, 6, 20))])
    Pipeline(catalogue, rawstore).run(ad, overlap_days=3)
    # discover() was asked from 3 days BEFORE the stored cursor…
    assert ad.seen_since == "2024-06-07"
    # …but the stored cursor only ever moves FORWARD to the newest item seen.
    assert catalogue.get_watermark("fake") == "2024-06-20"


def test_incremental_overlap_preserves_time_suffix(catalogue, rawstore):
    catalogue.set_watermark("fake", "2024-06-10T14:30:00+00:00")
    ad = SinceCapturingAdapter([])
    Pipeline(catalogue, rawstore).run(ad, overlap_days=2)
    assert ad.seen_since == "2024-06-08T14:30:00+00:00"


def test_incremental_overlap_noop_on_nondate_cursor(catalogue, rawstore):
    catalogue.set_watermark("fake", "act_public_2026_9_en")
    ad = SinceCapturingAdapter([])
    Pipeline(catalogue, rawstore).run(ad, overlap_days=5)
    assert ad.seen_since == "act_public_2026_9_en"  # unchanged: not a date


def test_overlap_skipped_on_backfill(catalogue, rawstore):
    catalogue.set_watermark("fake", "2024-06-10")
    ad = SinceCapturingAdapter([])
    Pipeline(catalogue, rawstore).run(ad, backfill=True, overlap_days=3)
    assert ad.seen_since is None  # backfill ignores the cursor entirely


def test_future_dated_item_clamps_watermark_to_today(catalogue, rawstore):
    from datetime import timedelta
    future = date.today() + timedelta(days=400)
    ad = SinceCapturingAdapter([_rec("a", "x", d=future)])
    Pipeline(catalogue, rawstore).run(ad)
    # the future date must NOT be stored — it would strand every genuinely-new item
    assert catalogue.get_watermark("fake") == date.today().isoformat()


def test_harvest_progress_carries_feed_total_for_a_bar(catalogue, rawstore):
    # a feed that reports its total count (CourtListener's `count`) rides in on the stub as
    # feed_total; the pipeline surfaces it as progress `total` so the Jobs panel can draw a
    # real bar instead of "40/?".
    class TotalAdapter(SinceCapturingAdapter):
        def discover(self, since, *, max_pages=None) -> Iterator[Stub]:
            for rec in self._records:
                yield Stub(stable_id=rec.stable_id, hint_date=rec.decision_date,
                           hints={"feed_total": 100})

    events: list[dict] = []
    ad = TotalAdapter([_rec("a", "x", d=date(2024, 6, 20))])
    Pipeline(catalogue, rawstore).run(ad, on_progress=lambda **p: events.append(p))
    harvest_events = [e for e in events if str(e.get("stage", "")).startswith("harvesting")]
    assert harvest_events and all(e["total"] == 100 for e in harvest_events)
    # and the very first emit sets a "discovering" stage so the panel is never blank
    assert events[0]["stage"].startswith("discovering")


def test_rate_limit_pauses_without_advancing_watermark(catalogue, rawstore):
    records = [
        _rec("a", "personal data GDPR 2016/679", d=date(2024, 5, 1)),
        _rec("b", "personal data GDPR 2016/679", d=date(2024, 6, 1)),
    ]
    pipe = Pipeline(catalogue, rawstore)
    stats = pipe.run(FakeAdapter(records, rate_limit_after=1))
    assert stats.rate_limited is True
    # one stored before the wall; watermark NOT advanced so the run resumes (§5a)
    assert stats.stored == 1
    assert catalogue.get_watermark("fake") is None


class HintedAdapter(BaseAdapter):
    """Adapter whose stubs carry feed hints (full-timestamp watermark, contenthash) —
    the Find Case Law shape."""

    source = "fake"
    min_interval = 0.0

    def __init__(self, records, hints_by_id=None):
        self._records = records
        self._hints = hints_by_id or {}
        self.fetched: list[str] = []

    def discover(self, since, *, max_pages=None) -> Iterator[Stub]:
        for rec in self._records:
            yield Stub(stable_id=rec.stable_id, title=rec.title, court=rec.court,
                       hint_date=rec.decision_date, hints=self._hints.get(rec.stable_id, {}))

    def fetch(self, stub: Stub) -> Record | None:
        self.fetched.append(stub.stable_id)
        return next(r for r in self._records if r.stable_id == stub.stable_id)


def test_watermark_prefers_full_timestamp_hint(catalogue, rawstore):
    rec = _rec("a", "personal data GDPR 2016/679")
    pipe = Pipeline(catalogue, rawstore)
    pipe.run(HintedAdapter([rec], {"a": {"watermark": "2024-01-01T15:30:00+00:00"}}))
    # the cursor keeps the same-day TIME — a date-only cursor loses same-day arrivals
    assert catalogue.get_watermark("fake") == "2024-01-01T15:30:00+00:00"


def test_watermark_key_scopes_the_cursor(catalogue, rawstore):
    rec = _rec("a", "personal data GDPR 2016/679")
    pipe = Pipeline(catalogue, rawstore)
    pipe.run(HintedAdapter([rec]), watermark_key="watch:7:fake")
    # the watch's cursor advanced; the source-wide cursor is untouched
    assert catalogue.get_watermark("watch:7:fake") == "2024-01-01"
    assert catalogue.get_watermark("fake") is None


def test_contenthash_change_refetches_held_document(catalogue, rawstore):
    v1 = _rec("a", "personal data GDPR 2016/679 version one")
    pipe = Pipeline(catalogue, rawstore)
    v1.extra["contenthash"] = "hash-1"
    pipe.run(HintedAdapter([v1], {"a": {"contenthash": "hash-1"}}))

    # same hash → dedup before fetch (no needless download)
    ad = HintedAdapter([v1], {"a": {"contenthash": "hash-1"}})
    stats = pipe.run(ad)
    assert ad.fetched == [] and stats.deduped == 1

    # changed hash → the held copy is a superseded revision → re-fetch + flag refreshed
    v2 = _rec("a", "personal data GDPR 2016/679 version two REVISED")
    v2.extra["contenthash"] = "hash-2"
    ad2 = HintedAdapter([v2], {"a": {"contenthash": "hash-2"}})
    stats2 = pipe.run(ad2)
    assert ad2.fetched == ["a"]
    assert stats2.refreshed_ids == ["a"]
    assert catalogue.document_meta("a")["contenthash"] == "hash-2"


def test_one_malformed_document_does_not_sink_the_run(catalogue, rawstore):
    """A parser blowing up on a corrupt file (e.g. PyMuPDF's "Failed to open stream")
    must not abort the crawl and lose every item after it — it's a transient item error."""
    class _BoomAdapter(FakeAdapter):
        def fetch(self, stub):
            if stub.stable_id == "bad":
                raise RuntimeError("Failed to open stream")
            return super().fetch(stub)

    good1 = _rec("a", "personal data GDPR 2016/679 data protection")
    bad = _rec("bad", "personal data GDPR 2016/679 data protection two")
    good2 = _rec("b", "personal data GDPR 2016/679 data protection three")
    stats = Pipeline(catalogue, rawstore).run(_BoomAdapter([good1, bad, good2]))

    # the run continued past the bad document and stored the ones after it
    assert catalogue.get_document("a") is not None
    assert catalogue.get_document("b") is not None
    assert catalogue.get_document("bad") is None
    assert stats.stored == 2
    # counted as a TRANSIENT item error (unknown cause → retry, never "this doesn't exist")
    assert stats.errors == 1 and stats.errors_transient == 1 and stats.errors_fatal == 0
    # and it says which document blew up, and how
    assert any("bad" in n and "Failed to open stream" in n for n in stats.notes)


def test_a_source_404_is_an_expected_miss_not_an_error(catalogue, rawstore):
    class _MissingAdapter(FakeAdapter):
        def fetch(self, stub):
            raise FetchError("fake: HTTP 404 for https://example.invalid/missing",
                             transient=False, status_code=404)

    stats = Pipeline(catalogue, rawstore).run(_MissingAdapter([_rec("missing", "x")]))
    assert stats.not_found == 1
    assert stats.errors == stats.errors_fatal == stats.errors_transient == 0


class ProvisionalIdAdapter(BaseAdapter):
    """Mimics the NZ courts feed: the discovery stub carries a PROVISIONAL id (from
    the URL); the real id (neutral citation) is only known once fetched."""
    source = "prov"
    min_interval = 0.0

    def __init__(self, url_to_real: dict[str, Record]):
        self._map = url_to_real
        self.fetched: list[str] = []

    def discover(self, since, *, max_pages=None) -> Iterator[Stub]:
        for url in self._map:
            yield Stub(stable_id=f"prov:{url}", landing_url=url, hint_date=date(2024, 1, 1))

    def fetch(self, stub: Stub) -> Record | None:
        self.fetched.append(stub.landing_url)
        return self._map[stub.landing_url]


def test_backfill_skips_already_held_documents(catalogue, rawstore):
    # a "get everything" pass must not re-download the whole corpus every run —
    # already-held items fall through so the never-fetched tail is reachable
    rec = _rec("nzsc/2020/1", "A judgment.")
    ad = FakeAdapter([rec])
    Pipeline(catalogue, rawstore).run(ad, backfill=True)
    assert ad._fetched == 1
    # a clean full backfill records a frontier so the NEXT backfill needn't re-walk
    assert catalogue.get_watermark("backfill:fake")

    # Repeat backfill: resume from the frontier — the whole catalogue is NOT re-discovered
    # (the efficiency fix for "backfill everything" re-walking 76,400 held docs every run).
    ad2 = FakeAdapter([rec])
    stats = Pipeline(catalogue, rawstore).run(ad2, backfill=True)
    assert stats.discovered == 0 and ad2._fetched == 0   # nothing re-walked

    # force_full overrides the frontier: re-walk the whole feed, and held items are still
    # skipped before any fetch (dedup-before-fetch) rather than re-downloaded.
    ad3 = FakeAdapter([rec])
    stats = Pipeline(catalogue, rawstore).run(ad3, backfill=True, force_full=True)
    assert stats.deduped == 1 and ad3._fetched == 0   # held → skipped before fetch


def test_backfill_dedups_provisional_id_stub_by_landing_url(catalogue, rawstore):
    # NZ-style: the stub id can't match the stored neutral-citation id, so the skip
    # falls back to the landing URL — otherwise every backfill re-pulls every PDF
    real = _rec("nzsc/2020/9", "A Supreme Court judgment.")
    real.landing_url = "https://courtsofnz.govt.nz/case-9"
    url_map = {real.landing_url: real}

    ad = ProvisionalIdAdapter(url_map)
    Pipeline(catalogue, rawstore).run(ad, backfill=True)
    assert ad.fetched == [real.landing_url]          # fetched once, keyed by real id
    assert catalogue.get_document("nzsc/2020/9") is not None

    ad2 = ProvisionalIdAdapter(url_map)
    stats = Pipeline(catalogue, rawstore).run(ad2, backfill=True)
    assert ad2.fetched == [] and stats.deduped == 1  # recognised by URL, not re-pulled


def test_explicit_refetch_refreshes_text_and_segments_with_unchanged_raw(catalogue,rawstore,tmp_path):
    from raglex.storage.textstore import TextStore
    from raglex.core.models import Segment
    ts=TextStore(tmp_path/'projection');pipe=Pipeline(catalogue,rawstore,textstore=ts)
    old=_rec('same-bytes','Old extracted text.',raw=b'<judgment/>')
    old.segments=[Segment(label='old',char_start=0,char_end=len(old.text),kind='paragraph')]
    assert pipe.run(FakeAdapter([old]),backfill=True).stored==1
    fresh=_rec('same-bytes','Corrected complete extracted text.',raw=b'<judgment/>')
    fresh.segments=[Segment(label='para 1',char_start=0,char_end=len(fresh.text),kind='paragraph')]
    result=pipe.run(FakeAdapter([fresh]),backfill=True,ignore_watermark=True,refetch_held=True)
    assert result.errors==0 and result.stored==1
    assert ts.get(fresh.payload_hash)==fresh.text
    assert ts.get_segments(fresh.payload_hash)[0].char_end==len(fresh.text)
    assert catalogue.get_document('same-bytes')['version']==1


def test_official_eu_harvest_replaces_bailii_instead_of_deduping_it(catalogue, rawstore, tmp_path):
    from raglex.storage import TextStore
    sid = 'ECLI:EU:C:2025:928'
    secondary = _rec(sid, 'BAILII opinion text')
    secondary.source = 'eu-cellar'
    secondary.landing_url = 'https://www.bailii.org/eu/cases/EUECJ/2025/C42124_O.html'
    secondary.extra = {'imported': 'bailii-parquet', 'search_excluded': True,
                       'search_exclusion_reason': 'unverified_bailii_eu_rendition'}
    catalogue.upsert_document(secondary)
    official = _rec(sid, 'Official EUR-Lex opinion text', raw=b'<official/>')
    official.source = 'eu-cellar'
    official.ecli = sid
    official.doc_type = DocType.OPINION
    official.landing_url = 'https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:62024CC0421'
    official.extra = {'celex': '62024CC0421'}
    class Official(FakeAdapter):
        source = 'eu-cellar'
        def discover(self, since, *, max_pages=None):
            yield Stub(stable_id=sid, landing_url=official.landing_url, hints={'celex': '62024CC0421'})
    adapter = Official([official])
    result = Pipeline(catalogue, rawstore, textstore=TextStore(tmp_path / 'text')).run(adapter, backfill=True)
    assert result.fetched == 1 and result.stored == 1
    assert catalogue.get_document(sid)['doc_type'] == 'opinion'
    assert catalogue.get_document(sid)['landing_url'] == official.landing_url
    assert catalogue.get_document(sid)['search_excluded'] == 0
    repeat = Pipeline(catalogue, rawstore).run(adapter, backfill=True)
    assert repeat.fetched == 0 and repeat.deduped == 1


def test_later_official_eu_record_hides_the_previous_slug_rendition(catalogue, rawstore):
    old = _rec('euecj/2003/c10101', 'BAILII reasons')
    old.source = 'eu-cellar'
    old.landing_url = 'https://www.bailii.org/eu/cases/EUECJ/2003/C10101.html'
    old.extra = {'imported': 'bailii-parquet'}
    catalogue.upsert_document(old)
    catalogue.put_alias('62001cj0101', old.stable_id)
    official = _rec('ECLI:EU:C:2003:596', 'Official reasons', raw=b'<official-lindqvist/>')
    official.source = 'eu-cellar'
    official.ecli = official.stable_id
    official.landing_url = 'https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:62001CJ0101'
    official.extra = {'celex': '62001CJ0101'}
    result = Pipeline(catalogue, rawstore).run(FakeAdapter([official]), backfill=True)
    assert result.stored == 1
    assert catalogue.get_document(old.stable_id)['search_excluded'] == 1
    assert catalogue.get_document(old.stable_id)['payload_hash'] == old.payload_hash
    assert catalogue.document_meta(old.stable_id)['canonical_case_id'] == official.stable_id
