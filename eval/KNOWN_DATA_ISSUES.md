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

### Phase 5 findings (2026-12-14; Aura checked read-only in `aura_snapshot-20261214-141419-648373b-s42`)

- **Why it happened.** `scripts/seed_all_curricula.py` points `net` at `Kurose_Ross_TOC_8E.pdf`, the only Networks file in the project. No Networks textbook was ever available locally.
- **Seeder defects that block a clean re-ingest:**
  - **Stale chunks.** `doc_id = pdf-<key>-<sha[:10]>`, and chunks are MERGEd and never deleted, so re-seeding with a new PDF would *add* chunks next to the TOC.
  - **`max_pages` ignored** (see below).
  - **Linking post-filter.** `COVERS_CONCEPT` linking takes the global vector top-8 and then filters by domain.
    - A dry run of the TOC with within-domain linking plans 64 links; Aura holds 61 (net-reliable-transfer has 5, every other net concept 8).
    - The difference is the post-filter dropping net chunks when other domains fill the top 8.
  - **0.35 floor (confirmed, never binding).** The link floor is applied to Neo4j's vector-index score, which is (1 + cos) / 2.
    - Evidence: `vector.similarity.cosine` gives 1.0 / 0.5 / 0.0 for same / orthogonal / opposite vectors. Index scores match (1 + cos)/2 to 3.9e-8 (vs. 0.188 max error for raw cos).
    - So 0.35 means cos ≥ -0.3. The lowest link score in Aura is 0.615 (cos 0.23), so the floor never removed a link: links are purely top-8 per concept.
    - `tools.Q_TOP_PDF_CHUNK`'s `score > 0.6` means cos > 0.2.
    - The Phase 5 ingest keeps 0.35 on the same scale for comparability; tightening it is a separate, dev-tuned decision.
- **Offline coverage of the TOC.** Run `net_coverage-20261214-140322-648373b-s42` used 34 Networks dev questions (router train+val plus RAGAS val; no test item).
  - 2/34 (5.9%) reach the Phase 1 `tau_abstain` (0.352).
  - The median best cross-encoder score is 0.0006.
- **Fix in progress (Phase 5).**
  - The new `scripts/ingest_domain_corpus.py` provides:
    - a manifest (`data/corpus_manifest.json`) with sha256 and license;
    - dry-run by default;
    - `--apply` only for an `approved` entry, with every source file and the license file pinned and verified, 384-d embeddings, and a live 384-d cosine `pdf_chunk_embedding` index;
    - a domain-scoped delete and re-link in one transaction. It refuses before deleting if the corpus carries any relationship other than in-domain `HAS_CHUNK`/`COVERS_CONCEPT`, and rolls back if anything outside the target corpus changes: other domains' chunk counts, content and embedding hashes, documents and links; node counts by label and domain; relationship counts by type. It also rolls back if this domain's concepts or edges change, or its new corpus is not exactly as planned;
    - `summary.json` written on failure too, with the stage and rollback outcome.
  - The source is Peterson & Davie, *Computer Networks: A Systems Approach* (CC BY 4.0), pinned to commit `ed40b37e`. 10 `.rst` files are in `data/sources/net_systems_approach/`. Sections were chosen a priori from the concept specs, before any coverage run.
- **P&D dry runs, not applied to Aura.** Coverage was measured on the same 34 dev questions; no test item was used.
  - **A-priori selection** (`corpus_ingest-20261214-142716-648373b-s42`): 345 chunks, 64 links, 8 per concept.
  - **Plus `foundation/performance.rst` (dev-informed addition)** (`corpus_ingest-20261214-144002-648373b-s42`, `corpus_version` `pd-sa-v2`): 376 chunks, 64 links.
    - The links are identical to the a-priori run: no concept covers performance, so the 31 new chunks help query-based retrieval only.
    - The other 345 chunks have identical text.
  - Coverage, run `net_coverage-20261214-144150-648373b-s42`:

    | | TOC | P&D a-priori | P&D + performance (dev-informed) |
    |---|---|---|---|
    | chunks | 14 | 345 | 376 |
    | ≥ tau_abstain | 2/34 (5.9%) | 26/34 (76.5%) | 27/34 (79.4%) |
    | best-CE median | 0.0006 | 0.830 | 0.859 |
    | best-CE p90 | 0.085 | 0.998 | 0.998 |

  - **Dev-informed label.** `foundation/performance.rst` was added after the a-priori dry run showed that net:21 (queueing vs. propagation delay) missed. It is labelled in the manifest (`dev_informed_additions`).
    - It changes two questions: net:21 goes from 0.082 to 0.962, and net:44 from 0.017 to 0.043 (still below tau). Other differences are float noise below 1e-7.
    - Reports must give both columns and must not present the file as part of the a-priori selection.
  - **The 7 remaining misses:**
    - 4 are false-statement items (net:33/39/44/47), which a relevance cross-encoder scores low by design.
    - 3 are not covered by the book: SYN flood/cookies (net:19), ETag/If-None-Match (net:16), and "UDP for streaming and DNS" (net:4), whose best match is generic TCP text.
- **Byte fidelity of the sources (fixed 2026-12-14, before any apply or commit).**
  - The first copy came from a Windows clone with `core.autocrlf=true`, so the files were CRLF and their manifest hashes did not match upstream.
  - All 12 files were replaced with exact upstream bytes from the pinned commit. Their text is identical once CRs are stripped.
  - `data/sources/.gitattributes` (`* -text`) stops a later checkout from converting them.
  - `build_chunks` now fails if a pinned source lists a file without a hash, or if the license file's hash changed.
- **Review decisions (2026-12-14), recorded in the manifest:**
  - **Chunk count.** Keep the natural P&D chunk count (376, now the largest domain). There is no trimming. Crowding of other domains in the ungated global top-k path, compared with the domain-filtered gate v2, is to be measured and reported.
  - **Linking.** One uniform rule for all 40 concepts. net-application-protocols links land 7/8 in `foundation/architecture.rst`, not the HTTP/DNS sections. This is kept as is, with no per-concept allowlists.
  - **Phase 5 question set**, stratified into three groups:
    - (a) in-domain `retrieve` questions: coverage, gold-chunk retrieval, groundedness, CRAG rewrite/label rate;
    - (b) in-domain `diagnose` questions: misconception attribution, CRAG false positives, student-claim leakage;
    - (c) OOD os/api questions: gate abstention at $0 LLM cost.
    - Coverage metrics use (a) only.
- **Applied to Aura (2026-12-14), the baseline for live Phase 5 ablations.**
  - `net_v2` was applied from commit `1a39616` (`corpus_ingest-20261214-153537-1a39616-s42`). Pre- and post-apply snapshots: `aura_snapshot-20261214-153428-1a39616-s42` and `aura_snapshot-20261214-153559-1a39616-s42`.
  - Networks went from 14 to 376 chunks and from 61 to 64 links. The other four domains are unchanged. Totals are 858 chunks and 320 `COVERS_CONCEPT` links.
  - **Every live Phase 5 ablation runs on the post-apply graph (`aura_snapshot-20261214-153559`).** Both arms see the same corpus, so `crag_v1` + gate `off` vs `crag_v2` + gate `v2` measures the policy effect only.
  - **The corpus effect (TOC vs P&D) is measured offline, not live.** It is pinned by the clean re-run `net_coverage-20261214-153148-1a39616-s42`, which has the same numbers as `net_coverage-20261214-144150`. The old 14-chunk TOC corpus is no longer in Aura, so a live arm on it cannot be re-run.
  - Phase 4 live runs (`turn_latency-20261214-121819-50210fa-s42`) used the pre-apply graph. Comparing them directly with Phase 5 live runs mixes corpus and policy effects; report them only as historical context.
  - **Left as is, on purpose:**
    - The 15 legacy `eval_` Student nodes.
    - The Neo4j deprecation warning for `db.index.vector.queryNodes` (the frozen `src/retrieval/search.py` path).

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

## Safety Fixes for Phase 4

### S1. The Diagnoser's concept-ID fallback can send a misconception to the wrong concept and skip `UnknownConceptError`

- **Where:** `_normalize_concept_id` in `src/agents/diagnoser_agent.py` (line 326). The Diagnoser node calls it on every `record_misconception_tool` call (line 407). Frozen `baseline_v1/agents/diagnoser_agent.py` (line 324) has the same code.
- **What:** when the exact alias lookup misses, the function returns the canonical ID of the *first* alias in `_CONCEPT_ALIASES` (214 entries) for which `alias in cleaned or cleaned in alias` holds. Any fragment of any alias therefore matches something.
- **Checked:** 2026-12-13. I called the function directly and compared its targets with the 40 live concept IDs (read-only query):
  - **Empty input.** An empty, whitespace-only or punctuation-only ID (`""`, `"   "`, `"!!"`, `"-"`) becomes `http-methods`, the target of the first alias (`put`). The node's `if concept_id:` guard is meant to skip a tool call that names no concept, but it never sees an empty string.
  - **Single letters.** 16 of the 26 letters, including `"a"` and `"e"`, become `http-methods`. The other letters map to other API/OS concepts, for example `"z"` to `cpu-virtualization`.
  - **Word fragments that land on live concepts:**
    - `"state"` to `qc-entanglement-bell`;
    - `"quantum"` to `qc-quantum-teleportation`;
    - `"model"` to `db-relational-model`;
    - `"tree"` to `db-b-plus-trees`;
    - `"gate"` to `qc-single-qubit-gates`;
    - `"layer"` to `dl-multilayer-perceptrons`;
    - `"learning"` to `dl-supervised-setup`;
    - `"loss"` to `dl-cost-functions`.
