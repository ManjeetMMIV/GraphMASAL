# COMPASS: a knowledge-graph tutor that remembers what each student knows

[![Live Demo](https://img.shields.io/badge/Demo-Live%20on%20Render-brightgreen)](https://graphmasal-3.onrender.com/)
[![Python](https://img.shields.io/badge/Python-3.12%2B-blue.svg)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/Backend-FastAPI-009688.svg)](https://fastapi.tiangolo.com/)
[![Neo4j](https://img.shields.io/badge/Graph%20DB-Neo4j%20Aura-018bff.svg)](https://neo4j.com/)
[![MongoDB](https://img.shields.io/badge/Persistence-MongoDB%20Atlas-47A248.svg)](https://www.mongodb.com/)
![License](https://img.shields.io/badge/License-MIT-yellow.svg)

COMPASS is a tutoring system for university courses. It stores each course as a graph of concepts and prerequisites. On top of that graph it keeps a mastery estimate for every student, and it updates the estimate from what happens in the chat. A team of language-model agents uses the graph and the estimates to decide what to explain, what to check and what to teach next. Because the estimates live in a database, the tutor still knows what a student has learned when they come back the next day.

The repository and Python package are called GraphMASAL. The accompanying research paper uses the name KgMASAL.

The seeded courses cover five subjects:
- deep learning
- database systems
- molecular genetics
- computer networks
- quantum computing

Each subject has 8 concepts. Teachers can add their own material through courses.

---

## What it does

**For students**
- **Chat tutor with gated teaching.** Each lesson ends with a short check question. The student's answer is graded before the tutor replies, and the tutor either stays on the concept or moves on based on the updated mastery estimate.
- **"I know this" marks.** A student can mark a concept as already known. The planner skips it, but it never counts as evidence of mastery.
- **Learning roadmap.** The planner builds a path of prerequisites from what the student knows to the concepts they want to reach.
- **Own documents.** Students upload PDFs and choose, for each chat, which documents the tutor may use. Deleting a document removes its chunks from retrieval.
- **Courses.** Students join a teacher's course with a join code and see its materials. Course PDFs are searchable only by enrolled students.
- **Notes, slides and audio.** The tutor can turn a topic into printable notes, a slide deck or a narrated audio lesson.

**For teachers**
- Create courses, share join codes and upload course materials.
- A dashboard with class mastery, the concepts most students are stuck on, and a per-student view of mastery, roadmap and chat history.

---

## How a turn works

The agents are nodes in a [LangGraph](https://github.com/langchain-ai/langgraph) graph (`src/agents/workflow.py`):

```
student message
      |
      +--------------------------+
      v                          v
   Router                  MemoryRecall
      |                   (past sessions)
      v                          |
  Diagnoser                      |
      |                          |
      v                          |
   Planner                       |
      |                          |
      +------------+-------------+
                   v
                 Tutor
                   |
                   v
             MemoryWriter
                   |
                   v
       answer (draft, then final)
```

- The Router decides whether the message is a plain question (retrieve) or shows a gap or goal (diagnose).
- The Diagnoser matches a misconception to a concept and rates its severity.
- The Planner updates the roadmap.
- The Tutor writes the answer from the retrieved course text.
- MemoryWriter saves anything worth remembering about the student.

All agents read and write one shared state object (`AgentState` in `src/agents/state.py`). Agents never call each other directly.

Data is split across two databases:
- **Neo4j** holds the concept graph, the course text chunks, each student's mastery edges and their memories.
- **MongoDB** holds sessions, chat history, courses and uploaded files.

Answers stream over server-sent events: a draft appears first, and the checked final answer replaces it.

---

## Main components

**Knowledge graph and learner overlay.** Concepts are linked by `IS_PREREQUISITE_FOR` edges that form a directed acyclic graph. Each student has `HAS_MASTERY_OF` edges carrying a score between 0 and 1.

**Mastery tracking with Bayesian Knowledge Tracing (BKT)** (`src/mastery/`):
- Every concept starts at 0.3.
- A correct check answer raises the score.
- A diagnosed misconception lowers it, by more for a severe error than a minor one.
- A small, capped share of the evidence passes to dependent concepts.
- A concept counts as mastered at 0.8.

One slip lowers the score without erasing it; a misconception that keeps coming back pulls the score down step by step. Every write goes through a single strict path that fails loudly instead of silently skipping.

**Check grader** (`src/agents/check_grader.py`). It grades the student's answer to the check question, records the result through the mastery path, reads the new score back and tells the tutor whether to stay on the concept or move on.

**Two-tier router** (`src/agents/router_v2.py`):
- Tier 1 runs locally: a few rules plus a logistic regression over sentence embeddings (`all-MiniLM-L6-v2`) and simple text features.
- When Tier 1's confidence is below 0.50, the message goes to the language-model router (Tier 2).

**Retrieval** (`src/retrieval/`):
- Dense and graph-neighbourhood search over course chunks.
- A rerank that mixes text similarity with the student's position in the graph.
- A cross-encoder relevance gate. Its threshold (0.01387) was chosen on development data with Youden's J. When no chunk passes, the tutor says the topic is outside the course instead of guessing.
- A verifier that rewrites the answer only when it contradicts the retrieved text, quoting the passage it relies on.

**Path planning with MSMS-CPO** (Multi-Source Multi-Sink Cognitive Path Optimization, `src/pathing/msms.py`). Given the concepts a student already knows (sources) and the ones they want to reach (sinks), it picks a low-cost set of prerequisite paths that covers every sink. It uses greedy set cover over shortest paths, with a logarithmic bound on the gap to the optimum.

---

## Results

Each experiment compares COMPASS with a simpler baseline for the same component on identical inputs, using seed 42. Thresholds and classifier weights were fitted on training or validation data only. Each held-out test split was run once and then locked. Every number below is generated from recorded runs; the tables, run IDs and statistics are in [`paper/generated/`](paper/generated/) and [`paper/evidence/`](paper/evidence/).

| Component | Baseline | Result |
|---|---|---|
| Mastery (500 simulated students, 20 turns each) | Hard-reset tracker (0 on a misconception, 1 on a correct answer) | BKT removes most re-teaching caused by a slip being treated as a reset (careless slipper: 2.34 to 0.86 turns per student), and its estimates are closer to the truth for lucky guessers (error 0.425 to 0.201). The cost is caution: it spends more turns on concepts the student already knows for every learner type (fast learner: 0.68 to 4.87). |
| Planning, course graphs (15 scenarios) | Max-coverage greedy planner; multi-source breadth-first search (BFS) | Path similarity to expert paths: MSMS-CPO 0.9644, max-coverage 0.9167, BFS 0.9644 (a tie with BFS on these small graphs). |
| Planning, synthetic graphs (900 graphs) | Same two planners | Mean path-cost saving: 4.83% vs BFS, 0.92% vs max-coverage. |
| Routing (140 held-out messages) | Router that always calls the language model | Accuracy is lower: 0.9286 vs 0.9786 (Holm-corrected p = 0.031). Median routing time falls from 2,190 ms to 29.1 ms. |
| Turn latency (140 turns) | Same pipeline with the language-model router and no streaming | Median time to first text: 15.30 s to 3.25 s. Median time to final answer: 15.30 s to 9.77 s. Cost per turn: 25.1% lower. |
| Grounding (94 held-out turns) | No relevance gate, verifier that rewrites any unsupported claim | Verifier remarks about itself in answers: 29 to 0. Off-course turns correctly declined: 0 to 16 of 24 (66.7%). Course questions whose correct passage reached the tutor: 0 to 29 of 40. That last result reflects the gate, not better ranking: without it, no course text reached the tutor. |

The course graphs have only 8 concepts each, so they show that the system works, not that it scales. The synthetic-graph runs cover larger graphs.

---

## Quickstart

### 1. Clone
```bash
git clone https://github.com/ManjeetMMIV/GraphMASAL.git
cd GraphMASAL
```

### 2. Set up `.env`
```bash
cp .env.example .env
```
Fill in:
```ini
NEO4J_URI=neo4j+s://<your-instance>.databases.neo4j.io
NEO4J_USERNAME=neo4j
NEO4J_PASSWORD=...
MONGO_URI=mongodb+srv://...
OPENAI_API_KEY=sk-...
HUGGINGFACEHUB_API_TOKEN=hf_...

# Optional LangSmith tracing
LANGCHAIN_TRACING_V2=true
LANGCHAIN_API_KEY=...
LANGCHAIN_PROJECT=graphmasal
```
`.env` is in `.gitignore`. Never commit it.

Optional switches (all read at start-up):

| Variable | Default | Values |
|---|---|---|
| `GRAPHMASAL_OPENAI_MODEL` | `gpt-4o-mini` | any OpenAI chat model |
| `GRAPHMASAL_ROUTER_POLICY` | `hybrid_v2` (two-tier) | `hybrid_v2`, `llm_v1` |
| `GRAPHMASAL_MASTERY_POLICY` | `bkt_severity_v2` (BKT) | `bkt_severity_v2`, `hard_reset_v1` |
| `GRAPHMASAL_CHECK_GRADER` | `on` | `on`, `off` |
| `GRAPHMASAL_RETRIEVAL_GATE` | `off` | `off`, `v2` |
| `GRAPHMASAL_CRAG_POLICY` | `crag_v1` | `crag_v1`, `crag_v2` (contradiction-only) |
| `GRAPHMASAL_CONCEPT_VIDEO_LINKS` | `off` | `off`, `on` |

The grounding results above use `GRAPHMASAL_RETRIEVAL_GATE=v2` and `GRAPHMASAL_CRAG_POLICY=crag_v2`. Both defaults are still off, so set the two variables to run that configuration. With the gate on, the server refuses to start unless `eval/thresholds/retrieval_gate_v2.json` holds a valid threshold.

### 3. Install
Python 3.12 or 3.13. With [`uv`](https://github.com/astral-sh/uv):
```bash
uv sync
```
or with pip:
```bash
python -m venv .venv
source .venv/bin/activate      # Windows: .\.venv\Scripts\activate
pip install -r requirements.txt
```

### 4. Seed the courses into Neo4j
```bash
python scripts/seed_all_curricula.py --all
```

### 5. Run
```bash
uvicorn main:app --reload --port 8000
```
Open http://localhost:8000. Students and teachers each register with an ID and password on the sign-in screen, choosing the student or teacher role.

---

## Tests and evaluation

```bash
pytest
```

The benchmark scripts live in `eval/`. Each one:
- accepts `--smoke-test` (at most 10 items) and `--seed 42`;
- writes raw per-item logs to `eval/artifacts/<run_id>/`;
- caches model calls in `eval/cache/`.

Scripts that touch a held-out test split write a lock file and refuse to run on that split again.

```bash
python -m eval.bench_mastery_sim     --smoke-test --seed 42   # BKT vs hard reset, simulated students
python -m eval.bench_graph_scaling   --smoke-test --seed 42   # MSMS-CPO vs BFS and max-coverage
python -m eval.bench_router          --smoke-test --seed 42   # two-tier vs language-model router
python -m eval.bench_turn_latency    --smoke-test --seed 42   # end-to-end turn latency and cost
python -m eval.bench_phase5_ablation --smoke-test --seed 42   # relevance gate and verifier
python -m eval.verify_paper_claims   --smoke-test             # check the paper's numbers against the runs
```

The baselines in the results table can be selected through the policy switches above (for example `GRAPHMASAL_MASTERY_POLICY=hard_reset_v1`). `baseline_v1/` keeps a frozen snapshot of the original code for reference and is not edited.

---

## Project layout

```
GraphMASAL/
├── main.py                  # server entry point
├── src/
│   ├── agents/              # router, diagnoser, planner, tutor, memory, check grader, LangGraph workflow
│   ├── api/                 # FastAPI app, routes, controllers, streaming
│   ├── courses/             # courses, join codes, materials, class analytics
│   ├── mastery/             # BKT tracker and the strict mastery store
│   ├── pathing/             # MSMS-CPO planner and roadmap
│   ├── retrieval/           # hybrid search, rerank, relevance gate, verifier, per-chat document scope
│   ├── graph/               # Neo4j access
│   ├── storage/             # MongoDB sessions and history
│   ├── ingestion/           # PDF parsing, chunking, concept extraction
│   ├── audio/  presentation/  # narrated lessons and slide decks
│   └── ui/templates/        # page template
├── public/js/               # front end (student app, teacher console, streaming client)
├── eval/                    # benchmarks, splits, locks, thresholds, paper-number checks
├── baseline_v1/             # frozen snapshot of the original code
├── scripts/                 # seeding, ingestion, paper build
├── paper/                   # LaTeX manuscript, generated tables, evidence
└── tests/                   # pytest suite
```

---

## Paper

The manuscript is in [`paper/KGMASAL_IEEE_Report.tex`](paper/KGMASAL_IEEE_Report.tex). [`paper/README.md`](paper/README.md) explains how its numbers are generated and checked, and how to build the PDF.

```bibtex
@misc{kgmasal2026,
  title  = {{KgMASAL}: A Knowledge-Graph-Augmented Multi-Agent Architecture for Personalized Adaptive Tutoring via Corrective Hybrid Retrieval and Multi-Sink Cognitive Path Planning},
  author = {{Anonymous Authors}},
  year   = {2026},
  note   = {Manuscript under review}
}
```

---

## License

MIT. The repository does not yet include a LICENSE file.
