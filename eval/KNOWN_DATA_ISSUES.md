# Known data issues

Data defects that bias benchmark numbers. All of these must be fixed before the Phase 5 v2 dataset is built and before any test-split run.

## 1. The Computer Networks corpus is a table of contents only (blocking)

- **What:** the 14 `PDFChunk` nodes with `domain = 'Computer Networks'` all come from `Kurose_Ross_TOC_8E.pdf`, a 6-page table of contents. Their text is section headings only (e.g. "1.1 What Is the Internet? 1.1.1 A Nuts-and-Bolts Description …"); no chunk explains any concept.
- **Checked:** 2026-12-13, with a read-only Cypher query on the current Aura instance.
- **Impact:**
  - No chunk-based arm (dense_only, bm25_dense_rerank, adaptive_chrag_v2) can retrieve evidence for a Networks question. In the 2026-12-12 smoke run, context_recall on Networks was 0.0 for every arm, and the best cross-encoder score was 0.00017.
  - Macro averages over the 5 domains are pulled down by a corpus defect, not a method defect.
  - Networks answers are effectively ungrounded, which also distorts faithfulness.
  - The TOC chunks have 61 `COVERS_CONCEPT` links, so graph expansion can return headings as "prerequisite evidence".
  - Cross-encoder score distributions on Networks are unrepresentative, which skews theta/tau_abstain tuning.
- **Fix before Phase 5:**
  1. Ingest real chapter text for the 8 Networks concepts, from a source the project may use.
  2. Re-seed only the `net` domain (`scripts/seed_all_curricula.py --domain net`) and recompute the `COVERS_CONCEPT` links.
  3. Then retune theta/tau_abstain on val, because a corpus change invalidates the current thresholds.

## 2. Many in-domain questions have no supporting chunk (affects the Phase 5 dataset)

- **What:** the RAGAS question sets were written without checking that the corpus answers them. In full val tuning (run `tune_adaptive_v2-20261212-185816-b1e5f2f-s42`), 7 of the 20 in-domain val questions got no supporting evidence from either branch: best cross-encoder score ≤ 0.03 and context_recall < 0.5.
  - The 7 questions: `dl:7` (dying ReLU), `dl:8` (bias/variance), `db:6`, `db:7` (WAL), `bio:6`, `net:4`, `net:6`.
- **Not yet verified:** whether the source PDFs truly lack this content, or whether retrieval misses it. Check this by searching the source PDFs.
- **Impact:** adaptive_chrag_v2 correctly abstains on these questions, but that shows up as a 35% in-domain abstention rate. Every arm's in-domain scores are also capped by questions the corpus cannot answer.
- **Fix for Phase 5:** generate or validate every question against the ingested chunks, and record a gold `reference_context_ids` per question. That would also enable id-based retrieval metrics alongside RAGAS.

## Related, smaller

- **`max_pages` is ignored.** `seed_all_curricula.py` reads `spec["max_pages"]` but never uses it; whole PDFs are ingested unless `start_page`/`end_page` are set. The corpus is therefore very unbalanced: QC 300, Bio 95, DL 57, DB 30 and Net 14 chunks. BM25 IDF and dense neighbourhoods are dominated by QC.
- **Most chunks have no concept link.** 323 of 496 chunks have no `COVERS_CONCEPT` edge, so graph expansion relies on concept-vector anchors for them.
- **The OS and API seeders delete every concept.** Running them wipes the 5 curricula, which is why OS/API are currently out-of-corpus (and serve as the OOD set). Rebuilding the data must not run them as they are.