- **Impact:**
  - **Empty input and single letters: no write today.** On the current graph these land on API/OS concepts that are not loaded. The mastery store raises `UnknownConceptError`, the node reports it in `mastery_write_errors`, and nothing is written. Once the API/OS curricula are seeded again (see "The OS and API seeders delete every concept" above), the same inputs will silently write a misconception to `http-methods`.
  - **Fragments: wrong writes today.** A fragment that matches a live concept already gets through the fail-loud store, because the store checks that a concept exists, not that it is the intended one. The wrong concept's mastery is lowered, and the intended concept never receives the evidence.
  - **Diagnoser metrics.** A fragment that lands on a live concept also sets `misconception_detected = True` and adds the wrong ID to `affected_concepts`, so it is also a false detection and attribution. Since the Phase 3 audit fix (2026-12-14), src reports a concept as affected only after the store records it, so inputs the store rejects no longer count as detections. v1 has the same code without that fix, so the paper's Diagnoser "Concept Attribution" column (see P11) may include such mappings. This has not been checked.
- **Fix in Phase 4 (safety):**
  1. Remove the substring fallback in src. Accept only an exact alias, an exact concept ID or an exact concept name. Any fuzzy match must require a minimum length and a unique match.
  2. Treat an empty or unmatched ID as unknown: no detection, no write, and an entry in `mastery_write_errors`. (An ID the store rejects already gets this treatment since the Phase 3 audit fix. What remains is to stop the fallback from turning empty or unmatched input into a valid ID.)
  3. Make `_get_concepts_list` (line 242) fail loud, instead of silently falling back to a hardcoded API/OS concept list on any exception.
  4. Add tests for empty input, single letters, fragments, exact aliases and unknown IDs. Leave `baseline_v1` unchanged and record the behaviour difference.
- **Status (2026-12-14): fixed in src in Phase 4. `baseline_v1` is unchanged.**
  - The new `src/agents/concepts.py` resolves an ID against the active curriculum graph in this order: an exact concept ID; an exact alias whose target is loaded; a unique exact concept name. Anything else raises `UnknownConceptError`. A name shared by two concepts raises `AmbiguousConceptError`. There is no substring or fuzzy matching.
  - The catalog is read from Neo4j (60 s cache). If it cannot be loaded, `ConceptCatalogError` is raised. The hardcoded fallback list is gone.
  - The Diagnoser and the Tutor's correct-check path resolve every tool call before any write. An unresolved ID gives no detection and no write, plus an entry in `mastery_write_errors`.
  - `_normalize_concept_id` is kept, because `tests/eval_diagnoser.py` imports it, but it is now strict (exact alias only; see P11).
  - Tests are in `tests/test_safety_guardrails.py`:
    - empty input, whitespace and punctuation;
    - all 26 single letters and the 8 fragments above;
    - hallucinated and near-miss IDs;
    - exact ID, alias and name;
    - an alias to a curriculum that is not loaded;
    - ambiguity;
    - catalog failure.

    `test_frozen_v1_still_maps_fragments_to_other_concepts_and_src_does_not` records the behaviour difference from v1.

### S2. Other student-scoped routes still trust a client-supplied `student_id` (fixed)

- **Status (2026-12-15):** fixed for the sessions routes (UX Tier 1) and for the documents and graph routes (documents feature).
  - They act for the signed-in student. A `student_id` that is sent must match it (403), and a `session_id` must be theirs (404).
  - `tests/test_sessions_api.py` and `tests/test_documents_scope.py` cover this.
- **Status (2026-12-17):** teacher routes fixed by the courses feature (branch `feature-courses`).
  - `src/api/routes/teacher_routes.py` was rewritten around courses. No URL carries a `teacher_id`; the teacher is the signed-in user.
  - Another teacher's course is a 404. A student's profile is readable only through a course of the teacher's that the student is enrolled in (403 otherwise). The legacy `teachers` collection and `/api/teacher/student/{student_id}/progress` are gone.
  - Teachers' course PDFs are retrieved only for students enrolled in the course (`document_scope.compute_excluded`, `Q_COURSE_MATERIALS`).
  - `tests/test_course_routes.py`, `tests/test_courses_access.py` and `tests/test_documents_scope.py` cover this.
- **Where (as found):**
  - `src/api/routes/documents_routes.py`: list, upload, delete all.
  - `src/api/routes/graph_routes.py`: roadmap, concepts, knowledge graph, videos.
  - `src/api/routes/sessions_routes.py`: list sessions, create a session for any `student_id`, and `GET` / `DELETE /api/session/{session_id}`.
  - `src/api/routes/teacher_routes.py`.
- **What:**
  - These routers require a login (`get_current_user`), but they never compare the `student_id` in the path, query or form with the logged-in user, so any logged-in user can read or change another student's documents, roadmap and sessions.
  - `GET /api/session/{session_id}` returns any session's info and full history, and `DELETE /api/session/{session_id}` deletes any session, for whoever is logged in. Since Phase 4 the stored turns also carry `turn_meta` (routing details, mastery write errors, pipeline warnings).
  - The teacher routes check the role but not the teacher–student link. Any teacher can read any student's progress (`/api/teacher/student/{student_id}/progress`) and act under any `teacher_id`.
- **Fixed in Phase 4 for `/api/chat` only:** a foreign `student_id`, or a session that is missing or owned by someone else, returns 403 before the graph runs or anything is written. A failed session lookup returns 503. Covered in `tests/test_safety_guardrails.py`.
- **Fix:** apply the same ownership check to every student-scoped route. For teachers, check the teacher–student link.

### S3. A student can still raise their own mastery through the Tutor (bounded)

- **What:** the Tutor may call `record_correct_check_tool` when the student answers a check question correctly. A student who asks the Tutor to "record that I got it right" can persuade it to make that call. In the other direction, a student who claims misconceptions can lower their own mastery through the Diagnoser.
- **Bounds in Phase 4:**
  - Writes always target the turn's authenticated `student_id`. A forged `student_id` argument is rejected by the strict tool schema.
  - No tool takes a score argument.
  - The Tutor records at most 1 correct check per turn (`MAX_TUTOR_CORRECT_CHECKS_PER_TURN`), which is one BKT step, and never runs tool calls from its follow-up call.
  - The Diagnoser records at most 3 concepts per turn (`MAX_DIAGNOSER_CONCEPTS_PER_TURN`).
  - Excess calls are not written and appear in `mastery_write_errors`.
- **Residual:** self-inflation of one step per turn remains possible, so the mastery estimate is not tamper-proof against its own student. Treat it as formative, not as an assessment record.

### S4. The frozen db layer still swallows memory and query errors

- **What:** `Neo4jConnection.query` in `src/graph/db.py` (kept byte-identical to v1) prints an exception and returns `None`.
  - Memory writes (`store_memory_tool`, now run by the `MemoryWriter` node) and memory recall can therefore fail silently.
- **Surfaced in Phase 4:**
  - Retrieval enrichment (`src/agents/tools.py::_enrich_result`, run in parallel worker threads) used to swallow three kinds of failure with a bare `except Exception: pass`: description compression, the PDF-chunk lookup, and excerpt compression. Each still falls back as before (full description, no excerpt, uncompressed excerpt), but now reports a `retrieval_enrichment` warning. A PDF-chunk lookup that returns `None` (the db layer swallowed the error, e.g. a missing `pdf_chunk_embedding` index) is reported too.
  - The context compressor (`src/retrieval/compressor.py`) still falls back to the uncompressed text on an LLM error, but reports a `compression` warning and no longer caches the fallback, so one transient error does not turn compression off for that (query, chunk) pair for the rest of the process.
  - These reports travel through `guardrails.collect_pipeline_warnings`, a ContextVar collector that the Tutor opens around `hybrid_retrieval_tool`; worker threads see it because `ContextThreadPoolExecutor` copies the context.
  - The Planner and the Tutor's concept-map load now report a `None` result or an exception as a `pipeline_warnings` entry.
  - Each such entry reaches the client as an SSE `warning` event and is stored in `turn_meta`.
  - CRAG verifier and corrector errors are reported the same way.
- **Fix:** surface errors from the db layer itself, in the phase that is allowed to change `src/graph/db.py`.

### S5. Long-term memory is not fenced in the router's Tier-2 prompt

- **What:** the Tutor wraps memory and retrieved context in an untrusted-data block (`guardrails.fence_untrusted`). The router's Tier-2 fallback still sends v1's prompt verbatim, with the recalled memory inline.
- **Why kept:** the `llm_v1` arm and Tier 2 must match v1's prompt exactly for the routing comparison.
- **Impact:** a stored memory written by the student could steer a single routing decision. A routing decision chooses between two read paths (diagnose or retrieve) and grants no write by itself.

