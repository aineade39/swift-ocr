---
name: GR-first on-device catalog
overview: Rebuild the shipped on-device book catalog (ios_en_shelf) so it contains only books with real Goodreads popularity evidence (~60k rows) instead of a 250k-row Open Library subset padded with generic OL works, fixing the measured OCR precision cost of the larger catalog and closing three data-quality gaps found during investigation (non-English gap-fill leakage, duplicate OL work-key splits, no whole-catalog quality gate). Supersedes the prior iterative_gr-ol_matcher_loop plan, carrying forward its still-open items as backlog.
todos:
  - id: stageA
    content: Publish executive brief to docs/BOOK_CATALOG.md; mark old plan superseded
    status: completed
  - id: stageB
    content: Language gate sourced from Goodreads-declared language, applied to every row
    status: completed
  - id: stageC
    content: Match-field dedup over the GR-matched row set (collapse same title/author, different work_key)
    status: completed
  - id: stageD
    content: Flip build_ios_en_from_goodreads.py to GR-first scratch-db construction; drop OL top-up
    status: completed
  - id: stageE
    content: Build tools/catalog/check_catalog_quality.py and wire it as a build-failing gate
    status: completed
  - id: stageF
    content: Rewire --install-ios to ship ios_en_shelf.sqlite instead of ios_en.sqlite
    status: completed
  - id: stageG
    content: Rebuild end-to-end, validate against real data, update docs, promote ios_en_shelf.sqlite
    status: completed
isProject: false
---

# GR-first on-device catalog rebuild

