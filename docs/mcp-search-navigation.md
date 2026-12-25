# Exploring large legal searches in MCP

Ask `search_text` for the original wording and scope. A large complete result can return
a shortlist, the relevance-ranking status, and a `result_set_id`. The shortlist
explains why each item appears. A relevance pick, a frequently cited decision, a
recent decision and an example from another court answer different questions.
The citation-count sort uses the counts RagLex holds for the matching documents.

Use `search_text_refine(result_set_id, filters=…)` to filter or sort the same matched
documents. Copy the filter object from a breakdown or a cited authority. Combine
filters across dimensions to narrow further. Multiple values within one list filter
are alternatives. Repeat the filters and sort when using `next_offset`. Use `facet`
and `facet_offset` to see more values when only a few are shown. A large search can
also run as a background MCP task and return the handle on completion.

To apply new wording to a saved set, use
`search_text(query='"Google Classroom"', within=result_set_id)`. The query
checks every document in the original set, including later pages. Filters on a
previous `search_text_refine` call apply to that view only. Repeat any desired
filters on the new query. PostgreSQL checks the saved document identities and
text hashes before applying those filters. If a member was withdrawn or its
indexed text changed, repeat the original search to obtain a fresh handle.
Use `search_text_refine` for metadata-only changes to avoid another text search.

The handle is tied to the caller and lasts up to 15 minutes. The search query and its matching
documents stay fixed for that handle. Citation filters use the currently resolved
graph. The result describes the held and searchable scope. A facet's missing count
identifies matches where the metadata is absent. A recorded HUDOC non-violation is
a distinct publisher field. A missing violation value cannot establish a
non-violation. Multi-value counts can overlap.

## Ten research tasks to test the navigation

These are research prompts and example queries. The facet values offered by an
actual reply depend on its matched documents and their source metadata.

| Research task | Initial query and scope | Useful drilldowns and next reads |
|---|---|---|
| **1. Find Strasbourg privacy cases on interception** | `("secret surveillance" OR interception) AND "private life"`, source `echr` | Compare respondent cohorts with `hudoc_respondent`, then select `hudoc_article=8` and a recorded `hudoc_violation=8` or `hudoc_nonviolation=8`. Use `hudoc_branch` for Grand Chamber or Chamber material where available. Read the actual paragraphs in shortlisted cases. |
| **2. Compare Strasbourg expression decisions across periods** | `("chilling effect" OR "public interest") AND (journalis* OR press)`, source `echr` | Select `hudoc_article=10`, compare date ranges, and inspect differences by respondent and HUDOC branch. Use the source's recorded importance value as its own filter. Citation drilldown can show the cases in a cohort that expressly cite an identified earlier authority. |
| **3. Separate Strasbourg admissibility material from merits judgments** | `("reasonable time" OR "length of proceedings") AND (delay OR proceedings)`, source `echr` | Use `hudoc_type` to distinguish publisher-classified judgments and decisions, then use `hudoc_branch` for admissibility, Commission or other branches. Filter by the recorded article or outcome and keep missing publisher fields visible. Use `lookup` with a case or application reference and retrieve the judgment or decision that contains the quoted passage. |
| **4. Trace a principle through the UK appellate courts** | `("duty of care" OR "assumption of responsibility") AND (negligence OR omission)`, jurisdiction `GB` | Compare UKSC, House of Lords and Court of Appeal cohorts using the source-qualified court filters. Break out by date. Open a strong passage and a frequently cited matching case, then use `citator` to inspect the recorded treatment by later cases. Court and citation counts are separate facts. |
| **5. Find UK public-law review cases that cite a particular authority** | `("anxious scrutiny" OR proportionality) AND (review OR discretion)`, jurisdiction `GB` | Select the relevant courts or tribunals and a recent date range. Resolve the authority with `lookup`, then pass its ID to `cites`. Use a recorded pinpoint from `cited_provisions` to tighten the intersection further, or open the case and check the reasoning directly. |
| **6. Research use of a UK statutory provision across courts** | `("legitimate expectation" OR fairness) AND (consultation OR policy)`, jurisdiction `GB` | Split judgments from legislation or guidance, then narrow judgments by court and date. For a specific Act or section, use `lookup` or `get_provision`, and intersect the matches with resolved citations to its stable ID and stored section label. Use the quotation and its versioned source when relying on wording. |
| **7. Compare EU judgments with Advocate General opinions** | `("legitimate interests" OR "legitimate interest") AND ("personal data" OR processing)`, source `eu-cellar` | Compare `doc_type=judgment` and `doc_type=opinion`, refine by recorded court or Advocate General, and select cases citing the instrument and pinpoint in question. An opinion's linked judgment can be opened where the corpus holds that relationship. |
| **8. Find EU preliminary-reference cases from recorded national courts** | `("effective judicial protection" OR "effective remedy") AND (proportionality OR safeguards)`, source `eu-cellar` | Keep Court of Justice results and inspect `eu_referring_court`. Narrow by the referring court names that appear, by date and by resolved references to a Treaty or Charter provision. A missing referring-court field leaves procedural provenance unknown. |
| **9. Locate EU legislative wording across original and consolidated versions** | `"appropriate technical and organisational measures"`, EU legislation | Use the source and `eu_version` breakdown to separate recognized base-act CELEX records from dated consolidations. Find the instrument with `lookup`, check its lineage through `legislative_status`, and read the appropriate provision using `get_provision`. A result's document date alone cannot establish applicability to a factual date. |
| **10. Trace wording from EU proposals into legislation and case law** | `("automated decision-making" OR "automated individual decision-making") AND (safeguards OR profiling)`, jurisdiction `EU` | Compare preparatory material, legislation, judgments and opinions as separate document types. Use date and source to select a stage. Read provision anchors on individual documents and inspect linked preparatory material where available. Search-result co-occurrence is a lead for a lineage check, with legal relationships supplied by dedicated tools. |

