"""Netherlands legislation adapter — wetten.overheid.nl BWB "toestand" XML.

The NL consolidated corpus (Basiswettenbestand) is native **BWB XML**, not Akoma
Ntoso (AKN is only used for the Omgevingswet under the STOP standard). The
consolidated text for a regulation's in-force version is at
``/{BWBID}/{geldigheidsdatum}/0/xml``; we resolve the current in-force date from
the work's landing page, then parse via the ``bwb`` format. stable_id is the
**BWB-id** (e.g. ``BWBR0040940`` = Uitvoeringswet AVG, the GDPR implementation
act).

Discovery here is a configured BWB-id list (default: the DP instruments). KOOP's
**SRU** service (``x-connection=BWB``, CQL over ``dcterms.identifier`` /
``overheidbwb.rechtsgebied`` / ``dcterms.modified``) is the documented way to
discover by topic or sync deltas — a drop-in for ``discover`` when wanted.
Fragment-level citation into NL law uses the **JuriConnect** standard (cf. the
pinpoint links §1.9 supports).

**Bulk** (``path=``): a whole-corpus KOOP drop can be enumerated offline. It accepts
an extracted XML folder, a single/loose ``.zip``, or — as KOOP now ships it — the
**multi-part 7z** (``BWB_<ts>.7z.001/.002/.003`` beside a ``BWBIDLIST.zip`` index),
which is extracted once to a sibling cache dir (needs the p7zip ``7z`` binary or
``py7zr``) and then read the same way. Every toestand is retained so historical
point-in-time edges resolve; the newest becomes the bare Work node.
"""

from __future__ import annotations

import io
import re
import shutil
import subprocess
from datetime import date, datetime
from pathlib import Path
from typing import Iterator
from xml.etree import ElementTree as ET
import zipfile

from ..core.adapter import BaseAdapter
from ..core.errors import FetchError
from ..core.http import RateLimitedClient
from ..core.models import DocType, ExtractedVia, Record, Stub
from ..core.segmentation import element_text, localname
from ..citations.dutch import law_name_alias
from ..formats import parse

BASE_URL = "https://wetten.overheid.nl"
REPOSITORY_URL = "https://repository.officiele-overheidspublicaties.nl/bwb"
SRU_URL = "https://zoekservice.overheid.nl/sru/Search"  # KOOP SRU (x-connection=BWB)

DEFAULT_IDS = (
    "BWBR0001840",  # Grondwet
    "BWBR0040940",  # Uitvoeringswet AVG (GDPR implementation)
    "BWBR0045754",  # Wet open overheid (Woo) — NL FOI act
)


def _date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def _toestand_attributes(data: bytes) -> dict:
    try:
        _, root = next(ET.iterparse(io.BytesIO(data), events=("start",)))
    except (ET.ParseError, StopIteration):
        return {}
    return root.attrib if localname(root.tag) == "toestand" else {}


def _bulk_identity(data: bytes, name: str = "") -> tuple[str, str] | None:
    """Read the work's own ID. A nested Juriconnect link can name another work."""
    attrs = _toestand_attributes(data)
    bwb = (attrs.get("bwb-id") or "").upper()
    if not bwb:
        # Older exports can identify the work in a metadata header or its filename.
        header = re.search(rb"<meta>\s*<identifier>\s*(BWB[RV]\d{7})\s*</identifier>", data[:8192], re.I)
        filename = re.fullmatch(r"(BWB[RV]\d{7})[_-]\d{4}-\d{2}-\d{2}(?:_\d+)?\.xml",
                                Path(name).name, re.I)
        bwb = (header[1].decode() if header else filename[1] if filename else "").upper()
    if not re.fullmatch(r"BWB[RV]\d{7}", bwb):
        return None
    date = attrs.get("geldigheidsdatum") or attrs.get("inwerkingtreding")
    if not date:
        element = re.search(rb"<geldigheidsdatum>\s*(\d{4}-\d{2}-\d{2})", data[:8192])
        match = re.search(r"\d{4}-\d{2}-\d{2}", name)
        date = element[1].decode() if element else match[0] if match else "0001-01-01"
    return bwb, date


