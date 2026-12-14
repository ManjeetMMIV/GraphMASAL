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