**Status:** New plan, supersedes `.cursor/plans/iterative_gr-ol_matcher_loop_dfcdd41a.plan.md` (that plan's Stages 1/2/2b/2h/2i/2j are done and stay done — this plan does not redo matcher/linkage work, it changes what happens *after* `matched_goodreads.jsonl.gz` is produced). Still-open items from that plan are carried forward as backlog below, not dropped.

## Executive brief

### 1. Purpose

Enhance on-device OCR match results. A photographed book spine gets OCR'd, then matched against the on-device catalog by title/author text — a book that isn't a row in that catalog can never be correctly identified, and every extra irrelevant row is a chance for a false match. Today's catalog (`ios_en_shelf.sqlite`, 250,000 English Open Library works) has already been measured, in prior OCR-match testing against this repo's larger-DB experiments, to trade recall for precision: a bigger candidate pool increases the odds *some* row matches, but proportionally increases false-positive matches too. Most of those 250,000 rows have no independent evidence any real person has ever seen or owned that book.

### 2. How it does this

Replace "OL's 250k most-cited works, boosted by Goodreads signal where available" with "only the ~60,652 books Goodreads' own popularity data (Listopia list appearances + ratings counts) actually vouches for." Open Library stops being the *source* of catalog rows and becomes a read-only *enrichment* lookup (edition count, ISBN, canonical spelling) for the subset of those 60,652 books that already resolved to a real OL work. This caps the candidate pool at ~24% of today's size using only rows with real-world popularity evidence, which is the direct, structural fix for the precision problem already observed — not a new heuristic, a removal of the thing causing it (the non-Goodreads-backed padding rows).

### 3. Constraints the catalog must meet

- No `"goodreads"`/`"gr"` string anywhere in the shipped `.sqlite` (existing rule, `AGENTS.md` / prior plan's 2j-4 — already enforced by tests, must keep holding under the new build path).
- English-only by default (`ios_en_shelf` naming) — the language gate must apply to **every** row, including gap-filled synthetic ones. Today it only checks OL's per-work language column, which gap-filled rows don't have — that's the currently-unfixed leak (found this session: 206 of 1,721 gap-filled rows are declared non-English by Goodreads' own data, 925 more have no language signal at all).
- One row per real-world distinct book. No two rows may share a normalized (title, author) text under different `work_key`s unless they're genuinely different works — found this session: 3,936 such groups across 7,929 work_keys in the current GR-matched population, an Open-Library-inherited data-quality pattern.
- `full.sqlite` stays read-only and unmodified — used only for point lookups keyed by `work_key`, never bulk-copied, never mutated, never needs a rebuild for this pipeline to be correct. This preserves its role as the fixed, unmodified reference corpus for matcher regression testing and the OCR recall/precision experiments already run against it.
- Must not regress matcher *decisions* — `bibliographic_join.py` and Stage 2 eval/acceptance-gate tooling are unchanged. Stage B adds a persisted `language` field on `match_goodreads.py` output; it does not change isbn / title_author / ambiguous / unmatched classification.
- Every shipped row keeps a usable popularity signal (`shelf_score`/`popularityRank`) for on-device ranking when a runtime shortlist cap applies.

### 4. How it's built — data flow

```mermaid
flowchart TD
    subgraph inputs [Read-only inputs]
        GR["matched_goodreads.jsonl.gz (~60,652 rows: isbn / title_author / ambiguous / unmatched, shelf_score, fallback fields)"]
        BSA["book_show_api.jsonl (declared language per GR book_id)"]
        FullDB["full.sqlite (35.6M OL works -- untouched, point-lookup only)"]
    end

    GR --> LangGate["Language gate: keep rows whose GR-declared language is English (BSA join); replaces OL-column-only gate"]
    BSA --> LangGate
    LangGate --> Dedup["Match-field dedup: collapse same normalized (title, author) resolving to >1 work_key, keep best-ranked"]
    Dedup --> Split{"Has real work_key? (isbn / title_author / fallback-attached >= score floor)"}
    Split -->|yes| Enrich["Point-lookup enrichment by work_key: editionCount, ISBN, canonical title/author"]
    FullDB --> Enrich
    Split -->|no, but popular enough| GapFill["Gap-fill: synthetic row, gapfill: workKey prefix"]
    Enrich --> Scratch["Scratch catalog db (hardcoded BookCatalog schema -- no full.sqlite data copy)"]
    GapFill --> Scratch
    Scratch --> Rerank["rerank_popularity: blend OL edition-count rank with shelf_score"]
    Rerank --> CatalogBuild["catalog-build --subset-from scratch --output ios_en_shelf.sqlite"]
    CatalogBuild --> QualityGate["check_catalog_quality.py on shipped file: no split work-keys, no empty title/author, no source-name leak"]
    QualityGate --> Install["--install-ios copies ios_en_shelf.sqlite into book-id-ios Resources (this plan rewires this from ios_en)"]
```

Brief explanation of each manipulation:
- **Language gate** moves from "OL's per-work language column, so gap-filled rows are unchecked" to "Goodreads' own declared language, joined by `book_id`, checked for every row regardless of match method." Closes the leak structurally, not with a bolt-on filter.
- **Match-field dedup** is new and runs only over the ~52,509 real-work-matched rows (not all 35.6M `full.sqlite` rows) — cheap, and independent of whether `full.sqlite` itself ever gets the equivalent fix upstream.
- **Enrichment** is a point `SELECT ... WHERE workKey = ?` per matched row, not a bulk copy — this is what lets `full.sqlite` stay untouched.
- **Scratch db** is an empty BookCatalog-shaped file (hardcoded schema + recorded `grdb_migrations`; not a `full.sqlite .schema` dump), then populated only with the gated/deduped/enriched/gap-filled GR rows — avoids copying `full.sqlite`'s full ~21.7GB payload for a ~55-60k-row output, a build-speed win alongside the correctness fix.
- **Quality gate** (`check_catalog_quality.py`) runs on the shipped sqlite after `catalog-build`. Asserts no split work-keys, no empty title/author, no `"goodreads"` leak. Language-column check no-ops on shipped output; Stage B is the language assertion.

### 5. Current state — reused vs. modified

**Reused unchanged:**
- `tools/catalog/bibliographic_join.py` and matcher *decisions* in `match_goodreads.py`.
- `full.sqlite` — untouched, read-only.
- `tools/catalog/eval_canaries.py`, `acceptance_gate.py`, `eval_popularity_ranking.py` — matcher-side eval tooling, unaffected.
- `attach_fallback_matches`, `gap_fill_unmatched`'s collision guards, `default_work_key`, `normalize_for_search` — reused, re-sequenced into the new flow.
- `Sources/catalog-build/CatalogOLBuild.swift`'s `buildFromSubset` and the `books`/`book_isbns`/`books_fts` schema — reused unchanged; the new scratch db just has fewer, different-sourced rows.
- `tools/build_book_catalog.py`'s `ios_en` profile (plain OL, no Goodreads signal) — kept as-is, retained as a comparison baseline for future OCR precision/recall testing (per explicit decision this session).

**Modified/replaced:**
- `match_goodreads.py` output schema (Stage B): persist `language` from `book_show_api.jsonl`. Match classification is unchanged.
- `build_ios_en_from_goodreads.py`'s `run()`: Stage B filters GR rows by declared language. Stage D replaces `copy_to_scratch(full_db, ...)` + OL-column `prune_to_languages` with GR-first population (dedup, point-lookup enrichment, schema-only scratch creation) and removes the `max_works`-driven top-up with non-GR OL rows.
- `build_book_catalog.py`'s `--install-ios` step: currently only tracks/copies the `ios_en` profile output; rewire so it installs the GR-first `ios_en_shelf.sqlite` instead (per explicit decision this session), while the `ios_en` profile itself keeps building as before.
- `docs/BOOK_CATALOG.md`: new top-level section carrying this executive brief plus the stage-by-stage record, same convention as the prior plan's 2b/2h/2i/2j sections.

### 6. Final state

`ios_en_shelf.sqlite` contains one row per Goodreads-evidenced book (~55-60k rows after language-gating and dedup, down from 250,000), each either backed by a real OL work (enriched with editionCount/ISBN/canonical spelling) or a clean gap-fill placeholder — every row correctly language-gated regardless of source, no duplicate work-key splits for the same normalized title/author, and a generic quality gate that fails the build loudly if either property regresses. `full.sqlite` remains the untouched OL reference corpus, still usable for matcher regression testing exactly as today. The plain `ios_en` profile keeps building unchanged as a baseline. This becomes the file installed into `book-id-ios`'s bundled Resources.

## Plan step: publish the brief

Add the executive brief above (sections 1-6, including the mermaid diagram) as a new top-level section in `docs/BOOK_CATALOG.md`, following the same pattern used for the prior plan's 2b/2h/2i/2j write-ups. Add a one-line "superseded by" pointer at the top of `.cursor/plans/iterative_gr-ol_matcher_loop_dfcdd41a.plan.md`.

## Detailed stages

**Stage A — Publish the brief and supersede the old plan** (docs only)
Add the section to `docs/BOOK_CATALOG.md`; add the superseded-by note to the old plan file.

**Stage B — Language gate sourced from Goodreads, not OL**
In `match_goodreads.py`, join `book_show_api.jsonl`'s declared `language` field onto every output row in `matched_goodreads.jsonl.gz` (new persisted field). In `build_ios_en_from_goodreads.py`, replace the OL-column-only language check with a GR-declared-language filter applied to every row, matched or gap-filled. Decide and document the rule for the ~20% of rows with no declared language (exclude by default, matching the existing "unknown = excluded" convention in `prune_to_languages`, unless evidence suggests otherwise). Unit tests for the join and the filter.

**Stage C — Match-field dedup on the GR-derived row set**
New function collapsing groups of real-work-matched rows sharing a normalized (title, author) across multiple `work_key`s, keeping the best-ranked (by `editionCount`, tie-broken by `ratings_count`) — mirrors `CatalogOLBuild.buildFromIntermediate`'s `seenMatchFieldKeys` rule but implemented in Python over the ~52k-row GR-matched set, not the 35.6M-row OL universe. Unit tests; a new canary/count exposed in the build's returned metrics.

**Stage D — Flip `build_ios_en_from_goodreads.py` to GR-first construction**
Replace `copy_to_scratch` (full-file copy) with a schema-only scratch db (dump `full.sqlite`'s schema, no data). Populate it by iterating the (language-gated, deduped) GR rows: point-lookup enrichment from `full.sqlite` by `work_key` for real matches; existing gap-fill path for the rest. Remove the `max_works`-driven OL top-up (set `max_works` as a generous safety ceiling above the GR population size, not a driver of extra rows). Re-sequence `attach_fallback_matches` / `gap_fill_unmatched` / `rerank_popularity` against the new population. Rewrite the substantial parts of `test_build_ios_en_from_goodreads.py` that assume the old copy-then-prune shape.

**Stage E — Whole-catalog quality gate**
New `tools/catalog/check_catalog_quality.py`: given any built `.sqlite` (`full`, `ios_en`, or `ios_en_shelf`) and its allowed-language set, assert (a) no two rows share a normalized (title, author) under different `work_key`s, (b) every row's language is in the allowed set (for profiles that declare one), (c) no empty/junk title or author, (d) no data-source-name leakage (fold in the existing `TestNoDataSourceLeakInShipped` check as a reusable assertion). Wire it as the last step of `build_ios_en_from_goodreads.py`'s `run()`, raising (failing the build) rather than logging on violation.

**Stage F — Rewire `--install-ios`**
Update `build_book_catalog.py` so `--install-ios` copies `ios_en_shelf.sqlite` (not `ios_en.sqlite`) into `book-id-ios`'s bundled Resources, per this session's explicit decision. Keep the `ios_en` profile building as today (comparison baseline), just not installed.

**Stage G — Rebuild, validate, promote**
Run the full new pipeline against real data. Report before/after: row count (250,000 to ~55-60k), language-gate rejections, dedup collapses, quality-gate pass. Confirm `full.sqlite` was not modified (checksum/mtime). Run the existing matcher-side eval suite (`eval_canaries.py`, `acceptance_gate.py`) to confirm no regression there (expected: unaffected, since the matcher wasn't touched). Update `docs/BOOK_CATALOG.md`'s stage record with measured results. Promote `ios_en_shelf.sqlite`.

## Carried-forward backlog (from the superseded plan, still open, not scheduled in this plan's stages)

Matcher/linkage-side items, orthogonal to this catalog-build pivot — tracked here so superseding the old plan doesn't drop them:

- **2j-2** — relax `names_compatible` for the 1,325-row `unmatched` bucket blocked purely on author-name format (112 of those have a 95-100 title score) — deferred pending its own guardrail design.
- **List_show scraper truncation bug** (found this session) — `_zip_list_show_record`'s shortest-array truncation silently drops scraped books; 7,191 GR book_ids referenced in the raw scrape are never recovered by any source. Needs a scrape-harness fix or a targeted re-fetch, not a matcher change.
- **1,588 `incomplete_record`-only books** with no title anywhere in the scrape — can't become a named catalog row without a title.
- **Native-script/romanized author names** (Murakami, Bulgakov, Murata) — a transliteration/retrieval problem, not a normalization tweak.
- **"And"/"or"-introduced GR subtitles** — 2h's fix only covers colon-introduced subtitles.
- **Asymmetric numeric-mismatch guard** — one side has a volume number, the other doesn't.
- **Translation-linkage gaps** — untranslated foreign GR titles vs. OL's translated entry.
- **`suspicious_duplicate_targets` population-size normalization.**
- **Phase 4** — bounded multi-agent tuning loop over the linkage matcher.
- **Phase 5** — runtime match-time assist (Query Reformulator / Candidate Reranker) for the residual unmatched/ambiguous set.
- **2g human confirm/override pass** on `matcher_residual_labels.yaml` — human task, not code.

## Guardrails carried forward

The prior plan's precision-favoring asymmetry still applies here even though the matcher itself isn't touched: a false merge (two different books collapsed onto one catalog row) is worse than a miss. Stage C's dedup and Stage E's quality gate must keep resolving collisions by "keep the better-evidenced row, drop the other" — never by merging conflicting metadata onto one row.
