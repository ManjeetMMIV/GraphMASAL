from __future__ import annotations

import re
from typing import Optional

from langchain_core.messages import SystemMessage, HumanMessage, AIMessage

from src.agents.llm import get_chat_model
from src.agents.state import AgentState
from src.agents.tools import record_misconception_tool, hybrid_retrieval_tool, _managed_connection
from src.mastery.store import UnknownConceptError
from src.mastery.tracker import SEVERITIES, Observation

_CONCEPTS_CACHE: Optional[list[dict]] = None

# Aliases and subtopics mapping to canonical KG concept IDs
_CONCEPT_ALIASES = {
    # REST API Domain
    "put": "http-methods",
    "patch": "http-methods",
    "get": "http-methods",
    "post": "http-methods",
    "delete": "http-methods",
    "http-method": "http-methods",
    "http-methods": "http-methods",
    "idempotency": "http-methods",
    "restful-api-design": "resource-naming",
    "resource-naming": "resource-naming",
    "uri-design": "resource-naming",
    "naming": "resource-naming",
    "endpoint-naming": "resource-naming",
    "status-codes": "status-codes-and-errors",
    "status-codes-and-errors": "status-codes-and-errors",
    "error-handling": "status-codes-and-errors",
    "rfc-9457": "status-codes-and-errors",
    "401": "status-codes-and-errors",
    "403": "status-codes-and-errors",
    "payload-design": "request-response-design",
    "request-response-design": "request-response-design",
    "json-styling": "request-response-design",
    "monetary-values": "request-response-design",
    "money": "request-response-design",
    "pagination": "pagination-and-filtering",
    "pagination-and-filtering": "pagination-and-filtering",
    "cursor-pagination": "pagination-and-filtering",
    "offset-pagination": "pagination-and-filtering",
    "idempotency-keys": "idempotency-and-retries",
    "idempotency-and-retries": "idempotency-and-retries",
    "retries": "idempotency-and-retries",
    "caching": "caching-and-etags",
    "caching-and-etags": "caching-and-etags",
    "etags": "caching-and-etags",
    "optimistic-locking": "caching-and-etags",
    "long-running-jobs": "long-running-jobs",
    "webhooks": "long-running-jobs",
    "async-operations": "long-running-jobs",
    "api-security": "api-security",
    "jwt": "api-security",
    "auth": "api-security",
    "cors": "api-security",
    "bola": "api-security",
    "streaming": "ai-and-streaming-apis",
    "ai-and-streaming-apis": "ai-and-streaming-apis",
    "sse": "ai-and-streaming-apis",
    "api-architectures": "api-architectures",
    "graphql": "api-architectures",
    "grpc": "api-architectures",
    # OS Domain
    "architecture": "computer-architecture",
    "computer-architecture": "computer-architecture",
    "hardware": "computer-architecture",
    "cpu": "cpu-virtualization",
    "cpu-virtualization": "cpu-virtualization",
    "process": "processes",
    "processes": "processes",
    "fork": "processes",
    "thread": "threads",
    "threads": "threads",
    "concurrency": "concurrency",
    "concurrency-and-threads": "concurrency",
    "scheduler": "scheduling",
    "scheduling": "scheduling",
    "round-robin": "scheduling",
    "mlfq": "scheduling",
    "virtual-memory": "memory-virtualization",
    "memory-virtualization": "memory-virtualization",
    "memory": "memory-virtualization",
    "page": "paging",
    "pages": "paging",
    "paging": "paging",
    "tlb": "paging",
    "lock": "locks",
    "locks": "locks",
    "mutex": "locks",
    "spinlock": "locks",
    "persistence": "persistence",
    "persistent": "persistence",
    "file": "file-systems",
    "files": "file-systems",
    "file-system": "file-systems",
    "file-systems": "file-systems",
    "inode": "file-systems",
    "inodes": "file-systems",
    "data-integrity": "data-integrity",
    "integrity": "data-integrity",
    "checksum": "data-integrity",
    "checksums": "data-integrity",
    "raid": "data-integrity",
    # Deep Learning Domain
    "supervised-learning": "dl-supervised-setup",
    "supervised-setup": "dl-supervised-setup",
    "dl-supervised-setup": "dl-supervised-setup",
    "cost-functions": "dl-cost-functions",
    "loss-functions": "dl-cost-functions",
    "dl-cost-functions": "dl-cost-functions",
    "gradient-descent": "dl-gradient-descent",
    "sgd": "dl-gradient-descent",
    "dl-gradient-descent": "dl-gradient-descent",
    "activation-functions": "dl-activation-functions",
    "relu": "dl-activation-functions",
    "sigmoid": "dl-activation-functions",
    "dl-activation-functions": "dl-activation-functions",
    "multilayer-perceptrons": "dl-multilayer-perceptrons",
    "mlp": "dl-multilayer-perceptrons",
    "dl-multilayer-perceptrons": "dl-multilayer-perceptrons",
    "vectorization": "dl-vectorization",
    "batch-vectorization": "dl-vectorization",
    "dl-vectorization": "dl-vectorization",
    "backpropagation": "dl-backpropagation",
    "backprop": "dl-backpropagation",
    "dl-backpropagation": "dl-backpropagation",
    "regularization": "dl-regularization",
    "overfitting": "dl-regularization",
    "dl-regularization": "dl-regularization",
    # Database Systems Domain
    "relational-model": "db-relational-model",
    "relational-algebra": "db-relational-model",
    "db-relational-model": "db-relational-model",
    "storage-hierarchy": "db-storage-hierarchy",
    "db-storage-hierarchy": "db-storage-hierarchy",
    "page-layout": "db-page-layout",
    "slotted-page": "db-page-layout",
    "db-page-layout": "db-page-layout",
    "storage-models": "db-storage-models",
    "row-store": "db-storage-models",
    "column-store": "db-storage-models",
    "db-storage-models": "db-storage-models",
    "buffer-pool": "db-buffer-pool",
    "db-buffer-pool": "db-buffer-pool",
    "replacement-policies": "db-replacement-policies",
    "lru": "db-replacement-policies",
    "clock": "db-replacement-policies",
    "db-replacement-policies": "db-replacement-policies",
    "b-plus-trees": "db-b-plus-trees",
    "b-tree": "db-b-plus-trees",
    "bplus-trees": "db-b-plus-trees",
    "db-b-plus-trees": "db-b-plus-trees",
    "locks-and-latches": "db-locks-and-latches",
    "latches": "db-locks-and-latches",
    "db-locks-and-latches": "db-locks-and-latches",
    # Molecular Genetics Domain
    "central-dogma": "bio-central-dogma",
    "genetic-code": "bio-central-dogma",
    "bio-central-dogma": "bio-central-dogma",
    "prokaryotic-transcription": "bio-prokaryotic-transcription",
    "bio-prokaryotic-transcription": "bio-prokaryotic-transcription",
    "eukaryotic-transcription": "bio-eukaryotic-transcription",
    "rna-polymerase-ii": "bio-eukaryotic-transcription",
    "bio-eukaryotic-transcription": "bio-eukaryotic-transcription",
    "rna-processing": "bio-rna-processing",
    "pre-mrna-processing": "bio-rna-processing",
    "bio-rna-processing": "bio-rna-processing",
    "splicing": "bio-splicing",
    "spliceosome": "bio-splicing",
    "bio-splicing": "bio-splicing",
    "trna-activation": "bio-trna-activation",
    "trna": "bio-trna-activation",
    "aminoacyl-trna": "bio-trna-activation",
    "bio-trna-activation": "bio-trna-activation",
    "translation": "bio-translation",
    "ribosomal-translation": "bio-translation",
    "bio-translation": "bio-translation",
    "mutations": "bio-mutations",
    "genetic-mutations": "bio-mutations",
    "bio-mutations": "bio-mutations",
    # Computer Networks Domain
    "layering": "net-layering",
    "layered-architecture": "net-layering",
    "net-layering": "net-layering",
    "application-protocols": "net-application-protocols",
    "http-dns": "net-application-protocols",
    "net-application-protocols": "net-application-protocols",
    "udp-transport": "net-udp-transport",
    "udp": "net-udp-transport",
    "net-udp-transport": "net-udp-transport",
    "reliable-transfer": "net-reliable-transfer",
    "rdt": "net-reliable-transfer",
    "net-reliable-transfer": "net-reliable-transfer",
    "tcp-connection": "net-tcp-connection",
    "tcp-handshake": "net-tcp-connection",
    "net-tcp-connection": "net-tcp-connection",
    "tcp-flow-control": "net-tcp-flow-control",
    "flow-control": "net-tcp-flow-control",
    "net-tcp-flow-control": "net-tcp-flow-control",
    "tcp-congestion": "net-tcp-congestion",
    "congestion-control": "net-tcp-congestion",
    "net-tcp-congestion": "net-tcp-congestion",
    "network-security": "net-network-security",
    "tls": "net-network-security",
    "tls-cryptography": "net-network-security",
    "net-network-security": "net-network-security",
    # Quantum Computing Domain
    "qubits-superposition": "qc-qubits-superposition",
    "superposition": "qc-qubits-superposition",
    "qc-qubits-superposition": "qc-qubits-superposition",
    "measurement-collapse": "qc-measurement-collapse",
    "wavefunction-collapse": "qc-measurement-collapse",
    "qc-measurement-collapse": "qc-measurement-collapse",
    "single-qubit-gates": "qc-single-qubit-gates",
    "pauli-gates": "qc-single-qubit-gates",
    "hadamard": "qc-single-qubit-gates",
    "qc-single-qubit-gates": "qc-single-qubit-gates",
    "multi-qubit-systems": "qc-multi-qubit-systems",
    "tensor-products": "qc-multi-qubit-systems",
    "qc-multi-qubit-systems": "qc-multi-qubit-systems",
    "entanglement-bell": "qc-entanglement-bell",
    "bell-states": "qc-entanglement-bell",
    "entanglement": "qc-entanglement-bell",
    "qc-entanglement-bell": "qc-entanglement-bell",
    "controlled-gates": "qc-controlled-gates",
    "cnot": "qc-controlled-gates",
    "qc-controlled-gates": "qc-controlled-gates",
    "no-cloning": "qc-no-cloning",
    "no-cloning-theorem": "qc-no-cloning",
    "qc-no-cloning": "qc-no-cloning",
    "quantum-teleportation": "qc-quantum-teleportation",
    "teleportation": "qc-quantum-teleportation",
    "qc-quantum-teleportation": "qc-quantum-teleportation",
}


