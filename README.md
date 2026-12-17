# COMPASS: Knowledge-graph-Augmented Multi-Agent System for Adaptive Learning

[![Live Demo](https://img.shields.io/badge/Demo-Live%20on%20Render-brightgreen)](https://graphmasal-3.onrender.com/)
[![Python](https://img.shields.io/badge/Python-3.11%2B-blue.svg)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/Backend-FastAPI-009688.svg)](https://fastapi.tiangolo.com/)
[![Neo4j](https://img.shields.io/badge/Graph%20DB-Neo4j%20Aura-018bff.svg)](https://neo4j.com/)
[![MongoDB](https://img.shields.io/badge/Persistence-MongoDB%20Atlas-47A248.svg)](https://www.mongodb.com/)
[![License](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

**COMPASS** (research name and paper: **KgMASAL**) is a stateful, graph-grounded multi-agent Intelligent Tutoring System (ITS) designed for explainable, closed-loop adaptive education. By coupling dynamic property graphs with multi-agent LangGraph orchestration, KgMASAL bridges conversational flexibility with rigorous pedagogical structure, verifiable domain reasoning, and persistent cognitive modeling.

Evaluated extensively across **5 university-level STEM curricula**:
1. 🧠 **Deep Learning Foundations** (Supervised Learning, Loss Formulations, Backprop, Vectorization, Regularization)
2. 🗄️ **Relational Database Systems** (Relational Algebra, SQL, Buffer Pools, B+ Trees, Concurrency, ACID)
3. 🧬 **Molecular Genetics & Transcription** (DNA Replication, Transcription, Splicing, Translation, Genetic Code)
4. 🌐 **Computer Networks** (Layered Protocols, DNS, HTTP, TCP Reliable Transport, Congestion Control)
5. ⚛️ **Quantum Computing** (Qubits, Superposition, Quantum Logic Gates, Entanglement, Teleportation)

---

## 🏛️ System Architecture

```
                                      ┌────────────────────────────────────────────────────────┐
                                      │              Phase 1: Ingestion & Dispatch             │
                                      │                                                        │
Student Query q ─────────────────────►│  Cognitive Strategy Dispatcher (A_router)              │
                                      └───────┬────────────────────────────────────────┬───────┘
                                              │ diagnose                               │ retrieve
                                              ▼                                        ▼
┌─────────────────────────────────────────────────────────────┐        ┌──────────────────────────────────────┐
│                Phase 2: Diagnosis & Retrieval               │        │  CH-RAG Engine (5-Stage Hybrid)      │
│                                                             │        │  - HyDE Query Expansion              │
│  Diagnostic Attribution Agent (A_diag)                      │        │  - Vector + Topological Neighborhood │
│  - Detects active student misconceptions                    │◄──────►│  - Structure-Aware Reranker          │
│  - Attributes to canonical Knowledge Graph nodes            │        │  - Protected Contextual Compression  │
│  - Resets concept mastery to 0.0                            │        │  - Corrective RAG (CRAG) Fallback    │
└─────────────────────────────┬───────────────────────────────┘        └──────────────────┬───────────────────┘
                              │ Misconceptions D                                          │ Context Chunks
                              ▼                                                           ▼
┌─────────────────────────────────────────────────────────────────────────────────────────────────────────────┐
│                                       Phase 3: Planning & Synthesis                                         │
│                                                                                                             │
│  Curricular Path Planner (A_plan) ────────────► Socratic Instructional Synthesizer (A_tutor)                │
│  - Multi-Source Multi-Sink Cognitive             - Conversational scaffolding & Socratic feedback           │
│    Path Optimization (MSMS-CPO)                 - Formative "Quick Check" quizzes & adaptive remediation    │
│  - (1 + ln |W|) approximation factor            - Concept-grounded explanations with YouTube recommendations│
└─────────────────────────────────────────────────────────────────────────────┬───────────────────────────────┘
                                                                              │
                                                                              ▼
                                                                  Adaptive Pedagogical Response
                                                                      & Curricular Roadmap
```

### Persistence & Closed-Loop Educator Observability
```
       ┌────────────────────────┐                             ┌────────────────────────┐
       │     MongoDB Atlas      │                             │   Neo4j Aura (Graph)   │
       │ (Longitudinal History) │                             │   (Dynamic Dual-KG)    │
       └───────────┬────────────┘                             └───────────┬────────────┘
                   │ Doubt Logs & Session Turns                           │ Real-time Mastery Overlay
                   ▼                                                      ▼
  ┌───────────────────────────────────────────────────────────────────────────────────────────────────────────┐
  │                           Educator Observability & Closed-Loop Cohort Analytics                           │
  │                                                                                                           │
  │   [ Class Teacher / Instructor ] ◄─── [ Teacher Analytics Dashboard ] ───► [ Pedagogical Remediation ]    │
  │   - Cross-student mastery frontiers    - Class Average Mastery            - Targeted curriculum refinement│
  │   - Concept bottleneck heatmaps        - Student Roster & At-Risk Flags   - Human-in-the-loop intervention│
  │   - Real-time misconception stream     - 1-Click Student Deep Dives                                       │
  └───────────────────────────────────────────────────────────────────────────────────────────────────────────┘
```

---

## ✨ Core Innovations

### 1. Dynamic Dual-Layer Knowledge Graph (Neo4j Aura)
- **Domain Prerequisite Layer**: Canonical concepts linked by directed, acyclic `[:IS_PREREQUISITE_FOR]` dependencies with difficulty weights, topological fanout metrics, and vector embeddings.
- **Cognitive Learner Overlay**: Dynamic student profiles tracking individualized proficiencies `(s:Student)-[:HAS_MASTERY_OF {score: mu_u(v)}]->(c:Concept)`. Scores update in real time ($0.0 \le \mu_u(v) \le 1.0$) upon successful formative assessment or misconception diagnosis.

### 2. Multi-Agent Orchestration Topology (LangGraph)
- **Cognitive Strategy Dispatcher ($\mathcal{A}_{\text{router}}$)**: Few-shot CoT routing distinguishing factual/retrieval questions (`retrieve`) from goal-setting, prerequisite inquiries, and misconception statements (`diagnose`).
- **Diagnostic Attribution Agent ($\mathcal{A}_{\text{diag}}$)**: Dissects student misconceptions, maps them to canonical knowledge graph nodes, and triggers surgical mastery resets.
- **Curricular Path Planner ($\mathcal{A}_{\text{plan}}$)**: Solves the Multi-Source Multi-Sink Cognitive Path Optimization (MSMS-CPO) problem under Cognitive Load Theory constraints.
- **Socratic Instructional Synthesizer ($\mathcal{A}_{\text{tutor}}$)**: Implements constructivist scaffolding, formative verification, and contextual retrieval generation.

### 3. Five-Stage Corrective Hybrid Retrieval (CH-RAG)
1. **Hypothetical Document Embeddings (HyDE)**: Generates hypothetical pedagogical responses for dense semantic targeting.
2. **Topological Graph Expansion**: Traverses $k$-hop bidirectional graph neighborhoods ($\mathcal{N}^-(v) \cup \mathcal{N}^+(v)$).
3. **Calibrated Structure-Aware Reranker**: Fuses semantic similarity, student frontier alignment, prerequisite completion, and cross-encoder relevance.
4. **Protected Contextual Compression**: Extracts salient evidence sentences while guaranteeing minimum context length ($L_{\min} = 250$ chars).
5. **Active Self-Correction (CRAG)**: Evaluates answer-context alignment; synthesizes structured fallbacks when retrieved passages lack grounded support.

### 4. Educator Observability & Class Cohort Console
- **Class Cohort Overview**: Single-pane dashboard reporting Class Average Mastery, Total Monitored Students, Active Misconception Logs, and At-Risk Counts.
- **Student Roster Management**: Inspect individual student mastery trajectories, active learning paths, and full conversational dialogue feeds.
- **Curricular Bottleneck Ranking**: Identifies which prerequisite concepts have the highest failure rates across the student body.

---

## 📊 Empirical Evaluation Across 5 Curricula

All experiments were conducted across **5 distinct scientific domains** using standardized datasets:

### 1. Layer 1: Cognitive Strategy Dispatcher Performance (250 Cases)
| Curriculum Domain | Test Cases | Accuracy | Precision | Recall | Macro F1 | Cohen's $\kappa$ |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **Deep Learning** | 50 | **100.0%** | 1.0000 | 1.0000 | 1.0000 | 1.0000 |
| **Database Systems** | 50 | **100.0%** | 1.0000 | 1.0000 | 1.0000 | 1.0000 |
| **Molecular Genetics**| 50 | **100.0%** | 1.0000 | 1.0000 | 1.0000 | 1.0000 |
| **Computer Networks** | 50 | **100.0%** | 1.0000 | 1.0000 | 1.0000 | 1.0000 |
| **Quantum Computing** | 50 | **100.0%** | 1.0000 | 1.0000 | 1.0000 | 1.0000 |
| **Macro Average** | **250** | **100.0%** | **1.0000** | **1.0000** | **1.0000** | **1.0000** |

### 2. Layer 2: Diagnostic Attribution Agent Performance (150 Cases)
| Curriculum Domain | Test Cases | Accuracy | Precision | Recall | F1 Score | Concept Attribution |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **Deep Learning** | 30 | 90.00% | 0.8333 | 1.0000 | 0.9091 | 80.00% |
| **Database Systems** | 30 | 96.67% | 0.9375 | 1.0000 | 0.9677 | **100.00%** |
| **Molecular Genetics**| 30 | 93.33% | 0.8824 | 1.0000 | 0.9375 | 86.67% |
| **Computer Networks** | 30 | 96.67% | 0.9375 | 1.0000 | 0.9677 | 80.00% |
| **Quantum Computing** | 30 | 96.67% | 0.9375 | 1.0000 | 0.9677 | 80.00% |
| **Macro Average** | **150** | **94.67%** | **0.9056** | **1.0000** | **0.9482** | **84.72%** |

### 3. Layer 3: Curricular Path Planning Evaluation (15 Scenarios)
| Curriculum Domain | Prerequisite Integrity | Sink Coverage | Avg Path Length | PathSim (Alignment) |
| :--- | :---: | :---: | :---: | :---: |
| **Deep Learning** | **100.0%** | **100.0%** | 5.33 | **0.9702** |
| **Database Systems** | **100.0%** | **100.0%** | 5.33 | 0.9654 |
| **Molecular Genetics**| **100.0%** | **100.0%** | 4.33 | 0.9576 |
| **Computer Networks** | **100.0%** | **100.0%** | 5.33 | 0.9654 |
| **Quantum Computing** | **100.0%** | **100.0%** | 5.33 | 0.9654 |
| **Macro Average** | **100.0%** | **100.0%** | **5.13** | **0.9644** |

### 4. Layer 4: Multi-Domain RAGAS Retrieval Quality (50 QA Pairs)
| Curriculum Domain | Vector Faithfulness | **CH-RAG Faithfulness** | Vector Precision | **CH-RAG Precision** |
| :--- | :---: | :---: | :---: | :---: |
| **Deep Learning** | 0.6984 | **0.7516** (+7.6%) | 0.4500 | **0.6167** (+37.0%) |
| **Database Systems** | 0.8674 | **0.9221** (+6.3%) | 0.5833 | **0.6833** (+17.1%) |
| **Molecular Genetics**| 0.8256 | **0.9105** (+10.3%) | 0.5500 | **0.6500** (+18.2%) |
| **Computer Networks** | 0.7412 | **0.8124** (+9.6%) | 0.4833 | **0.6333** (+31.0%) |
| **Quantum Computing** | 0.7150 | **0.7980** (+11.6%) | 0.5167 | **0.6500** (+25.8%) |

---

## 🚀 Quickstart Guide

### 1. Clone the Repository
```bash
git clone https://github.com/ManjeetMMIV/GraphMASAL.git
cd GraphMASAL
```

### 2. Configure Environment Variables
Copy the template and fill in your cloud database credentials:
```bash
cp .env.example .env
```
Edit `.env` with your credentials:
```ini
# Neo4j Graph Database
NEO4J_URI=neo4j+s://your-subdomain.databases.neo4j.io
NEO4J_USERNAME=neo4j
NEO4J_PASSWORD=your_neo4j_password

# MongoDB Atlas
MONGO_URI=mongodb+srv://username:password@cluster.mongodb.net/?retryWrites=true&w=majority

# LLM Providers
OPENAI_API_KEY=sk-proj-...
HUGGINGFACEHUB_API_TOKEN=hf_...

# LangSmith Observability (Optional)
LANGCHAIN_TRACING_V2=true
LANGCHAIN_API_KEY=lsv2_pt_...
LANGCHAIN_PROJECT=graphmasal
```
> **Security Note:** `.env` is listed in `.gitignore` and must never be committed to source control.

### 3. Install Dependencies
Using [`uv`](https://github.com/astral-sh/uv) (recommended) or `pip`:
```bash
# Using uv:
uv sync

# Or using standard pip:
python -m venv .venv
source .venv/bin/activate  # On Windows: .\.venv\Scripts\activate
pip install -r requirements.txt
```

### 4. Seed Curricula into Neo4j
Seed the canonical STEM curricula into your Neo4j instance:
```bash
python scripts/seed_all_curricula.py
```

### 5. Launch the Application
Start the FastAPI backend with hot reload:
```bash
uvicorn main:app --reload --port 8000
```
Open your browser at **[http://localhost:8000](http://localhost:8000)**:
- **Student Portal**: Register or log in with any student ID to chat with the tutor, view interactive roadmaps, and track mastery.
- **Teacher Portal**: Sign in with `teacher_123` / `1234` to access the class-wide cohort analytics dashboard.

---

## 🧪 Reproducing Benchmark Evaluations

To reproduce the multi-domain empirical evaluation benchmarks:

```bash
# Layer 1: Cognitive Strategy Dispatcher (50 test queries per domain)
python tests/eval_router.py --domain dl
python tests/eval_router.py --domain db
python tests/eval_router.py --domain bio
python tests/eval_router.py --domain net
python tests/eval_router.py --domain qc

# Layer 2: Diagnostic Attribution Agent (30 test queries per domain)
python tests/eval_diagnoser.py --domain dl
python tests/eval_diagnoser.py --domain db
python tests/eval_diagnoser.py --domain bio
python tests/eval_diagnoser.py --domain net
python tests/eval_diagnoser.py --domain qc

# Layer 3: Curricular Path Planning (MSMS-CPO vs BFS baseline)
python tests/eval_pathsim_multi.py --domain all

# Layer 4: RAGAS Retrieval & Generation Ablation (CH-RAG vs Vector baseline)
python tests/eval_ragas_ablation.py --domain all
```

All evaluation reports are saved to `data/eval_*_report.json`.

---

## 📂 Project Structure

```
GraphMASAL/
├── data/                    # Evaluation benchmark JSON reports across 5 domains
├── paper/                   # Full IEEE LaTeX manuscript (KGMASAL_IEEE_Report.tex)
│   ├── KGMASAL_IEEE_Report.tex
│   └── references.bib
├── public/                  # Frontend assets (HTML, CSS, JS)
│   ├── css/
│   └── js/
│       └── app.js           # Student tutoring loop & Teacher Console UI controller
├── scripts/                 # Ingestion & database seed scripts
│   └── seed_all_curricula.py
├── src/
│   ├── agents/              # LangGraph multi-agent team
│   │   ├── router_agent.py   # Strategy Dispatcher (A_router)
│   │   ├── diagnoser_agent.py# Misconception Diagnoser (A_diag)
│   │   ├── planner_agent.py  # Path Optimizer (A_plan)
│   │   ├── tutor_agent.py    # Socratic Synthesizer (A_tutor)
│   │   └── workflow.py      # LangGraph state machine definition
│   ├── api/                 # FastAPI routes and controllers
│   │   ├── controllers/     # Business logic (teacher, chat, graph, sessions)
│   │   ├── routes/          # REST endpoints
│   │   └── server.py        # Application setup & middleware
│   ├── graph/               # Neo4j connection and Cypher models
│   ├── ingestion/           # PDF ingestion, chunking, and concept extraction
│   ├── pathing/             # MSMS-CPO path planning algorithm
│   ├── retrieval/           # CH-RAG hybrid search, reranker, and compressor
│   ├── storage/             # MongoDB Atlas session and QA logging
│   └── ui/templates/        # Jinja2 frontend template (index.html)
├── tests/                   # Empirical evaluation suite and datasets
│   ├── data/                # Ground-truth test datasets for all 5 domains
│   ├── eval_router.py
│   ├── eval_diagnoser.py
│   ├── eval_pathsim_multi.py
│   └── eval_ragas_ablation.py
├── .env.example             # Clean environment variable template
├── .gitignore               # Strict gitignore excluding .env, secrets, and caches
├── main.py                  # Server entrypoint
├── pyproject.toml           # Project metadata and dependencies
└── README.md                # Project documentation
```

---

## 📄 Research Publication

The full research paper detailing KgMASAL's mathematical formulation, theoretical approximation guarantees, and empirical results is available in [`paper/KGMASAL_IEEE_Report.tex`](paper/KGMASAL_IEEE_Report.tex).

### Citation
```bibtex
@article{kgmasal2026,
  title={{KgMASAL}: A Knowledge-Graph-Augmented Multi-Agent Architecture for Personalized Adaptive Tutoring via Corrective Hybrid Retrieval and Multi-Sink Cognitive Path Planning},
  author={{Anonymous Authors}},
  journal={IEEE Transactions on Learning Technologies},
  year={2026},
  note={Under Double-Blind Peer Review}
}
```

---

## 📜 License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.
