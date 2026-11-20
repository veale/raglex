# Bibliography clipboard export

The document header offers **Copy BibTeX** for UK cases with recognised court-issued
neutral citations, UK primary and secondary legislation, EU cases and opinions with
case numbers or ECLIs, and EU legislation. Other material has no bibliography button.
The read-only `/api/document-biblatex?id=…` endpoint returns the same entry and warnings.

Entries use biblatex-oscola's `jurisdiction` and `legislation` types and `gb`/`eu`
keywords. Every entry includes a `url`: the stored source landing page when present,
otherwise an official EUR-Lex, legislation.gov.uk or Find Case Law link derived
from its identifier. Consolidations use the original act’s URL. Titles protect capitalisation and escape TeX characters. The EEA relevance
footnote is omitted. UK statutes put the year in `date` rather than repeat it in the
title. UK cases export neutral citations only; database identifiers before 2001 are
excluded. This is not a law-report matching feature.

EU starting pages come from the stored original file: Formex's own
`BIB.INSTANCE/DOCUMENT.REF` and `PAGE.FIRST`, or the EUR-Lex HTML publication header
(including its tabular masthead). OJ issue numbers go in `issue`, not the annual
volume number. Recital and footnote references and annex page numbers must not be
used as the publication reference. Missing publication fields produce a visible
warning and a comment in the copied bibliography; page 1 is never assumed.

From 1 October 2023 OJ publications use individual act identifiers. Where the file
supplies such a reference, export its identifier in `eid` and its literal reference
in `journaltitle`. This deliberately bypasses oscola 1.7's special `OJ` formatter,
which unconditionally prints `issue/pages` and ignores `eid` for legislation. No
issue or page is invented. Formex references from 2024 onward are treated as
individual publications; ambiguous 2023 references require checking.

Sector-0 consolidations cite the held original sector-3 act, with a comment recording
the choice. If the original is absent, export is disabled with an explanation. This
rule does not apply to published consolidated Treaty editions (sector 1).

The exporter reads existing holdings; it does not fetch or repair missing source
metadata. A PDF-only holding without an extracted OJ masthead will therefore need
manual verification. The local corpus can be empty, so regression coverage uses
representative source headers, plus API integration tests. Example exports were also
compiled with LaTeX, Biber and the installed oscola style.

Clipboard citation keys contain ASCII letters and digits only. They use up to three
significant title words in CamelCase followed by the case number (for example,
`EcoleCommissionC1224`), with `Opinion` or `Order` to distinguish companion EU
publications. UK authorities retain their court/year/number; legislation retains its
stable act identifier. Long joined-case lists use the lead docket and a short,
deterministic digest. Existing bibliography entries are not rewritten.