### S6. `chat_history` is supplied by the client

- **What:** `/api/chat` takes `chat_history` from the request body. A client can forge earlier "assistant" turns, which the Tutor and Diagnoser see as conversation context.
- **Bounds:** the caps and strict tool validation in S3 apply whatever the history says.
- **Fix:** load history server-side from the session store.

### S7. A documents endpoint deletes the whole curriculum corpus (fixed 2026-12-15)

- **What it was:** `reset_data_logic` in `src/api/controllers/documents_controller.py` ran two unscoped deletes:
  - `MATCH (c:PDFChunk) DETACH DELETE c`
  - `MATCH (d:PDFDocument) DETACH DELETE d`
- **Scope:** these matched every `PDFChunk` and `PDFDocument` in the database, not only one student's uploads. That included the seeded curriculum corpora of all five domains (496 chunks and 5 documents in `aura_snapshot-20261214-141419-648373b-s42`; 858 chunks after the Phase 5 Networks apply), their `HAS_CHUNK` edges and all `COVERS_CONCEPT` links. Any student could trigger it with "Reset Student Data".
- **Found:** Phase 5 audit of the Networks re-ingest (2026-12-14). Not caused by Phase 5. It was never triggered: the corpus counts are unchanged.
- **Fix (2026-12-15, documents feature):**
  - Reset, "Clear All Documents" and the new single-document delete all go through `delete_document_for_student`. It removes only documents the signed-in student uploaded (`HAS_UPLOADED`), and a document and its chunks only once no other student has the same file.
  - Curriculum documents have no uploader, so no student-facing route can reach them. Concepts with a `domain` or covered by course chunks are never deleted.
  - `tests/test_documents_scope.py` checks the delete queries, and `tests/test_phase5_corpus_and_eval.py` checks that no API controller contains an unscoped chunk or document delete.

## Router evaluation data (Phase 4)

- **R1. Five router-eval items appear in v1's few-shot prompt.**
  - `dl:26`, `os:28` and `os:29` appear verbatim; `os:30` and `os:31` near-verbatim (difflib ratio 0.80 and 0.83; the next-closest item scores 0.68).
  - `eval/router_splits.py` detects them in code (ratio ≥ 0.75 against the frozen v1 few-shot block) and forces them into train. Val and test never contain them.
  - Legacy v1 routing accuracy on those domains (98% OS, 100% DL) therefore included items the prompt had already seen.
- **R2. The router data is single-turn.** All 350 items are standalone messages, so multi-turn routing is unvalidated.
  - In `hybrid_v2`, a short message with chat history (≤ 3 words, not a continuation signal) always goes to the Tier-2 LLM, because Tier 1 has seen only single-turn data.
  - Continuation signals ("next", "continue", …) are routed by rule to retrieve, as the Tutor already treated them.
- **R3. OS and API are 30 retrieve / 20 diagnose; the other five domains are 25/25.** The split is stratified per (domain, label) cell: test 40%, val 30%, the rest train. That gives 100 train / 110 val / 140 test (`eval/splits/router_split_s42.json`).
- **R4. The Tier-1 lexical cues were written alongside the OS/API router data.**
  - Two of Tier 1's six lexical features (`diagnosis_cue`, `retrieve_cue`) reuse v1's hand-written `DIAGNOSIS_CUES` and `RETRIEVE_CUES` (`src/agents/router_agent.py`). Those lists were added in commit `2dd6ef6`, the same commit that added the OS/API router datasets. The five STEM datasets (dl, db, bio, net, qc) came later, in `87e3de3`.
  - So for OS and API, including their val and test items, the cue lists may have been shaped by the evaluation messages, and "Tier 1 is fitted on train only" holds only for the learned weights. For the STEM domains the cues are out-of-sample.
  - Mitigation: `eval/bench_router.py` reports every arm's accuracy, macro-F1 and fallback rate for all 7 domains and for the 5 STEM domains only (`slices.stem5`), plus a STEM-5 paired bootstrap against v1. Lead with the STEM-5 numbers when claiming generalisation.
  - A train/val/test near-duplicate check (difflib, lower-cased) found nothing at or above 0.75 between splits (highest 0.73) and no exact duplicates.
- **R5. Router-bench latency is not end-to-end latency.**
  - In `eval/bench_router.py`, the `router_v1_llm` arm recalls long-term memory from Neo4j before every LLM call, while a message that Tier 1 decides alone makes no recall in the v2 arms. In the real v2 workflow, memory is still recalled for every turn, in the parallel `MemoryRecall` node. The router-level latency gap therefore overstates the end-to-end gain; report it as routing cost only and cite `eval/bench_turn_latency.py` for turn latency.
  - `eval/bench_turn_latency.py --split val` is in-sample for tau: val is where tau is calibrated, so on val the share of messages Tier 1 handles alone, and hence v2's latency, is optimistic. Only `--split test` (complete, clean tree, its own one-shot lock `test_split_<sha16>_turn_latency.json`) gives a reportable turn-latency number.
- **R6. The pre-registered LLM-parity calibration selected the grid floor, tau = 0.50.**
  - The rule was fixed before calibration and was not changed after seeing the result. Val run `router_bench_val-20261214-112035-adfb585-s42` gives n = 109 classifier-decided items (one more, `api:14`, was decided by the `definition_shortcut` rule). Tier 1 and the v1 LLM each got 2 of the 109 wrong: Tier-1 accuracy 0.9817 = LLM accuracy 0.9817.
  - Parity held at every grid tau from 0.50 to 0.99, so the rule picked the smallest one (calibration run `router_calibration-20261214-112522-adfb585-s42`). Tier-1 confidence is max(p, 1 − p) ≥ 0.5, so it is never below tau.
  - Consequence: on single-turn messages there is **0% confidence-based fallback**; `router_v2_hybrid` routes exactly as Tier 1 plus the rules. Tier 2 is still reached for short follow-ups (≤ 3 words with chat history, `short_multi_turn`, R2) and when Tier 1 raises. Continuation and definition-shortcut messages are routed by rule.
  - With only 2 errors per arm, the parity comparison has little power. Do not describe the result as "the hybrid falls back when unsure"; describe it as "on val, Tier 1 alone matched the LLM, so the calibrated hybrid never defers on single-turn messages".
  - Transfer caveat: the leave-one-domain-out diagnostic (training run `router_tier1_train-20261214-111954-adfb585-s42`, train+val) drops to 0.733 accuracy when OS is held out (api 0.933, qc 0.900, the other four 1.000). Tier 1 has no fallback for an unseen domain at tau = 0.50.
- **R7. Four questions appear word for word in both the router set and the RAGAS set, on opposite sides of the dev/test line.**
  - R4's duplicate check compared router splits with each other only. The Phase 5 gate calibration (`eval/calibrate_retrieval_gate.py`) also compares across the two datasets. It found 4 exact matches after lower-casing and whitespace normalisation:

    | Dev item | Same text as test item | Text |
    |---|---|---|
    | `router:db:6` (router train) | `ragas:db:1` (RAGAS test) | structural trade-offs between NSM (row store) and DSM (column store) |
    | `router:net:8` (router train) | `ragas:net:2` (RAGAS test) | purpose of the TIME_WAIT state in TCP connection termination |
    | `ragas:bio:0` (RAGAS val) | `router:bio:0` (router test) | the Central Dogma and how genetic information flows |
    | `ragas:qc:6` (RAGAS val) | `router:qc:11` (router test) | the step-by-step quantum teleportation protocol (Bennett et al.) |

  - **Earlier results: small impact.** The router and the RAGAS pipeline score different things (route label vs answer quality), and neither was tuned on the other's metric. Still:
    - Phase 4 router training saw two RAGAS test questions as text.
    - Phase 1 Adaptive CH-RAG tuning on RAGAS val saw two router test texts.
    - No reported number is changed by this note.
  - **Phase 5 gate calibration: excluded.** The calibration treats a dev text equal to any test text as a test item. It drops these 4 and lists them in the run's `config.json` (`excluded_test_text_duplicates`) and metrics. A test qid inside a dev split is a hard error. The calibration set is 242 items: 91 in-domain retrieve, 75 in-domain diagnose, 76 OOD.
  - **Phase 5 eval set:** every new item is checked against all router and RAGAS items, every split included: no exact match, and difflib ratio below 0.75.