Scope qualifiers, exact and relaxed quotations, Boolean operators, and proximity are
part of the original text query. Changing those requires a fresh search. A handle
supports metadata filters and resolved citation intersections over the original
matches. Rankings, publisher facets and recorded citation edges are evidence for
navigation. They leave doctrinal similarity, factual distinctions and an authority's
treatment to the text and the dedicated reader or citator tools.

## Dutch, German and French courts

| Research task | Initial query and scope | Useful drilldowns and next reads |
|---|---|---|
| **Dutch legitimate-interest cases** | `"gerechtvaardigd belang"`, source `nl-rechtspraak` | Use publisher `legal_area` to separate the recorded areas of law and source-qualified court to compare levels. Filter to a resolved regulation and provision when investigating one legal basis. View recent and frequently cited matches separately. |
| **Dutch administrative proportionality across courts** | `(evenredigheid OR evenredigheidsbeginsel) AND besluit`, source `nl-rechtspraak` | Compare Raad van State and district or appeal court groups as returned, then compare date ranges. Read passages before inferring the standard applied. Where the citator holds formal case relationships, open the connected decision to check the disposition. |
| **Dutch employment decisions over time** | `("ernstig verwijtbaar" OR "billijke vergoeding") AND (ontslag OR arbeidsovereenkomst)`, source `nl-rechtspraak` | Select the recorded area of law, compare the courts or year ranges, and narrow by a resolved statutory reference when available. Open the decision around the quote to distinguish applying a test from describing a submission. |
| **German informational self-determination across branches** | `"informationelle selbstbestimmung"`, jurisdiction `DE` | Compare constitutional, administrative and ordinary court groups. On OpenLegalData results, use recorded `court_branch` and `court_level`. On RII results, use reported senate or panel `formation` and region. Keep source visible when comparing coverage. |
| **German judgments versus orders on proportionality** | `(Verhältnismäßigkeit OR Übermaßverbot) AND Grundrecht*`, jurisdiction `DE` | Use the publisher's `decision_form` values where present, then split by court, date and resolved norm. Decision form describes the publication type, while the reasoning or operative part establishes the result. |
| **German dismissal decisions at successive instances** | `(Kündigungsschutz OR Kündigung) AND Sozialauswahl`, jurisdiction `DE` | Use the labour court names in the court breakdown, source-reported court level where available, and date. Drill into a stored norm pinpoint. A prior instance, if present in the court metadata, can guide a follow-up lookup of that case. |
| **French administrative review and intensity of control** | `("erreur manifeste d’appréciation" OR "contrôle de proportionnalité")`, France | Compare the Conseil d'État open-data and DILA administrative sources. Use recorded `formation` and `outcome`, then compare periods or authorities cited. Open the ratiocination and operative ruling in the selected cases. |
| **French privacy decisions in judicial chambers** | `("vie privée" OR "données personnelles") AND (preuve OR surveillance)`, France | Separate the Cour de cassation, appeal, and first-instance Judilibre sources. Drill into publisher-provided formation, case category, solution, and publication designation where populated. A solution can help select the decision to open, while the opinion establishes why that result followed. |
| **French cassation outcomes around a statutory provision** | `("cause réelle et sérieuse" OR "obligation de sécurité")`, source `fr-judilibre` | Compare recorded solutions such as cassation and rejection within the same formation and date range. Resolve the Code provision with lookup, then intersect with known cited pinpoints where available. Inspect any missing outcome or citation metadata before comparing counts. |
| **Compare national applications of one EU provision** | Start with local-language phrase variants for the concept and scope to the countries being compared | Refine on the resolved EU instrument and its stored pinpoint. Compare results by country, language and court, then read a passage from each cohort. Use the phrase and the graph together because either evidence source may have coverage gaps. |

## Applying the same rules to other holdings

Every source can use the core language, source, jurisdiction, court, document-type
and date breakdowns where those fields are present. The additional facets below
are exposed only where the relevant adapters actually store suitable values.
Use holdings and search coverage to choose the text corpus before interpreting a
small result set.

| Corpus | A useful first split |
|---|---|
| **Austria** | Select the RIS source and court, then use recorded panel, region or document form. When the source carries a Rechtssatz, use its matching judgment or publisher parent link before quoting it as the decision itself. |
| **Belgium** | Select Conseil d'État/Raad van State or Constitutional Court and compare language. The court adapters also provide recorded subject or procedure where available. Look up the same cited authority using its known ID across the language cohorts. |
| **Denmark** | Compare court and publisher document form in Domsdatabasen, then date and recorded citations. |
| **Estonia** | Use lahend.ee court, recorded procedure, category and case form. The held publication selection describes the available cases. |
| **Finland** | Split the Finlex source series and court before comparing dates or cases citing a provision. Precedent and other source series have separate publication routes. |
| **Slovakia** | Use RESS court, stored form and area of law. Locate the lower court from the selected decision where it is recorded. |
| **Sweden** | Compare issuing courts, publisher legal area, publication form and precedential designation where supplied. Use lookup on the case's own name or reference when it is held. |
| **All other sources** | Start with reported court, language, date, source, type and resolved citations. These support drilldown for Irish sibling decisions, New Zealand neutral citations, and other national collections without assigning unsupported formation, outcome or precedential labels. |