def _get_concepts_list() -> list[dict]:
    try:
        from src.agents.tools import _managed_connection
        with _managed_connection() as conn:
            records = conn.query("MATCH (c:Concept) RETURN c.id AS id, c.name AS name, c.description AS desc ORDER BY c.id")
            if records:
                return [{"id": r["id"], "name": r["name"], "desc": r.get("desc", "") or ""} for r in records]
    except Exception:
        pass

    # Fallback to union of both curricula
    return [
        {"id": "http-methods", "name": "HTTP Methods and Idempotency", "desc": "Semantics of GET, POST, PUT, PATCH, DELETE"},
        {"id": "resource-naming", "name": "Resource Naming and URI Design", "desc": "Plural nouns, kebab-case, no verbs"},
        {"id": "status-codes-and-errors", "name": "HTTP Status Codes and Error Handling", "desc": "200, 201, 204, 400, 401, 403, 404, 422, 500, RFC 9457"},
        {"id": "request-response-design", "name": "Request and Response Payload Design", "desc": "JSON styling, ISO 8601, money in minor units (cents)"},
        {"id": "pagination-and-filtering", "name": "Pagination, Filtering, and Sorting", "desc": "Offset vs cursor pagination trade-offs"},
        {"id": "idempotency-and-retries", "name": "Idempotency Keys and Safe Retries", "desc": "Idempotency-Key headers for safe POST retries"},
        {"id": "caching-and-etags", "name": "HTTP Caching and Optimistic Locking", "desc": "ETags, If-None-Match (304), If-Match (412)"},
        {"id": "long-running-jobs", "name": "Asynchronous Operations and Webhooks", "desc": "202 Accepted, polling /jobs/{id}, signed webhooks"},
        {"id": "api-security", "name": "API Authentication, Authorization, and Security", "desc": "Auth, OWASP, preventing BOLA, JWT pitfalls, CORS"},
        {"id": "ai-and-streaming-apis", "name": "AI APIs and Event Streaming", "desc": "Server-Sent Events (SSE) text/event-stream"},
        {"id": "api-architectures", "name": "API Architecture Comparison and Testing", "desc": "REST vs GraphQL vs gRPC"},
        {"id": "computer-architecture", "name": "Computer Architecture", "desc": "CPU, RAM, I/O, storage hierarchy"},
        {"id": "cpu-virtualization", "name": "CPU Virtualization", "desc": "Time-sharing the physical CPU among processes"},
        {"id": "processes", "name": "Processes", "desc": "Process abstraction, address spaces, fork"},
        {"id": "scheduling", "name": "Process Scheduling", "desc": "FIFO, SJF, RR, MLFQ scheduling algorithms"},
        {"id": "memory-virtualization", "name": "Memory Virtualization", "desc": "Virtual address space, address translation"},
        {"id": "paging", "name": "Paging", "desc": "Fixed-size pages, page tables, TLB"},
        {"id": "concurrency", "name": "Concurrency", "desc": "Concurrent execution, synchronization challenges"},
        {"id": "threads", "name": "Threads", "desc": "Execution units within a process, shared heap, private stack"},
        {"id": "locks", "name": "Locks", "desc": "Mutual exclusion, spinlocks, mutexes, preventing race conditions"},
        {"id": "persistence", "name": "Persistence", "desc": "Non-volatile storage devices, saving data across restarts"},
        {"id": "file-systems", "name": "File Systems", "desc": "Inodes, directories, file organization, block pointers"},
        {"id": "data-integrity", "name": "Data Integrity and Protection", "desc": "Checksums, RAID redundancy, crash recovery"},
        # Deep Learning
        {"id": "dl-supervised-setup", "name": "Supervised Learning Setup", "desc": "Training sets, hypothesis mappings h(x), feature vectors"},
        {"id": "dl-cost-functions", "name": "Cost Formulations & Loss Surfaces", "desc": "MSE, cross-entropy, empirical risk minimization"},
        {"id": "dl-gradient-descent", "name": "Gradient Descent & Mini-Batch SGD", "desc": "SGD, learning rate schedules, mini-batch sampling"},
        {"id": "dl-activation-functions", "name": "Non-Linear Activation Functions", "desc": "ReLU, Sigmoid, tanh, vanishing gradient"},
        {"id": "dl-multilayer-perceptrons", "name": "Multilayer Perceptrons & Hidden Layers", "desc": "Feedforward neural networks, layer stacking"},
        {"id": "dl-vectorization", "name": "Batch Vectorization & Linear Algebra", "desc": "Matrix batches, broadcasted bias, SIMD acceleration"},
        {"id": "dl-backpropagation", "name": "Backpropagation & Computational Graphs", "desc": "Chain rule, reverse-mode autodiff, parameter gradients"},
        {"id": "dl-regularization", "name": "Regularization & Overfitting Mitigation", "desc": "L2 weight decay, L1 penalties, early stopping"},
        # Database Systems
        {"id": "db-relational-model", "name": "Relational Model & Relational Algebra", "desc": "Tables, tuples, primary keys, projection, selection, joins"},
        {"id": "db-storage-hierarchy", "name": "Database Memory & Disk Storage", "desc": "Volatile vs non-volatile, disk pages, minimizing I/O"},
        {"id": "db-page-layout", "name": "Slotted-Page Architecture & Record Storage", "desc": "Page headers, slot array offsets, tuple records, RID"},
        {"id": "db-storage-models", "name": "Storage Models: Row (NSM) vs Column (DSM)", "desc": "Row-store for OLTP vs Column-store for OLAP"},
        {"id": "db-buffer-pool", "name": "Buffer Pool Manager & Frame Pinning", "desc": "Buffer frames, page table, pin count concurrency, dirty pages"},
        {"id": "db-replacement-policies", "name": "Buffer Replacement Policies: LRU & CLOCK", "desc": "LRU eviction, CLOCK circular scan, scan flooding"},
        {"id": "db-b-plus-trees", "name": "B+ Tree Balanced Index Structures", "desc": "Multi-way search trees, inner guide nodes, sorted leaf nodes"},
        {"id": "db-locks-and-latches", "name": "Concurrency Control: Locks vs Latches", "desc": "ACID isolation locks vs low-level memory protection latches"},
        # Molecular Genetics
        {"id": "bio-central-dogma", "name": "The Central Dogma & Genetic Code", "desc": "Replication, transcription, translation, codon triplets"},
        {"id": "bio-prokaryotic-transcription", "name": "Prokaryotic Transcription & Promoters", "desc": "-10 and -35 sequences, RNA polymerase, sigma factor"},
        {"id": "bio-eukaryotic-transcription", "name": "Eukaryotic Transcription & RNA Pol II", "desc": "TATA box, basal transcription factors, Pol II complex"},
        {"id": "bio-rna-processing", "name": "Pre-mRNA Post-Transcriptional Processing", "desc": "5' cap addition, 3' polyadenylation, exonuclease resistance"},
        {"id": "bio-splicing", "name": "Spliceosomes, Introns & Exons", "desc": "Spliceosome complexes, lariat formation, alternative splicing"},
        {"id": "bio-trna-activation", "name": "tRNA & Aminoacyl Charging", "desc": "tRNA cloverleaf, anticodon loop, aminoacyl-tRNA synthetase"},
        {"id": "bio-translation", "name": "Ribosomal Translation: Initiation, Elongation", "desc": "Ribosomal subunits, A, P, E sites, peptide bonds, release factors"},
        {"id": "bio-mutations", "name": "Genetic Mutation Classifications", "desc": "Silent, missense, nonsense mutations, indels, frameshifts"},
        # Computer Networks
        {"id": "net-layering", "name": "Layered Network Architecture & Encapsulation", "desc": "5-layer Internet stack, headers, packet encapsulation"},
        {"id": "net-application-protocols", "name": "Application Protocols: HTTP, DNS", "desc": "Client-server, HTTP request/response, ETags, DNS"},
        {"id": "net-udp-transport", "name": "Multiplexing & Connectionless UDP", "desc": "Port numbers, socket multiplexing, UDP segment, checksum"},
        {"id": "net-reliable-transfer", "name": "Principles of Reliable Data Transfer", "desc": "ACKs, sequence numbers, timers, Go-Back-N, Selective Repeat"},
        {"id": "net-tcp-connection", "name": "TCP Connection Management & Handshake", "desc": "3-way handshake (SYN, SYN-ACK, ACK), teardown, TIME_WAIT"},
        {"id": "net-tcp-flow-control", "name": "TCP Flow Control & Sliding Windows", "desc": "Receiver advertised window (rwnd), buffer overflow prevention"},
        {"id": "net-tcp-congestion", "name": "TCP Congestion Control: Slow Start & AIMD", "desc": "Congestion window (cwnd), Slow Start, linear increase, AIMD"},
        {"id": "net-network-security", "name": "Transport Layer Security (TLS)", "desc": "Symmetric ciphers, asymmetric key exchange, certificates, TLS 1.3"},
        # Quantum Computing
        {"id": "qc-qubits-superposition", "name": "Qubits, State Vectors & Superposition", "desc": "Two-level quantum states, |0> and |1>, Bloch sphere"},
        {"id": "qc-measurement-collapse", "name": "Quantum Measurement & Wavefunction Collapse", "desc": "Born rule, probability amplitudes, projection collapse"},
        {"id": "qc-single-qubit-gates", "name": "Single-Qubit Unitary Logic Gates", "desc": "2x2 unitary matrices, Pauli X, Y, Z, Hadamard H, phase S, T"},
        {"id": "qc-multi-qubit-systems", "name": "Composite Systems & Tensor Products", "desc": "Tensor product states, |00>, |01>, |10>, |11>, Kronecker products"},
        {"id": "qc-entanglement-bell", "name": "Quantum Entanglement & Bell State Pairs", "desc": "EPR pairs, maximally entangled Bell basis, non-local correlations"},
        {"id": "qc-controlled-gates", "name": "Controlled Operations & CNOT Gate", "desc": "Controlled-NOT (CNOT), Toffoli gate, multi-qubit circuits"},
        {"id": "qc-no-cloning", "name": "The No-Cloning Theorem", "desc": "Impossibility of creating identical copies of arbitrary unknown quantum state"},
        {"id": "qc-quantum-teleportation", "name": "Quantum Teleportation Protocol", "desc": "Transmitting unknown states using Bell pair, Bell measurement, classical bits"},
    ]
    return _CONCEPTS_CACHE