- **R8. With the gate off (the Phase 4 Tutor path), the Tutor never receives a document excerpt.** Pre-existing; `src/` unchanged; deferred to after Phase 5.
  - `src/agents/tools.py::_enrich_result` fetches a PDF chunk only when the concept result carries an `embedding` (`Q_TOP_PDF_CHUNK` searches `pdf_chunk_embedding` with it). `SemanticSearch.search_and_personalize` (`src/retrieval/search.py`) returns `concept_id`, `concept`, `name`, `description`, `similarity` and `mastery`, but no `embedding`, and `HybridRetriever.retrieve` copies those keys. So the lookup never runs: no excerpt, no `record_retrieval(chunk_ids=...)`, and no pipeline warning, because nothing failed.
  - Observed in the Phase 5 val smoke run `phase5_ablation-20261214-181508-44c0e84-s42`: on all 10 `phase4_policy` turns the context holds 3 concept blocks and no excerpt, and `retrieval.chunk_ids` is empty. `phase5_policy` (gate v2, `src/retrieval/tutor_retrieval.py`) hands over `CHUNKS_KEPT = 2` chunks.
  - Consequence for the Phase 5 ablation: `phase4_policy`'s gold-chunk Recall@K is 0 by construction, so chunk recall measures "the Phase 4 Tutor sees no chunk", not a ranking difference. `eval/bench_phase5_ablation.py` reports it as measured, together with `mean_retrieved_chunks`, and adds gold-concept Recall@K (retrieved concept ids vs `gold_concept_ids`, with a paired Wilcoxon test) as the like-for-like retrieval comparison.
  - The same applies to every earlier src (v2) Tutor turn with the gate off, Phase 4 turn-latency runs included. Phase 1's RAGAS bench does not go through `_enrich_result` and is not affected.
  - Held-out confirmation (`phase5_ablation-20261214-183917-e17295d-s42`): `phase4_policy` handed over 0 chunks on all 94 test turns, so its gold-chunk hit was 0/40 (retrieve) and 0/29 (diagnose). Gold-concept Recall@K is equal across arms: 0.825 vs 0.800 retrieve (one discordant item, an abstention), 0.900 vs 0.900 diagnose. See "C1 (Phase 5): locked held-out result".
- **R9. Diagnose turns search by the diagnosed concepts, not by the student's message.** Pre-existing Tutor behaviour; `src/` unchanged; deferred to after Phase 5.
  - When the Diagnoser reports affected concepts, the Tutor's retrieval query is built from them (`query_source = "affected_concepts"`, `src/agents/tutor_agent.py`). The gate is then not enforced (`gate_enforced = false`), and the query text is concept names, not the student's claim.
  - The Phase 5 diagnose items' `gold_chunk_ids` are the chunks that support the correction of the student's claim. In the val smoke run, all 3 diagnose items had 0 gold-chunk hits in both arms (`phase5_policy` still handed over 2 chunks per turn). Diagnose-group chunk recall therefore measures this query design rather than the retriever; read it together with gold-concept Recall@K, and do not compare it with retrieve-group recall.
  - A related effect on OOD diagnose turns: in the same run, `p5:os:m:01` was routed to diagnose, so the Diagnoser made its LLM call (and tried to record mastery for the OS concept `processes`, which is not in the graph and was correctly refused) before the gate abstained. A gate abstention after the diagnose route is therefore not a $0 turn.
  - Held-out confirmation (`e17295d` test run):
    - `phase5_policy` diagnose gold-chunk hit was 13/29, against 29/40 on retrieve.
    - 28 of the 30 in-domain diagnose turns ran with `gate_enforced = false`.
    - 6 of the 8 OOD items `phase5_policy` did not abstain on were API misconceptions routed to diagnose and mapped to in-graph concepts, so the gate never ran (`api:m:04`, `api:m:06`, `api:m:07`, `api:m:08`, `api:m:10`, `os:m:08`).
    - The 6 diagnose-routed OOD abstentions each still paid for one Diagnoser call, so OOD $0-LLM-call turns were 10/24, not 16/24.
    - Fix after Phase 5: enforce the gate on the student's message for diagnose turns too, or gate before the Diagnoser.
- **R10. Plan chats (2026-12-25 live bug): R8 fixed and R9 partly addressed for chats with an active plan; branch `fix-plan-chat-coherence`.**
  - **Live bug:** student s01, a plan built on the uploaded QC10th PDF, current concept "Quantum Bits"; the turns were read from Mongo `qa_sessions`.
    - "ok next" is not an exact member of `CONTINUATION_SIGNALS`, so the Tutor searched for the text "ok next". With the built-in corpus always searchable, it retrieved "TCP Connection Management and Handshakes" (hybrid score 0.81) and taught TCP.
    - No turn had an excerpt (R8), although the PDF has 2,665 embedded chunks. crag_v1 cut the answers down to the one-line concept cards, and one rewrite dropped the Quick Check, so the next turn had nothing to grade and no on-track check ran.
    - Gate v2 could not fix this as it stood: uploaded concepts and chunks have `domain = null`, so it gives no excerpts for PDFs, and `Q_DOMAIN_CHUNKS` ignores the per-chat document scope.
  - **Fix:** behind `GRAPHMASAL_PLAN_CHAT_POLICY` (`v2` default, `v1` = the old path for ablations), only with an active plan. Chats without a plan keep every prompt and path byte-identical; a test checks this for both policy values.
    - **Continuation:** `src/agents/turn_intent.py` takes short "go on" messages as a continuation. The router keeps its exact-match Tier-1 rule.
    - **Turn order:** plan chats grade first. Retrieval is then anchored on the current plan concept (the next one once mastered) on continuation, first and answer turns. Misconception turns search by the affected plan concept plus the student's claim (R9, plan chats only).
    - **Retrieval:** `retrieve_for_plan_chat` searches only the chat's materials (the plan's documents and domains, the visible uploads and course materials, the course domains). It replaces a look-alike copy of a plan concept by the plan concept. It scores excerpts exactly over the plan document's own chunks (`Q_DOCUMENT_CHUNKS`) or the seeded domain's (scoped variant with exclusions), and runs the gate only on free questions under gate `v2`.
    - **Guard:** the on-track check always runs in gated plan chats, and a reply without a Quick Check counts as a violation.
    - **Repetition guard** (found by the smoke run `chat_scenarios-20261225-083528-4ecf06c-s42`: "ok next" re-sent the identical lesson and the same unanswered Quick Check). A Quick Check that repeats an earlier one, or a lesson that nearly duplicates an earlier one (difflib ratio >= 0.85), is a violation. "ok next" before mastery adds a reminder line: say the concept is not mastered yet, recap it in two sentences, ask a new Quick Check. Plan-chat excerpts keep whole chunks (`PLAN_EXCERPT_CHARS = 1000`; the 800-character v2 cut stopped right before the superposition sentence). Re-run `chat_scenarios-20261225-084453-4ecf06c-s42`: the plan_v2 "ok next" turn recapped and asked a new check.
    - **Full bench** `chat_scenarios-20261225-091942-4ecf06c-s42` (6 scenarios x 2 arms, 42 turns, 0 errors, $0.0355; started before commit `b1f1aa4` from the same files, so `git_dirty` is true). plan_v1 / plan_v2: off-plan turns 3 / 0, drift 3 / 0, Quick Check 17/21 / 21/21, turns with PDF excerpts 0 / 21, retrieved concepts outside the materials 19 / 0, meta-language 2 / 0, CRAG rewrites 15 / 0 (v2: 15 note, 5 keep, 1 skipped), off-material question flagged 0/1 / 1/1, TTFT p50 4578 / 6259 ms, total p50 13704 / 11884 ms. Throwaway students removed, PDF chunk count unchanged.
    - **Open, found by the full bench:** (1) the Quick Check grader is strict: S6 plan_v2 "What are the two possible states of a qubit?" -> "A qubit can be in a superposition alpha|0> + beta|1> of the two basis states, while a classical bit is always exactly 0 or 1." was graded incorrect 3/3 on re-run. There is no labeled grader set, so the prompt was not changed; a val/test grader set is needed first. (2) S6's scripted answers do not adapt to the generated Quick Checks (turn 2 answered a measurement question the Tutor had not asked), so the bench does not measure progress to the next plan concept.
    - **Off-material questions:** a question that fails the gate gets a 2–3 sentence answer with `GROUNDING_NOTE`, no mastery write and no video, and the Tutor returns to the plan.
  - **`tau_gate` out of calibration:** the threshold (0.01387, `gate_calibration-20261214-164221-22155f0-s42`) was tuned on the seeded domains only. On uploaded PDFs it is used out of calibration and must not be cited for them. `eval/bench_chat_scenarios.py` reports how it behaves on the plan scenarios.
  - **Live policies:** the laptop server sets crag_v2, gate v2 and concept video links in its `.env`. Code defaults are unchanged, so every eval arm and earlier result stays as measured.
  - **Not fixed:**
    - Concept extraction reads only the first 6,000 characters of a PDF (`src/ingestion/pdf_pipeline.py`), so a long book yields front-matter concepts with one-line descriptions.
    - Chats without a plan still have R8 under gate `off`.

## Tutor answer quality (deferred to Phase 5/6; `src/` CRAG and Tutor code unchanged in Phase 4)