def _path_identity(name: str) -> tuple[str, str] | None:
    """BWB work id + validity date read straight from a bulk member PATH
    (``BWBR0001821/1998-01-01_0/xml/…``) — so a 194k-file corpus is enumerated without
    opening every file. Returns None when the path lacks either, so the caller can fall
    back to reading the member."""
    bwb = re.search(r"\b(BWB[RV]\d{7})\b", name, re.I)
    dm = re.search(r"(\d{4}-\d{2}-\d{2})", name)
    if bwb and dm:
        return (bwb.group(1).upper(), dm.group(1))
    return None


# KOOP also ships the whole Basiswettenbestand as a **multi-part 7z** (the split
# ``BWB_<ts>.7z.001/.002/.003`` volumes beside a ``BWBIDLIST.zip`` index). 7z isn't a
# stdlib format, so it is extracted once to a sibling cache dir and then read with the
# existing zip/xml enumeration.
_SEVENZIP_VOL = re.compile(r"\.7z(?:\.(\d{3,}))?$", re.I)


def _find_7z() -> str | None:
    for exe in ("7z", "7za", "7zz", "7zr"):
        found = shutil.which(exe)
        if found:
            return found
    return None


def _extract_7z(volume001: Path, dest: Path) -> None:
    """Extract a (possibly multi-volume) .7z into ``dest``. Prefers the p7zip binary —
    which joins ``.001/.002/.003`` volumes natively — and falls back to py7zr +
    multivolumefile. Raises with an install hint if neither is available."""
    exe = _find_7z()
    if exe:
        subprocess.run([exe, "x", f"-o{dest}", "-y", str(volume001)],
                       check=True, capture_output=True)
        return
    try:
        import multivolumefile
        import py7zr
    except ImportError as exc:  # pragma: no cover - environment-dependent
        raise RuntimeError(
            "extracting a multi-part .7z needs the p7zip '7z' binary (apt install p7zip-full) "
            "or `pip install py7zr multivolumefile`") from exc
    base = re.sub(r"\.\d{3,}$", "", str(volume001))  # strip the .001 volume suffix
    with multivolumefile.open(base, mode="rb") as vol:  # pragma: no cover
        with py7zr.SevenZipFile(vol, mode="r") as z:
            z.extractall(path=dest)