def _normalize_concept_id(raw_id: str) -> str:
    cleaned = re.sub(r"[^a-z0-9\-]", "", raw_id.strip().lower().replace(" ", "-"))
    if cleaned in _CONCEPT_ALIASES:
        return _CONCEPT_ALIASES[cleaned]
    for alias, canonical in _CONCEPT_ALIASES.items():
        if alias in cleaned or cleaned in alias:
            return canonical
    return cleaned


def diagnoser_node(state: AgentState):
    """
    The Diagnoser Agent.
    Analyzes the user's input to determine if they are struggling with a concept
    or asserting a fundamental misconception.
    """
    print("\n--- [Diagnoser Agent] Executing ---")

    llm = get_chat_model(temperature=0)
    llm_with_tools = llm.bind_tools([record_misconception_tool])

    concepts = _get_concepts_list()
    concept_list_text = "\n".join(f"  - `{c['id']}`: {c['name']} ({c.get('desc', '')})" for c in concepts)

    system_prompt = f"""You are the Diagnostic Engine of an AI Tutor.
The student's ID is: {state['student_id']}.

Your sole job is to detect whether the student is expressing a fundamental misconception or severe misunderstanding about a computer science concept.

## Known Knowledge Graph Concepts (USE THESE EXACT IDs):
{concept_list_text}

## Classification Rules:
1. **Misconception (Invoke `record_misconception_tool`)**:
   - The student states a factual falsehood, anti-pattern, or false assumption as if it were true.
   - Examples of misconceptions:
     * "I want to update just one field so I should use PUT" -> `http-methods`
     * "To get active orders I should create GET /getOrders" -> `resource-naming`
     * "If validation fails I return 200 OK with error in body" -> `status-codes-and-errors`
     * "Store price as float in JSON body" -> `request-response-design`
     * "CPU executes programs directly from hard drive" -> `computer-architecture`
     * "Child process shares same memory space as parent after fork" -> `processes`
     * "Round robin guarantees shortest jobs finish first" -> `scheduling`
     * "Paging suffers from external fragmentation" -> `paging`
     * "On multi-core, no need to worry about race conditions" -> `concurrency-and-threads`

2. **NOT a Misconception (DO NOT invoke any tool)**:
   - The student asks a question ("How should I...", "What is the difference between...", "Why does...").
   - The student expresses uncertainty or asks for advice without asserting an error ("Should I use cursor pagination?").
   - The student states a factually correct statement ("PUT replaces the entire resource", "GET is idempotent", "Virtual memory translates virtual addresses").

## Severity (required whenever you record a misconception):
- `minor`: a careless slip or a local inaccuracy in an otherwise sound statement (e.g. right idea, one wrong detail or number).
- `moderate`: a clear misconception about one aspect of the concept (e.g. "use PUT to update just one field").
- `severe`: a claim that contradicts the concept's core definition or a fundamental principle (e.g. "the CPU executes programs directly from the hard drive").

## Action:
- If and ONLY IF a misconception is asserted, invoke `record_misconception_tool(student_id='{state['student_id']}', concept_id='<EXACT_ID_FROM_LIST>', severity='<minor|moderate|severe>')`.
- If NO misconception is present, output a brief explanation without calling any tools."""

    messages = [SystemMessage(content=system_prompt)]
    for turn in state.get("chat_history", []):
        if turn.get("role") == "user":
            messages.append(HumanMessage(content=turn["content"]))
        elif turn.get("role") == "assistant":
            messages.append(AIMessage(content=turn["content"]))
    messages.append(HumanMessage(content=state["user_input"]))

    response = llm_with_tools.invoke(messages)

    misconception_detected = False
    affected_concepts = []
    flagged_concepts = []
    severity_by_concept: dict = {}
    mastery_write_errors = []

    if response.tool_calls:
        print(f"Diagnoser invoked {len(response.tool_calls)} tools.")
        for tool_call in response.tool_calls:
            args = tool_call.get("args", {})
            raw_concept = args.get("concept_id") or args.get("concept") or args.get("query") or ""
            concept_id = _normalize_concept_id(raw_concept)

            if concept_id:
                # Validates the severity (a missing or unknown value raises; nothing is written).
                severity = Observation.misconception(args.get("severity")).severity
                if concept_id not in flagged_concepts:
                    flagged_concepts.append(concept_id)
                # One observation per concept per message: the most severe flag wins, so a
                # duplicated tool call cannot count the same statement twice.
                previous = severity_by_concept.get(concept_id)
                if previous is None or SEVERITIES.index(severity) > SEVERITIES.index(previous):
                    severity_by_concept[concept_id] = severity
                print(f"Diagnoser identified misconception on: {concept_id} ({severity.value})")

        for concept_id in flagged_concepts:
            try:
                record_misconception_tool.invoke({
                    "student_id": state["student_id"],
                    "concept_id": concept_id,
                    "severity": severity_by_concept[concept_id].value,
                })
            except UnknownConceptError as exc:
                # The LLM named a concept the graph does not have: skip this write, surface it in
                # the turn state, and keep the turn going. Every other error propagates.
                print(f"Diagnoser: WARNING mastery not recorded: {exc}")
                mastery_write_errors.append({"agent": "Diagnoser", "concept_id": concept_id, "error": str(exc)})
            else:
                # Only a recorded concept counts as affected, so the Planner and the Tutor (whose
                # prompt says the estimate "has been lowered") never act on a rejected id.
                affected_concepts.append(concept_id)
        misconception_detected = bool(affected_concepts)
    else:
        print("Diagnoser: No misconceptions detected.")

    return {
        "misconception_detected": misconception_detected,
        "affected_concepts": affected_concepts,
        "mastery_write_errors": mastery_write_errors,
    }