### C1. CRAG rewrites mostly degrade correct answers when the retrieved context is thin
- **Source:** smoke run `turn_latency-20261214-114349-7c75802-s42` (10 val items, v2 arm). The draft and final texts were rebuilt from the run's LLM disk cache (`eval/cache/llm_turn_pipeline_v2/`, 31 entries = 31 logged calls). All 10 rebuilt finals match the logged `final_chars` and `replaces_draft`.
- **n = 10, a smoke sample:** this is a qualitative audit, not a rate estimate. From this commit on, `eval/bench_turn_latency.py` logs `swap_kind`, `draft_text` and `final_text` for every turn, so the `--split test` run gives the measured counts.
- **6/10 turns were CRAG-corrected; 0/6 fixed a factually wrong draft.**
  - **4/6: thin or unseeded context makes a correct answer hedge.** `db:40` (CLOCK), `dl:43` (BCE vs MSE), `net:1` (HTTP persistence), `net:26` (TLS). The verifier said the context did not cover the topic; the rewrites hedge ("I cannot confirm…"), drop the Quick Check or the teaching structure, or end with phrases the Tutor prompt bans. Both `net` items fit issue 1 (the Networks corpus is only a table of contents).
  - **1/6: verifier false positive.** In `bio:32` (a diagnose turn) the verifier flagged "one single codon can randomly code for four different amino acids" as an unsupported claim of the answer. That claim is the *student's* misconception from the QUESTION; the draft never made it. The verify prompt does not separate the student's claim from the Tutor's output, so diagnose turns, which restate a misconception, are prone to this.
  - **1/6: an off-topic draft, not fixed.** `api:23` asked for the fields of the standard error format; the draft taught UDP (the retrieved context was networking concepts). The rewrite admits the gap but still lists transport-layer fields.
- **Verifier and corrector wording reaches students:** "the CONTEXT does not provide specific examples" (`net:1`), "not detailed in the context provided" (`net:26`), "not provided in the CONTEXT" (`db:40`), and the closing line "This explanation accurately reflects the concept … without making unsupported claims" (`bio:32`).
- **Pre-existing YouTube heading quirk (also in `baseline_v1`, since `9248f4f`):** the video block searches for the *last* `### ` heading. In `dl:22` that heading was `### Example:`, so both links search YouTube for "Example:".
- **Effect on Phase 4 numbers:** none on routing, and latency is measured as is. CRAG adds a verify call on every turn with context, plus a rewrite call when it flags the answer. The v2 stream shows a draft that the final message replaces in 9/10 smoke turns: 6 CRAG rewrites and 3 appended video blocks (`swap_kind` `crag_rewrite` / `video_suffix`). Report v2's time to first text together with this swap rate. CRAG and the Tutor are left as they are in Phase 4 so v1 and v2 stay comparable.
- **Full test split (run `turn_latency-20261214-121819-50210fa-s42`; 140 items, clean tree `50210fa`, one-shot lock `eval/locks/test_split_37cf8611f18d1a2f_turn_latency.json`).**
  - v2 `swap_kind_counts`: `none` 17, `video_suffix` 38, `crag_rewrite` 85, `other` 0. The verified body is the streamed draft in 55/140 turns, **39.3% intact body**: 17 unchanged, plus 38 that only gained the video block. It is a CRAG rewrite in 85/140 turns, **60.7%**. Altogether 123/140 drafts (87.9%) are replaced on screen.
  - Latency p50, v1 → v2, in ms:
    - TTFT (time to first text) 15,305 → 3,250
    - **Final message 15,305 → 9,766**
    - Total turn 15,307 → 10,057
  - Final message is the apples-to-apples comparison: the time until the verified text, because v1 streams no draft and its first text is its final text. The pre-specified paired tests (Wilcoxon) cover TTFT (p = 1.0e-24) and Total turn (p = 3.4e-23) only; none is reported for Final message.
  - Report v2's TTFT only together with the 60.7% CRAG-rewrite rate: in those turns the first text a student sees is replaced by a different body.
  - The 0/6 factual-fix breakdown above comes from the 10-item smoke audit. The full test run is audited turn by turn below (Phase 5).

### C1 (Phase 5): audit of all 85 test-run CRAG rewrites

- **Method.** Zero cost, read only:
  - The verifier verdicts were recovered from the run's LLM disk cache (`eval/cache/llm_turn_pipeline_v2`): the corrector output equals the logged final body, and the verdict is the `UNGROUNDED` entry just before it. 85/85 were recovered.
  - Root causes were assigned by hand. A PDF term search separated retrieval misses from corpus gaps.
  - The rule-based re-run (`eval/audit_crag_rewrites.py`) is run `crag_audit-20261214-135615-648373b-s42` (v2) and `…-135642-…` (v1).