class NLLegislationAdapter(BaseAdapter):
    source = "nl-legislation"
    min_interval = 0.5
    requires_js = False
    requires_proxy = False

    def __init__(
        self,
        *,
        ids: str | tuple[str, ...] | None = None,
        rechtsgebied: str | None = None,
        all_records: bool = False,
        version_date: str | None = None,
        path: str | None = None,
        use_sru: bool = True,
        client: RateLimitedClient | None = None,
    ) -> None:
        if isinstance(ids, str):
            ids = tuple(i.strip() for i in ids.split(",") if i.strip())
        self.all_records = bool(all_records)
        self.ids = tuple(ids) if ids else (DEFAULT_IDS if not rechtsgebied and not all_records else ())
        # rechtsgebied (e.g. 'staats- en bestuursrecht') enables topic discovery;
        # otherwise a configured BWB-id list. SRU also drives delta sync.
        self.rechtsgebied = rechtsgebied
        self.version_date = version_date
        self.path = Path(path) if path else None
        self.use_sru = use_sru
        self._client = client or RateLimitedClient(self.source, min_interval=self.min_interval)

    # -- SRU discovery (KOOP, x-connection=BWB) ----------------------------
    def _sru_query(self, cql: str, *, start_record: int = 1,
                   max_records: int = 500) -> tuple[list[dict], int | None]:
        params = {
            "operation": "searchRetrieve", "version": "1.2", "x-connection": "BWB",
            "query": cql, "startRecord": start_record, "maximumRecords": max_records,
        }
        try:
            resp = self._client.get(SRU_URL, params=params)
        except FetchError:
            return [], None
        return _parse_sru_page(resp.content)

    def discover(self, since: str | None, *, max_pages: int | None = None) -> Iterator[Stub]:
        if self.path is not None:
            yield from self._discover_bulk()
            return
        # 1) SRU path (topic discovery + delta sync via dcterms.modified).
        if self.use_sru:
            clauses = []
            if self.ids:
                clauses.append("(" + " or ".join(f"dcterms.identifier=={i}" for i in self.ids) + ")")
            if self.rechtsgebied:
                clauses.append(f"overheidbwb.rechtsgebied=={self.rechtsgebied}")
            if since:
                clauses.append(f"dcterms.modified>={since}")  # incremental cursor
            cql = " and ".join(clauses) if clauses else "dcterms.modified>=1900-01-01"
            latest: dict[str, dict] = {}
            start, pages = 1, 0
            while True:
                records, next_record = self._sru_query(cql, start_record=start)
                for rec in records:
                    valid = rec.get("geldigheidsdatum") or ""
                    if self.version_date:
                        if valid and valid != self.version_date:
                            continue
                    elif valid > date.today().isoformat():
                        continue
                    cur = latest.get(rec["identifier"])
                    key = (valid, rec.get("modified") or "")
                    if cur is None or key >= (cur.get("geldigheidsdatum") or "", cur.get("modified") or ""):
                        latest[rec["identifier"]] = rec
                pages += 1
                if not next_record or not records or (max_pages is not None and pages >= max_pages):
                    break
                start = next_record
            if latest:
                for rec in latest.values():
                    valid = self.version_date or rec.get("geldigheidsdatum")
                    sid = f"{rec['identifier']}@{self.version_date}" if self.version_date else rec["identifier"]
                    yield Stub(
                        stable_id=sid,
                        landing_url=f"{BASE_URL}/{rec['identifier']}",
                        title=rec.get("title"),
                        hint_date=_date(rec.get("modified")),  # watermark on modified
                        hints={"geldig": valid, "bwbid": rec["identifier"],
                               "xml_url": rec.get("locatie_toestand")},
                    )
                return
        # 2) Fallback: the configured id list, date resolved at fetch.
        for bwbid in self.ids:
            sid = f"{bwbid}@{self.version_date}" if self.version_date else bwbid
            yield Stub(stable_id=sid, landing_url=f"{BASE_URL}/{bwbid}",
                       hints={"bwbid": bwbid, "geldig": self.version_date})

    def _bulk_root(self) -> Path:
        """The directory to enumerate: ``self.path`` as given, or — when it is (or
        contains) a multi-part ``.7z`` — a sibling cache dir the archive is extracted to
        once (a marker file skips re-extraction on later runs)."""
        root = self.path
        vol001: Path | None = None
        if root.is_file() and _SEVENZIP_VOL.search(root.name):
            vol001 = root
        elif root.is_dir():
            parts = sorted(root.glob("*.7z.001")) or sorted(root.glob("*.7z"))
            vol001 = parts[0] if parts else None
        if vol001 is None:
            return root  # a plain zip/xml folder (or single zip) — enumerate as-is
        base = _SEVENZIP_VOL.sub("", vol001.name)
        dest = vol001.parent / f"{base}_extracted"
        if not (dest / ".extracted_ok").exists():
            dest.mkdir(parents=True, exist_ok=True)
            _extract_7z(vol001, dest)
            (dest / ".extracted_ok").write_text("ok\n")
        return dest

    def _discover_bulk(self) -> Iterator[Stub]:
        """Enumerate every toestand in a KOOP bulk 7z/zip/folder, retaining history.

        The 7z drop lays each toestand out as ``<BWBID>/<date>_0/xml/…`` with the main
        content XML beside a ``manifest.xml`` and image assets — so identity comes from
        the *path* (no reading 194k files) and the toestand is deduped to its single main
        XML (``BWBR….xml`` preferred; ``manifest.xml`` skipped)."""
        root = self._bulk_root()
        # keyed by (bwb, date) → (priority, hints); lower priority wins the toestand
        best: dict[tuple[str, str], tuple[int, dict]] = {}

        def _consider(bwb: str, valid: str, name: str, hints: dict) -> None:
            base = name.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
            if base.lower() == "manifest.xml":
                return                         # the manifest points at the content, isn't it
            stem = base[:-4] if base.lower().endswith(".xml") else base
            prio = (0 if stem.upper() == bwb else 1 if stem.upper().startswith("BWB")
                    else 2)                    # prefer the file named after the work
            key = (bwb, valid)
            if key not in best or prio < best[key][0]:
                best[key] = (prio, {**hints, "bwbid": bwb, "geldig": valid})

        archives = [root] if root.is_file() and root.suffix.lower() == ".zip" else (
            sorted(root.rglob("*.zip")) if root.is_dir() else [])
        for archive in archives:
            # BWBIDLIST.zip is the id index, not toestand XML — skip it whole.
            if archive.name.upper().startswith("BWBIDLIST"):
                continue
            try:
                with zipfile.ZipFile(archive) as zf:
                    for member in zf.namelist():
                        if not member.lower().endswith(".xml"):
                            continue
                        ident = _path_identity(member) or _bulk_identity(zf.read(member), member)
                        if ident:
                            _consider(*ident, member, {"archive": str(archive), "member": member})
            except (OSError, zipfile.BadZipFile):
                continue
        if root.is_dir():
            for xml in root.rglob("*.xml"):
                name = str(xml)
                # path carries BWB id + date in the 7z tree; only fall back to reading
                # the file when the layout doesn't (keeps a 194k-file sweep cheap)
                ident = _path_identity(name)
                if ident is None:
                    try:
                        ident = _bulk_identity(xml.read_bytes(), name)
                    except OSError:
                        continue
                if ident:
                    _consider(*ident, name, {"file": name})

        entries = list(best.values())
        latest: dict[str, str] = {}
        for _prio, hints in entries:
            bwb, valid = hints["bwbid"], hints["geldig"]
            latest[bwb] = max(valid, latest.get(bwb, ""))
        for _prio, hints in entries:
            bwb, valid = hints["bwbid"], hints["geldig"]
            # The latest toestand is the undated Work node; every earlier toestand is
            # separately addressable for time-correct Juriconnect edges.
            sid = bwb if valid == latest[bwb] else f"{bwb}@{valid}"
            yield Stub(stable_id=sid, landing_url=f"{BASE_URL}/{bwb}",
                       hint_date=_date(valid), hints=hints)

    def _resolve_date(self, bwbid: str) -> str | None:
        """Find the current in-force *toestand* date from the work landing page
        (the BWB XML path requires an exact toestand date, not an arbitrary one)."""
        try:
            html = self._client.get(f"{BASE_URL}/{bwbid}").text
        except FetchError:
            return None
        m = re.search(rf"{re.escape(bwbid)}/(\d{{4}}-\d{{2}}-\d{{2}})/0", html)
        return m.group(1) if m else None

    def fetch(self, stub: Stub) -> Record | None:
        bwbid = stub.hints.get("bwbid") or stub.stable_id.split("@", 1)[0]
        if stub.hints.get("archive"):
            try:
                with zipfile.ZipFile(stub.hints["archive"]) as zf:
                    raw = zf.read(stub.hints["member"])
            except (OSError, KeyError, zipfile.BadZipFile):
                return None
        elif stub.hints.get("file"):
            try:
                raw = Path(stub.hints["file"]).read_bytes()
            except OSError:
                return None
        else:
            raw = None
        # prefer the in-force date SRU/bulk metadata already gave us
        date = stub.hints.get("geldig") or self._resolve_date(bwbid)
        if not date:
            return None
        if raw is None:
            try:
                url = stub.hints.get("xml_url") or ""
                # The XML lives on KOOP's public repository. wetten.overheid.nl
                # can answer the equivalent route with a browser challenge (HTTP 200).
                prefix = f"{REPOSITORY_URL}/{bwbid}/{date}_"
                if not url.startswith(prefix):
                    url = f"{BASE_URL}/{bwbid}/{date}/0/xml"
                resp = self._client.get(url)
            except FetchError:
                return None
            raw = resp.content
        actual = _toestand_attributes(raw).get("bwb-id")
        if actual and actual.upper() != bwbid.upper():
            raise FetchError(f"{self.source}: requested {bwbid}, publisher XML identifies {actual}")
        parsed = parse("bwb", raw)
        if not parsed.text:
            return None
        # Unified legislative currency (§CUR): BWB is native point-in-time (Juriconnect g/z
        # dates); the toestand we hold is the in-force version as at ``date``. NL's amend/repeal
        # graph lives in the separate LiDO service (a future enrichment), so force status here is
        # the validity window; the change edges degrade to whatever the citation graph carries.
        from ..leg_currency import Currency
        nl_status = (parsed.metadata or {}).get("status")
        cur = Currency(scheme="nl-wti", native_status=nl_status,
                       point_in_time_capable=True, in_force_from=date).normalized()
        cur_meta = cur.to_meta()
        return Record(
            source=self.source,
            stable_id=stub.stable_id,
            doc_type=DocType.LEGISLATION,
            title=parsed.title or bwbid,
            language="nl",
            source_language="nl",
            landing_url=stub.landing_url,
            raw_bytes=raw,
            raw_ext="xml",
            text=parsed.text,
            segments=parsed.segments,
            relations=parsed.relations,
            extracted_via=ExtractedVia.STRUCTURED,
            extra={k: v for k, v in {
                "format": "bwb", "geldigheidsdatum": date, "bwb_id": bwbid,
                "point_in_time": date if "@" in stub.stable_id else None,
                # A bare Juriconnect pointer means current law and must never be
                # redirected to an historical copy. Dated copies get dated aliases.
                "aliases": ([f"jci1.3:c:{bwbid}&g={date}", f"{bwbid}@{date}"]
                            if "@" in stub.stable_id else
                            [f"jci1.3:c:{bwbid}", law_name_alias(parsed.title or bwbid)]),
                "currency": cur_meta or None,
            }.items() if v},
        )


