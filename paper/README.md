# KGMASAL: IEEE Research Paper & Technical Report

This directory contains the complete, publication-grade LaTeX source files and bibliographic database for the research paper:

> **KGMASAL: A Dynamic Knowledge-Graph-Grounded Multi-Agent Architecture for Personalized Adaptive Tutoring via Corrective Hybrid Retrieval and Multi-Sink Cognitive Path Planning**

---

## 📄 File Manifest

| File | Description |
|:---|:---|
| `KGMASAL_IEEE_Report.tex` | Complete IEEE Transactions/Conference style LaTeX source code with embedded native TikZ vector diagrams, mathematical formulations, algorithms, and benchmark tables. |
| `references.bib` | Comprehensive BibTeX database containing 25+ academic citations spanning Intelligent Tutoring Systems, Knowledge Tracing, GraphRAG, Multi-Agent Systems, Cognitive Load Theory, and Neural IR. |

---

## 🎨 Embedded Vector Diagrams (Native TikZ)

The paper includes four publication-quality vector diagrams rendered entirely in TikZ (requiring zero external raster image dependencies):

1. **Figure 1 (System Architecture):** Three-phase pipeline showing Client Ingestion, Stateful Multi-Agent LangGraph Orchestration ($\mathcal{A}_{\text{router}}, \mathcal{A}_{\text{diag}}, \mathcal{A}_{\text{plan}}, \mathcal{A}_{\text{tutor}}$), Dynamic Neo4j Knowledge Graph, and MongoDB Session Persistence.
2. **Figure 2 (Dynamic Knowledge Graph):** Operating Systems prerequisite dependency network with real-time cognitive mastery states (Mastered $\mu \ge 0.8$, Partial $0.5 \le \mu < 0.8$, Misconception/Weak $\mu < 0.5$, Unlearned $\mu = 0.0$).
3. **Figure 3 (CH-RAG Retrieval Pipeline):** Five-stage Corrective Hybrid Retrieval workflow illustrating HyDE query transformation, dual-channel vector-graph retrieval, calibrated structure reranking, protected contextual compression ($\tau \ge 250$), and CRAG confidence self-correction.
4. **Figure 4 (MSMS-CPO Planning Space):** Directed acyclic graph showing Mastered Sources ($\mathcal{S}$), Weak Sinks ($\mathcal{W}$), intermediate shared concept traversal, and greedy set cover resolution under cognitive load cost constraints.

---

## 🛠️ How to Compile

### Option 1: Overleaf (Recommended)
1. Zip the `paper/` folder containing `KGMASAL_IEEE_Report.tex` and `references.bib`.
2. Go to [Overleaf](https://www.overleaf.com/) and click **New Project** $\to$ **Upload Project**.
3. Select the zip file. Overleaf will automatically detect `IEEEtran` and compile cleanly with `pdfLaTeX` or `XeLaTeX`.

### Option 2: Local LaTeX Installation (MikTeX / TeXLive)
Open a terminal in this directory and execute standard IEEE compilation commands:

```bash
pdflatex KGMASAL_IEEE_Report.tex
bibtex KGMASAL_IEEE_Report
pdflatex KGMASAL_IEEE_Report.tex
pdflatex KGMASAL_IEEE_Report.tex
```

---

## 🎓 Curricular Suitability Envelope: What is this System "Perfect" For?

The paper formalizes that KGMASAL is **not** an OS/API-only tool; rather, Operating Systems and REST API Design serve as **representative topological archetypes**:
* **Operating Systems (OSTEP):** Represents the *Deep Vertical Hierarchical Archetype* (linear, deep dependency chains like Computer Architecture $\to$ CPU Virtualization $\to$ Processes $\to$ Scheduling).
* **RESTful API Design:** Represents the *Modular Horizontal Specification Archetype* (wide branching, strict contract constraints like HTTP Methods, Idempotency, Status Codes, Caching).

### Core Criteria for Ideal Curricula:
1. **DAG-Conformant Prerequisite Density:** Subjects where topics strictly build on prior concepts (STEM, Engineering, Computer Science, Mathematics, Physics, Chemistry).
2. **Discrete, Attributable Misconception Space:** Domains where student errors stem from specific false conceptual assumptions rather than subjective ambiguity.
3. **Multi-Sink Remedial Deficits:** Complex curricula where students possess multiple scattered knowledge gaps that require minimal-cost, de-duplicated path planning (MSMS).
4. **Authoritative Reference Grounding:** Spec-driven or textbook-backed subjects where factual accuracy is essential and hallucinations carry severe penalties.

---

## 📊 Summary of Benchmark Results Reported

All metrics reflect genuine empirical evaluations across both independent curricula (**Operating Systems Principles** and **RESTful API Design**):

### 1. Router Agent Performance
- **Operating Systems:** Accuracy **98.00\%** (+20.00\% over baseline), Weighted F1 **0.9799**, Cohen's Kappa $\kappa = \mathbf{0.9580}$ (Near-perfect agreement).
- **REST API Design:** Accuracy **88.00\%** (+18.00\% over baseline), Weighted F1 **0.8788**, Cohen's Kappa $\kappa = \mathbf{0.7458}$ (Substantial agreement).

### 2. Diagnostic Misconception Attribution
- **Operating Systems:** Accuracy **93.33\%**, F1 **0.9375**, Concept Attribution Accuracy **80.00\%** (+53.33\% over baseline).
- **REST API Design:** Accuracy **83.33\%**, F1 **0.8148**, Concept Attribution Accuracy **81.82\%** (+61.82\% over baseline).

### 3. Curricular Path Planning (MSMS-CPO)
- **PathSim:** **1.0000** (OS) and **0.6222** (API).
- **Prerequisite Integrity:** **100\%** (Zero prerequisite violations across all evaluated paths).
- **Sink Coverage:** **100\%** (All knowledge deficits resolved).
- **Path Efficiency:** **1.1667** (Efficient de-duplication of intermediate prerequisite concepts).

### 4. RAGAS Retrieval & Generation Ablation
- **Faithfulness:** **0.7604** (OS, +30.5\% absolute gain over fragmented baseline).
- **Context Precision:** **0.6250** (API, +30.0\% gain over uncalibrated baseline).
- **Answer Relevancy:** **0.9148** (OS) and **0.7864** (API).
- **Answer Correctness:** **0.4867** (OS) and **0.3917** (API).