- **Leakage note.** These outputs come from the Phase 4 router *test* split, and they informed the Phase 5 design. That split is therefore never used to tune or evaluate Phase 5, and `bench_turn_latency` refuses `--split test` with a Phase 5 policy. Phase 5 is measured on dev data (router train+val, RAGAS val) and on a new held-out set.
- **Primary root cause per rewrite (api / os / net / db / dl / bio / qc = total):**
  - Unseeded domain: cross-domain context, then a hedge or a topic swap (api:43 and api:47 taught TCP or DB storage instead). 19 / 20 / – / – / – / – / – = **39**
  - Networks TOC stub, no net evidence (net:20's context was DB concepts). – / – / 5 / – / – / – / – = **5**
  - Thin context, retrieval miss (the topic is in the ingested PDF pages: Deutsch–Jozsa, heap file, Kozak, mini-batch, broadcast). – / – / – / 1 / 3 / 1 / 1 = **6**
  - Thin context, corpus gap (the topic is absent: WAL, LRU-K, epoch, decoherence, density matrix, wobble…). – / – / – / 6 / 3 / 2 / 5 = **16**
  - Verifier blames the **student's** claim on the draft (the bio:32 pattern; 16 found by script, dl:42 and db:29 by hand). – / – / 4 / 1 / 4 / 6 / 2 = **17**
  - Verifier takes the student's claim **as evidence** (db:33). – / – / – / 1 / – / – / – = **1**
  - Verifier anchored on the concept-description wording; rewrite neutral (db:42). – / – / – / 1 / – / – / – = **1**
  - **Genuine fix of a wrong draft: 0.**
- **db:33 is harmful.**
  - The draft correctly called pinning temporary.
  - The verifier read "permanently locking a page into RAM" from the student's message as context.
  - The final answer now tells the student their misconception is correct.
- **Side effects over the 85 rewrites:**
  - Verifier meta-language in the final answer: 53/85 (production detector `src/agents/answer_hygiene.py`; a broader scratch regex gave 62).
  - Hedges: 45.
  - Quick Check lost: 51 (82 drafts had one; 31 finals do).
- **Frozen v1 runs the same CRAG.** Its finals contain meta-language in 53/140 turns (v2: 53/140).
- **YouTube heading quirk.** The video block was keyed on a generic heading ("Quick check:", "Example:", "Summary", "Conclusion") in 11/140 v2 finals and 1/140 v1 finals.
- **CLAUDE.md rule 2 gap (fixed in Phase 5).** `bench_turn_latency` logged `retrieved_ids: []` and saved neither the context nor the verdict. It now logs concept and chunk ids, the context and its sha256, the gate score and decision, and the CRAG v2 detail.
- **Phase 5 fixes:** off by default until dev runs justify them. `GRAPHMASAL_CRAG_POLICY=crag_v1`, `GRAPHMASAL_RETRIEVAL_GATE=off` and `GRAPHMASAL_CONCEPT_VIDEO_LINKS=off` reproduce Phase 4's answer text.
  - `crag_v2`:
    - the student's message is a separate, fenced input;
    - the verdict is strict JSON, and every flagged span must be in the draft;
    - a span that matches the student's message is dropped only when the draft explicitly attributes or refutes it (the bio:32 pattern, e.g. "… is not correct", "You might think …");
    - a span the draft repeats as its own, or affirms ("Yes, …", "You're right …"), is kept and marked `endorses_student`, so the db:33 failure (the draft agreeing with the misconception) is flagged, not hidden. Doubtful cases keep the flag;
    - a contradiction needs evidence quoted verbatim from the first 3,000 characters of the context, the window the verifier saw: at least 24 normalised characters and 4 words;
    - a rewrite happens only on a contradiction;
    - an answer with only unsupported claims keeps the draft and gets a fixed note;
    - a rewrite is rejected, and the draft kept with the note, if it:
      - contains meta-language;
      - drops the Quick Check;
      - collapses;
      - is identical to the draft;
      - still contains a contradicted span verbatim.
    - The client's SSE `turn_meta.crag` carries structured fields and counts only. The verifier's raw output and the quoted claims stay server-side: graph state, the turn log's `crag_trace`, and the bench JSONL.
  - The video-topic fix (the taught concept, never a generic heading) has its own flag, `GRAPHMASAL_CONCEPT_VIDEO_LINKS=on`, independent of `crag_v2`, so a crag_v1 vs crag_v2 ablation changes one thing. `bench_turn_latency --concept-video-links` sets it and refuses it on `--split test`.
- **Not byte-identical under the defaults (contract, not answer text):** the Tutor now returns `retrieval_trace` and `abstained`. SSE `turn_meta` therefore gains `retrieval`, and `abstained` is `False` instead of `None` on Tutor turns. The bench summary's `swap_kind_counts` gains `grounding_note: 0`. `SSE_CONTRACT_VERSION` is still 2.
  - Gate `v2`:
    - needs a calibration file with `0 < tau_gate < 1`, `tuned_on` dev/val, `calibration_run_id` and `split_hash`, validated at API start-up and graph build;
    - domain-coherent concepts, with a warning when the top concept has no domain;
    - query-based excerpts scored exactly over the domain's own chunks, so a large domain cannot crowd a small one out of a global, BINARY-quantised top-k; 0 excerpts raises a warning;
    - a cross-encoder relevance gate on free questions, which sends a fixed abstention message with no LLM call.

### C1 (Phase 5): locked held-out result (`e17295d`)

- **Run:** `phase5_ablation-20261214-183917-e17295d-s42`, one shot, from a detached clean worktree (`git_dirty: false`).
  - Lock: `eval/locks/test_split_4fc4fd0bc49fb435_phase5_ablation.json`, keyed by the canonical SHA-256 of `phase5_eval_v1.jsonl` (`4fc4fd0b…0475`), separate from the Phase 4 locks.
  - 94 test items × 2 arms = 188 turns, 0 errors, 0 LLM cache hits; billed cost $0.14158935; wall time 2208 s.
  - Afterwards Aura matched the post-apply baseline (`aura_snapshot-20261214-153559`): 15 students, 600 `HAS_MASTERY_OF`, 858 chunks, 320 links, 0 `eval_p5_` students, 0 memories, corpus hashes equal to the chunk index.
- **Arms:** `phase4_policy` (`crag_v1`, gate off) vs `phase5_policy` (`crag_v2`, gate v2 with `tau_gate` 0.01387); `GRAPHMASAL_CONCEPT_VIDEO_LINKS=off`, router `hybrid_v2` and LLM `gpt-4o-mini` in both. Paired tests: exact McNemar or Wilcoxon signed-rank, Holm-adjusted over the 15 tests that have a p-value. The p-values below are Holm-adjusted.
- **Dataset notes:**
  - The corpus-gap item `p5:dl:r:12` (`answerable_from_corpus: false`) landed in **val**. The test retrieve group is 40 answerable items.
  - The corpus-gap item in **test** is `p5:dl:d:06` (diagnose). Diagnose chunk recall and false abstention therefore use n = 29 answerable items. Concept recall uses all 30.
  - Of the 24 OOD test items, 3 are boundary items (`api:m:01`, `api:q:01`, `os:q:09`), so the non-boundary n is 21.
- **Results (phase5_policy vs phase4_policy):**

  | Metric | phase4_policy | phase5_policy | p (Holm) |
  |---|---|---|---|
  | Meta-language leak in the final answer (all 94) | 29/94 | **0/94** | 5.6e-8 |
  | CRAG rewrites on in-domain turns (70) | 26/70 | **2/70** | 9.7e-6 |
  | Retrieve: gold-chunk hit@K (40) | 0/40 | **29/40** | 5.6e-8 |
  | Retrieve: gold-chunk Recall@K (40) | 0.000 | **0.6875** | 3.1e-6 |
  | Diagnose: gold-chunk hit@K (29) | 0/29 | **13/29** | 0.0020 |
  | Diagnose: gold-chunk Recall@K (29) | 0.000 | **0.431** | 0.0020 |
  | OOD true abstention, all (24) | 0/24 | **16/24** | 3.1e-4 |
  | OOD true abstention, non-boundary (21) | 0/21 | **14/21** | 0.0011 |
  | OOD $0-LLM-call turns (24) | 0/24 | 10/24 | 0.012 |
  | Retrieve: false abstention (40) | 0/40 | 3/40 | 1.0 |
  | Retrieve / diagnose: gold-concept Recall@K | 0.825 / 0.900 | 0.800 / 0.900 | 1.0 / no discordant pairs |
  | TTFT, median paired difference (94) | | +489 ms | 1.3e-4 |
  | Total turn time, median paired difference (94) | | −454 ms | 0.36 |

  - **OOD misconception endorsement:** the final answer endorsed the student's false claim (`student_claim_stance`) in 3/12 phase4_policy OOD misconception turns (`api:m:04`, `api:m:08`, `os:m:09`) and in 0/12 phase5_policy turns. In all three the draft did not contain the claim: the CRAG v1 rewrite added it.
  - **In-domain diagnose:** final endorsement 0/30 in both arms. The stance measures sit at the floor, because the Tutor almost never repeats the claim verbatim: draft stances phase4 endorsed 1 / absent 29, phase5 absent 30, no explicit refutation in either. `strict_fp_rewrite` has no data. The upper bound `rewrite_on_non_endorsed` is 13/29 (phase4) vs 2/30 (phase5).
  - **Quick Check kept:** phase4 retrieve 30/38, diagnose 24/29, OOD 4/22; phase5 37/37, 30/30, 8/8.
  - **CRAG v2 decisions** (in-domain plus answered OOD):
    - retrieve: grounded 17, grounding note 20, abstained 3;
    - diagnose: note 27, rewritten 2, rewrite rejected 1;
    - OOD: abstained 16, note 8.
    - `verifier_error` 0 and `verifier_repair` 0 under JSON mode; one pipeline warning, the rejected rewrite on `dl:d:04`.
  - **`mastery_write_errors`:** phase4 9, phase5 6. All are the Diagnoser trying to record mastery for an OS/API concept that is not in the graph; the write is refused.
- **Trade-offs (honest reading):**
  - **3/40 retrieve false abstentions** (`bio:r:02`, `dl:r:11`, `net:r:03`; the dev calibration predicted about 11%). Two picked the wrong domain for the gate: `dl:r:11` → Quantum Computing, `net:r:03` → Database Systems.
  - **TTFT is a median 489 ms slower:** gate v2 scores concepts and excerpts with the cross-encoder before the first token. Total turn time is not significantly different.
  - **6 of the 8 OOD misses are diagnose-routed:** API misconceptions that the Diagnoser mapped to in-graph concepts, so the Tutor searched by those concepts and the gate was not enforced (R9). The other two passed the gate on score: boundary item `api:q:01` and `api:q:08`.
  - **Chunk recall is not a ranking comparison:** phase4_policy hands the Tutor no chunk (R8). Concept recall, which both arms have, is equal.
- **Launch log:** the launch log (`launch.log` in the run directory) captured only the exit code. Running the process detached lost its console output. Every per-turn record and the summary are complete in `samples.jsonl` and `summary.json`.

## Paper Discrepancies for Phase 6

Statements in `paper/KGMASAL_IEEE_Report.tex` that the PathSim re-run contradicts. Do not edit the paper before Phase 6. Evidence comes from run `pathsim_multi-20261213-072105-32d5343-s42` (`tests/eval_pathsim_multi.py --all --seed 42`, live Neo4j: 40 concepts, 41 prerequisites, graph sha256 `2b87b0e7…`) and the legacy paper-era reports in `data/eval_pathsim_*_report.json`. The 15-scenario catalogue is byte-identical to the one at commit 87e3de3, which produced the paper's table.

### P1. The 15 PathSim scenarios are single-sink, not "multi-sink"

- **Paper says:** the abstract (line 55) reports PathSim "across 15 multi-sink scenarios". Section V (line 621) calls them "15 multi-hop scenarios".
- **Actually:** every scenario passes exactly one sink (`sinks = [target_sink]`). 6 of the 15 expert paths are also a single edge: `dl/regularization_path`, `db/b_plus_tree_path`, `bio/translation_path`, `bio/mutations_path`, `net/congestion_path` and `qc/gates_path`.
- **Impact:** the table never exercises the multi-sink set cover, which is MSMS-CPO's claimed contribution. In the re-run, MSMS-CPO v2 emitted the same path as BFS in 15/15 scenarios. The PathSim table cannot separate the planners, so it is not evidence for MSMS-CPO over BFS.
- **Fix in Phase 6:** say "15 single-sink scenarios". Cite the Phase 2 synthetic multi-sink benchmark (`eval/bench_graph_scaling.py`) as the multi-sink evidence.

### P2. The Quantum Computing PathSim drop comes from `qc/teleportation_path`, not the Bell-state path

- **Paper says (line 644):** QC dropped to 0.8222 because "the expert syllabus walked students through tensor products before introducing Bell states, whereas Dijkstra found a shorter valid path going directly from single-qubit gates to Bell states via CNOT".
- **Actually:** `qc/entanglement_path` (single-qubit gates -> Bell states) scores 1.0000 for every arm. Every planner follows the expert route through Composite Quantum Systems and Tensor Products. The 0.4667 is `qc/teleportation_path`: the expert goes Bell States -> Controlled Quantum Operations and CNOT -> Teleportation, while all three arms take the direct prerequisite edge Bell States -> Teleportation. So the CNOT step is in the *expert* path, and the planners *skip* it. Under Eq. 1, the planners' path costs 0.5538 and the expert path 1.1513. The paper-era `data/eval_pathsim_qc_report.json` already shows this: gates 1.0, entanglement 1.0, teleportation 0.4667.
- **Fix in Phase 6:** rewrite the explanation around `teleportation_path`. Also decide whether the graph should have CNOT as a prerequisite of teleportation (a curriculum-data question), or whether the expert path is over-specified.

### P3. The v1 PathSim result depends on PYTHONHASHSEED (`bio/translation_path`)

- **Paper says:** MSMS 0.9644 = BFS 0.9644. Molecular Genetics is one of the four subjects at 1.000.
- **Actually:** in `bio/translation_path` the student has mastered both direct prerequisites of `bio-translation` (`bio-splicing` 0.95 and `bio-trna-activation` 0.90). Frozen v1's two candidate paths therefore have exactly equal cost (Eq. 1 cost 0.6051 each). v1 keeps the first candidate it meets while iterating a Python `set`, so the chosen source depends on the string-hash seed. Logged sweep over PYTHONHASHSEED 0-9 (`pathsim_multi-20261213-07*-32d5343-s{0..9}`, `--domain bio`): seeds 3, 6, 8 and 9 pick `bio-splicing` (PathSim 1.0000, the expert's choice). Seeds 0, 1, 2, 4, 5 and 7 pick `bio-trna-activation` (PathSim 0.2833). At seed 42, v1 scores 0.2833 on this scenario: Molecular Genetics 0.7611 and the 15-scenario average **0.9167**, not 0.9644. The paper's run did not pin the hash seed, so its v1 number is one draw of this tie.
- **Not a v2 win:** v2 and BFS break the same tie by sorted id (`bio-splicing` < `bio-trna-activation`) and score 1.0000 on every seed. Alphabetical order happens to match the expert's choice. Both paths cost the same.
- **Fix in Phase 6:** report v1 with a pinned hash seed (or as 0.9167/0.9644 depending on the tie-break), and state that the MSMS/BFS tie in the table is decided by tie-breaking, not by the cost model.