def _parse_sru_page(xml_bytes: bytes) -> tuple[list[dict], int | None]:
    """Parse a KOOP SRU BWB response into {identifier, title, modified,
    geldigheidsdatum} per record (namespace-agnostic by local-name)."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return [], None
    out: list[dict] = []
    for record in (e for e in root.iter() if localname(e.tag) == "record"):
        fields: dict[str, str] = {}
        for el in record.iter():
            name = localname(el.tag)
            if name == "geldigheidsperiode_startdatum":
                name = "geldigheidsdatum"
            if name in ("identifier", "title", "modified", "geldigheidsdatum", "locatie_toestand"):
                val = " ".join(element_text(el).split())
                if val and name not in fields:
                    fields[name] = val
        ident = fields.get("identifier", "")
        m = re.search(r"BWBR\d+", ident)
        if m:
            fields["identifier"] = m.group(0)
            out.append(fields)
    nxt = next((element_text(e).strip() for e in root.iter()
                if localname(e.tag) == "nextRecordPosition" and element_text(e).strip()), None)
    return out, int(nxt) if nxt and nxt.isdigit() else None


def _parse_sru(xml_bytes: bytes) -> list[dict]:
    """Backward-compatible page parser used by existing callers/tests."""
    return _parse_sru_page(xml_bytes)[0]