The entries below come from the Phase 2 scaling benchmark audit. Unless noted, numbers are from run `graph_scaling-20261213-160655-196d91f-s42` (commit 196d91f; `eval/bench_graph_scaling.py --seed 42`: 900 synthetic DAGs, V = 20..500, 90 instances per V x density cell; paired comparisons use Holm-adjusted Wilcoxon p).

### P4. v2 vs v1 mixes an objective change with an algorithm change

- **Context:** the `msms_cpo_v1` arm runs frozen v1 (`baseline_v1/pathing/msms.py`), which optimizes its own cost, not Eq. 1. Its fanout term is a reward, `1 - outdeg/|V|` (line 63). Its difficulty is v1's ancestor count (lines 37-46), so the injected delta is ignored. Mastered concepts are not free, and selection takes the path covering the most sinks, with ties broken by full path cost (lines 118-135). Every arm is still *scored* under the same Eq. 1 table.
- **Impact:** v2's overall saving over v1 (+0.92%, 95% CI +0.48 to +1.36; 369/406/125 wins/ties/losses) cannot be credited to Algorithm 1's ratio rule alone. It also contains the Eq. 1 fanout fix and the injected difficulty.
- **Fix in Phase 6:** add an ablation arm (v1's selection rule under the Eq. 1 table) before claiming an algorithmic gain, or describe the comparison as "v2 as published vs v1 as shipped".

### P5. `topo_greedy` plans under a stricter prerequisite rule

- **Context:** `topo_greedy` studies every non-mastered prerequisite of every target (AND-closure; closure_rate 1.000). The other arms, and the MILP optimum, need only one prerequisite path per target.
- **Impact:** its mean cost (28.005 vs 7.348 for v2), v2's +51.12% saving over it and its 120.77% gap to the path-semantics optimum compare different constraints, not planners.
- **Fix in Phase 6:** present `topo_greedy` as an AND-closure reference (what full prerequisite closure costs), not as a baseline MSMS-CPO beats. The plots label it "Topo greedy (AND-closure)".

### P6. The PathSim "Prerequisite Integrity" metric only checks reachability

- **Paper says (lines 621, 644):** Prerequisite Integrity is the "percentage of path transitions matching prerequisite rules", it "stayed at 100% across all 15 scenarios", and "the planner never violated prerequisite constraints".
- **Actually:** the metric (`prerequisite_integrity` in `tests/eval_pathsim_multi.py`, unchanged from the legacy script) counts a transition (a, b) as valid when b is *reachable* from a (`nx.has_path`). It does not check that (a, b) is a prerequisite edge or that b's prerequisites are met. Any path a planner builds from graph edges scores 1.0 by construction, and so would a jump from a concept straight to any of its descendants. In `pathsim_multi-20261213-072105-32d5343-s42` all three arms score 1.0000.
- **Fix in Phase 6:** do not present the 100% as evidence. Drop it, or replace it with an edge-level check plus the AND-closure rate (P7).

### P7. "100% prerequisite integrity" in the scaling benchmark means one prerequisite, not all

- **Context:** `eval/graph_metrics.py` asserts path-order integrity: every studied concept has *at least one* prerequisite mastered or studied earlier (rule I2), plus order, coverage and path checks. All 4500 rows pass it. Under AND semantics (every prerequisite mastered or studied earlier; `closure_rate`, logged but not asserted) the share of studied concepts that qualify is 0.441 for v2, 0.453 for v1, 0.464 for BFS, 0.461 for independent Dijkstra and 1.000 for `topo_greedy` (overall means).
- **Impact:** read as "every prerequisite satisfied", "100% prerequisite integrity" would be false for every path planner.
- **Fix in Phase 6:** state the semantics ("each studied concept is reached along a prerequisite path from mastered knowledge") and report closure_rate next to it.

### P8. At V = 20, MSMS-CPO v2 does not beat v1 or BFS

- **Actually:** against v1, v2's saving is -0.55% on sparse graphs (95% CI -1.24 to +0.13; 2/82/6; p = 0.33) and -2.08% on dense ones (CI -3.76 to -0.39; 14/60/16; p = 0.34). v1's gap to the proven optimum is also smaller: 1.07% vs 1.60% (sparse) and 4.02% vs 6.00% (dense). Against BFS, v2's saving is not significant: +0.24% on sparse graphs (95% CI -0.73 to +1.21; 10/75/5; p = 0.97) and +0.41% on dense ones (CI -1.86 to +2.68; 29/46/15; p = 0.97). From V = 50 on, v2 beats BFS significantly in all eight V x density cells (Holm p <= 0.002). Against v1 it does not in three of them: V = 50 sparse (+0.44%, p = 0.058), V = 100 sparse (+1.07%, p = 0.075) and V = 250 dense (+0.22%, p = 0.35).
- **Fix in Phase 6:** report the small-graph result alongside the large-graph one, and do not claim a uniform win.
- **Note:** `bfs_baseline` here is the multi-source BFS with id tie-breaking (`eval/graph_planners.py`), not the legacy per-source loop. Switching BFS implementations changed only the BFS arm: every v1, v2, independent-Dijkstra and `topo_greedy` output is bit-identical to the pre-fix run.

### P9. Runtime: v2's difficulty is computed outside its timed region, v1's inside

- **Context:** in the scaling bench, `msms_cpo` receives each concept's difficulty delta from the generator, untimed. Frozen v1 computes its ancestor-count difficulty (one `nx.ancestors` per node, O(V(V+E))) inside its timed region. Without injected delta, production v2 computes the same approximation (`ancestor_difficulty` in `src/pathing/msms.py`).
- **Impact:** most of v1's runtime at V = 500 dense (323.88 ms vs 9.05 ms for v2) is that difficulty pass, not path selection. A "v2 is about 36x faster than v1" claim would be an artifact of the setup.
- **Fix in Phase 6:** time both with the same difficulty source (v2 with `difficulty=None`, or the difficulty pass excluded from both), or make no speed claim against v1. The BFS arm is one O(V + E) multi-source BFS (0.61 ms at V = 500 dense), not the legacy per-source, per-target loop.

The entries below come from Phase 3 (mastery tracking: `src/mastery/`, `eval/bench_mastery_sim.py`).

### P10. The paper's Diagnoser writes μ ← 0.0; src now defaults to BKT with severity weighting

- **Paper says:**
  - Line 299: when the Diagnoser finds a misconception, "it writes $\mu_u(v) \leftarrow 0.0$ directly to the Neo4j edge".
  - The architecture figure labels that write "Update $\mu_u(v) \leftarrow 0.0$" (line 169).
  - Line 314 defines the diagnosis as $\mathcal{D} = \langle$is\_misconception, $v_{\text{target}}$, rationale, severity$\rangle$.
- **Actually:**
  - **Before Phase 3:** the code matched line 299. A correct Quick Check also wrote 1.0. The Diagnoser emitted neither severity nor rationale, so two of the four fields of $\mathcal{D}$ were never produced.
  - **Since Phase 3:** src writes go through `src/mastery/`. `GRAPHMASAL_MASTERY_POLICY` defaults to `bkt_severity_v2`:
    - a BKT update whose misconception evidence is weighted by severity;
    - bounded propagation to dependent concepts;
    - scores kept within [0.01, 0.99];
    - a correct Quick Check is a BKT update instead of a write of 1.0.
  - `hard_reset_v1` (the flag value) and frozen `baseline_v1` keep the paper's behaviour.
  - The Diagnoser now emits a severity (a required tool argument), but still no rationale.
- **Side effect:** v2 never writes 0.0. On the teacher dashboard (`teacher_controller`), a concept with a detected misconception therefore shows as "weak" (0 < μ < 0.8) instead of "unstarted".
- **Fix in Phase 6:** describe the update rule src uses, or present both rules with the `eval/bench_mastery_sim.py` results. Also:
  - update the figure label;
  - drop "rationale" from $\mathcal{D}$ or implement it.

### P11. The Diagnoser table measures v1's prompt, not the current src prompt

- **Context:** Phase 3 changed the src Diagnoser prompt. It now has a severity rubric and calls `record_misconception_tool` with a required severity. The paper's Diagnoser table (`tab:diagnoser`, about line 600: macro accuracy 94.67%, F1 0.9482, concept attribution 84.72%) and the legacy `data/eval_diagnoser_*_report*.json` files were produced with the v1 prompt and tool.
- **Impact:** those numbers describe `baseline_v1`, not src. The new prompt may shift detection and attribution. Since the Phase 3 audit fix (2026-12-14), src's detection outputs also differ from v1's in meaning: `misconception_detected` and `affected_concepts` count only concepts the mastery store recorded. `tests/eval_diagnoser.py` scores those outputs, and its default OS dataset and its API dataset name concepts that are not in the current graph (see "The OS and API seeders delete every concept"). On today's graph, a src re-run would score every correct OS/API detection as a miss, which measures the graph, not the Diagnoser. None of this has been re-measured, because that needs live LLM calls.
- **Phase 4 (S1) changes the attribution scorer too:** `tests/eval_diagnoser.py` normalises expected and predicted concepts with `src.agents.diagnoser_agent._normalize_concept_id`. That function is now strict: an exact alias maps to its canonical ID and anything else stays as it is. Under v1's substring fallback, a predicted fragment could match the expected concept by accident (for example `"tree"` to `db-b-plus-trees`). A re-run therefore scores attribution more strictly than the paper-era runs did, in addition to the prompt change.
- **Fix:** in the LLM evaluation phase, re-run the Diagnoser eval against src and report v1 and src side by side, with LLM calls cached under `eval/cache/`. Run it on a graph that contains every evaluated concept, or score the Diagnoser's tool calls before the store write, so a missing concept is not counted as a missed detection. If the dataset gains severity labels, report severity agreement too.

### P12. How to frame the mastery-simulation results

These caveats come from the Phase 3 benchmark audit (2026-12-14). They limit what `eval/bench_mastery_sim.py` can support; none is a code defect. The audit's other framing flaw, a re-teaching metric that counted only v1's failure mode, is fixed in code: "False-reset re-teaching turns" and "Total teaching turns on known concepts (reset + slow certification)" are both primary metrics now.

- **v2 vs v1 is not a severity result.** The simulator has BKT's own structure (0/1 latent mastery, learning only on TEACH turns, slip/guess answers, no forgetting), and RMSE against a 0/1 truth rewards any estimate that hedges. Part of any v2-vs-v1 gap therefore comes from "probability vs 0/1", not from severity. Use `bkt_plain` (weights 1, no propagation) as the reference:
  - BKT instead of a hard reset: `bkt_plain` vs `hard_reset_v1`;
  - severity weighting alone: `bkt_v2_noprop` vs `bkt_plain`;
  - propagation: `bkt_severity_v2` vs `bkt_v2_noprop`.

  The bench runs the severity-only pair (`bkt_v2_noprop` vs `bkt_plain`) as its own Holm family, next to `bkt_severity_v2` against each arm, so severity weighting alone and propagation both have paired tests. `bkt_plain` vs `hard_reset_v1` has no paired test yet.
- **Propagation is only tested under strict prerequisite gating.** A simulated student can learn a concept only once its prerequisite is truly known, so a misconception on a prerequisite means its dependents are unknown too, unless the wrong answer was a slip. That is the premise of v2's propagation, so the simulator can only show propagation doing harm after slips. Present `bkt_severity_v2` vs `bkt_v2_noprop` as conditional on strict gating; real prerequisites are softer.
- **`p_flag = 1.0` is v1's worst case.** By default every wrong answer, slips included, becomes a flagged misconception (`DEFAULT_P_FLAG` in `eval/mastery_sim.py`), so every slip resets v1 to 0.0, while the src Diagnoser only flags misconceptions a student asserts. Report the sensitivity run next to the main run: `uv run python -m eval.bench_mastery_sim --seed 42 --p-flag 0.5`. Its run name is also `mastery_sim`, so plot it with `--run-dir`: by default `eval/plot_mastery_sim.py` plots the latest non-smoke `mastery_sim` run, which could be either one.
- **The `all` row is an equal-weight mix of four archetypes.** The roster is round-robin over four archetypes (125 each in a 500-student run), and two of them (`careless_slipper`, `lucky_guesser`) were built around v1's two known failure modes. Label the pooled row "equal-weight 4-archetype mix", not a population estimate, and lead with the per-archetype results.

### P13. The uncommitted paper edits do not compile (`\node[reg]`)

- **Where:** `paper/KGMASAL_IEEE_Report.tex`, line 271, in the Fig. `fig:kg_structure` TikZ picture: `\node[reg]      at (5.1, 1.8) [weak] (reg) {Regulariz.\\(L1/L2)};`.
- **What:** `reg` is not a defined TikZ style (the picture defines `weak/.style`, among others), so LaTeX stops with "I do not know the key '/tikz/reg'". The committed version had `\node[weak] (reg) at (5.1, 1.8) {...}`.
- **Origin:** part of an uncommitted rewrite of the paper (abstract, introduction, related work, framework) dated 2026-11-07. It predates Phase 0 and is not Phase 4 work, so it must stay out of the Phase 4 commit.
- **Fix:** in Phase 6, restore `\node[weak] (reg) at (5.1, 1.8) {Regulariz.\\(L1/L2)};` and decide whether to keep the rest of the rewrite.

## Phase 6 status of P1–P13 (paper revision, branch `phase-6-paper-revision`)

The paper now takes every number from `paper/generated/` (built by `eval/paper_assets.py` from the runs listed in `paper/provenance/claims.json`). `eval/verify_paper_claims.py` checks it.

- **Scaling evidence re-cited.** P4–P9 cite the dirty run `graph_scaling-20261213-160655-196d91f-s42`. The paper cites its clean re-run `graph_scaling-20261214-194658-afc2394-s42` (clean worktree of `afc2394`, `git_dirty` false). The re-run reproduces the earlier one:
  - all 4500 samples are identical except timing fields;
  - instances and the paired CSV are identical;
  - the aggregate CSV differs only in `runtime_ms`.

  The numbers quoted in P4, P5, P7 and P8 therefore hold for the clean run.

| Entry | Status in the revised paper |
|---|---|
| P1, P2, P3, P6 | Resolved. §IV-D and Table `tab:pathsim` cite the clean re-run `pathsim_multi-20261214-203345-afc2394-s42` (clean worktree of `afc2394`, `PYTHONHASHSEED=42`). Its 15 samples are identical to `pathsim_multi-20261213-072105-32d5343-s42` except timing fields: v2 0.9644, v1 0.9167, BFS 0.9644; v2 = BFS path in 15/15. The paper calls the scenarios single-target (P1). It attributes the QC drop to the expert's longer teleportation route (P2), and v1's lower score to an exact cost tie in `bio/translation_path` broken by set order (P3). It drops the integrity column (P6). The run also rewrote the mastery edges of the 15 `eval_pathsim_*` students in Aura, with user approval; course data was only read. |
| P4 | Resolved. §IV-D says the saving over v1 mixes the selection rule with the cost change. |
| P5 | Resolved. The AND-closure planner appears as a reference, with its cost and closure rate. |
| P7 | Resolved. The integrity semantics are stated, and closure rates are reported for v2, v1 and BFS. |
| P8 | Resolved. Table `tab:scaling` reports every V × density cell. The text names the small-graph result and the non-significant v1 cells. |
| P9 | Resolved. The paper makes no runtime claim against v1, and the runtime figure (fig b) is not included. |
| P10 | Resolved. §III-A gives the BKT-severity rule and its parameters, pinned to `src/mastery/tracker.py`. The architecture figure label is updated, and 𝒟 no longer has a "rationale" field. |
| P11 | Resolved by removal. The Diagnoser table is gone; re-measuring the Diagnoser is listed as future work. |
| P12 | Resolved. §IV-C reports v2's losses: known-concept teaching, turns to target, fast-learner and slipper RMSE. It isolates severity with `bkt_v2_noprop` vs `bkt_plain` under both severity channels and reports the p_flag 0.5 sensitivity honestly. |
| P13 | Resolved. `\node[weak] (reg) at (5.1, 1.8) {...}` is restored; the undefined colour `indigo` is defined, and `$v1$` → `$v_1$`. |

- **Also removed:** claims with no clean artifact. These are the router 100% table, the RAGAS table (Phase 1 is val-only and dirty), the latency table (no source anywhere), the human-expert study (no artifact), HyDE as a live stage, the γ < 0.65 CRAG fallback, and the reranker weights "tuned on validation" (they are hand-set).
