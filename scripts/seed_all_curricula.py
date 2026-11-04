"""
Script: seed_all_curricula.py
=============================
Seeds Neo4j with all 5 new curricula across diverse scientific domains:
  1. Deep Learning Foundations (Stanford CS229)
  2. Database Systems & Storage (CMU 15-445)
  3. Molecular Genetics & Protein Synthesis (OpenStax Bio Ch 15)
  4. Computer Networks & Protocols (Kurose & Ross)
  5. Quantum Computing & Logic Gates (Nielsen & Chuang)

Usage:
    uv run python scripts/seed_all_curricula.py --all
    uv run python scripts/seed_all_curricula.py --domain dl
"""
import os
import sys
import hashlib
import warnings
import logging
import argparse
from dotenv import load_dotenv

warnings.filterwarnings("ignore")
logging.getLogger("neo4j").setLevel(logging.ERROR)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

load_dotenv()
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import fitz  # PyMuPDF
from sentence_transformers import SentenceTransformer
from src.graph.db import Neo4jConnection
from src.ingestion.pdf_pipeline import _chunk_page_text

MODEL_NAME = "all-MiniLM-L6-v2"
BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

# =========================================================================
# DOMAIN CONCEPT SPECIFICATIONS
# =========================================================================
CURRICULA = {
    "dl": {
        "domain": "Deep Learning",
        "pdf_path": os.path.join(BASE_DIR, "cs229-notes-deep_learning.pdf"),
        "max_pages": 25,
        "concepts": [
            {
                "id": "dl-supervised-setup",
                "name": "Supervised Learning and Non-linear Formulations",
                "description": "Training datasets, hypothesis mappings h(x), feature vectors, and non-linear target distributions.",
                "prerequisites": [],
                "domain": "Deep Learning"
            },
            {
                "id": "dl-cost-functions",
                "name": "Loss Surfaces and Cost Formulations",
                "description": "Mean-squared error (MSE), cross-entropy loss, log-likelihood, and empirical risk minimization.",
                "prerequisites": ["dl-supervised-setup"],
                "domain": "Deep Learning"
            },
            {
                "id": "dl-gradient-descent",
                "name": "Gradient Descent and Mini-Batch SGD",
                "description": "Batch gradient descent, stochastic gradient descent, learning rate schedules, and mini-batch sampling.",
                "prerequisites": ["dl-cost-functions"],
                "domain": "Deep Learning"
            },
            {
                "id": "dl-activation-functions",
                "name": "Non-Linear Activation Functions",
                "description": "Rectified Linear Units (ReLU), Sigmoid, hyperbolic tangent (tanh), and addressing vanishing gradient bottlenecks.",
                "prerequisites": ["dl-supervised-setup"],
                "domain": "Deep Learning"
            },
            {
                "id": "dl-multilayer-perceptrons",
                "name": "Multilayer Perceptrons and Hidden Representations",
                "description": "Feedforward neural networks, layer stacking, activation propagation, and universal approximation capabilities.",
                "prerequisites": ["dl-activation-functions"],
                "domain": "Deep Learning"
            },
            {
                "id": "dl-vectorization",
                "name": "Batch Vectorization and Linear Algebra Acceleration",
                "description": "Representing training batches as matrices, broadcasted bias addition, and SIMD hardware acceleration.",
                "prerequisites": ["dl-multilayer-perceptrons"],
                "domain": "Deep Learning"
            },
            {
                "id": "dl-backpropagation",
                "name": "Backpropagation and Computational Graphs",
                "description": "Multivariate calculus chain rule, reverse-mode automatic differentiation, and parameter gradient computation.",
                "prerequisites": ["dl-gradient-descent", "dl-multilayer-perceptrons"],
                "domain": "Deep Learning"
            },
            {
                "id": "dl-regularization",
                "name": "Regularization and Overfitting Mitigation",
                "description": "High bias vs high variance, L2 weight decay, L1 sparsity penalties, and early stopping.",
                "prerequisites": ["dl-backpropagation"],
                "domain": "Deep Learning"
            }
        ]
    },
    "db": {
        "domain": "Database Systems",
        "pdf_path": os.path.join(BASE_DIR, "CMU15445.pdf"),
        "max_pages": 15,
        "concepts": [
            {
                "id": "db-relational-model",
                "name": "Relational Model and Relational Algebra",
                "description": "Tables, attributes, tuples, primary keys, relational projection, selection, and cartesian product joins.",
                "prerequisites": [],
                "domain": "Database Systems"
            },
            {
                "id": "db-storage-hierarchy",
                "name": "Database Memory and Disk Storage Hierarchy",
                "description": "Volatile vs non-volatile memory, disk pages, block sizes, and minimizing random I/O latency.",
                "prerequisites": ["db-relational-model"],
                "domain": "Database Systems"
            },
            {
                "id": "db-page-layout",
                "name": "Slotted-Page Architecture and Record Storage",
                "description": "Slotted-page headers, slot array offsets growing rightwards, tuple records growing leftwards, and record IDs (RID).",
                "prerequisites": ["db-storage-hierarchy"],
                "domain": "Database Systems"
            },
            {
                "id": "db-storage-models",
                "name": "Storage Models: Row Store (NSM) vs Column Store (DSM)",
                "description": "N-ary Storage Model for OLTP transaction writes vs Decomposed Storage Model for OLAP scan analytics.",
                "prerequisites": ["db-page-layout"],
                "domain": "Database Systems"
            },
            {
                "id": "db-buffer-pool",
                "name": "Buffer Pool Manager and Frame Pinning",
                "description": "Buffer pool array of in-memory frames, page table lookup, pin count concurrency, and dirty page tracking.",
                "prerequisites": ["db-storage-hierarchy"],
                "domain": "Database Systems"
            },
            {
                "id": "db-replacement-policies",
                "name": "Buffer Replacement Policies: LRU and CLOCK",
                "description": "Least Recently Used eviction, CLOCK circular scan approximation, sequential scan flooding, and LRU-K.",
                "prerequisites": ["db-buffer-pool"],
                "domain": "Database Systems"
            },
            {
                "id": "db-b-plus-trees",
                "name": "B+ Tree Balanced Index Structures",
                "description": "Self-balancing multi-way search trees, inner guide nodes, sorted doubly-linked leaf nodes, and node split/merge algorithms.",
                "prerequisites": ["db-page-layout"],
                "domain": "Database Systems"
            },
            {
                "id": "db-locks-and-latches",
                "name": "Concurrency Control: Transaction Locks vs Thread Latches",
                "description": "User transaction ACID isolation locks vs low-level multi-threaded memory protection latches (read/write latches).",
                "prerequisites": ["db-b-plus-trees", "db-buffer-pool"],
                "domain": "Database Systems"
            }
        ]
    },
    "bio": {
        "domain": "Molecular Genetics",
        "pdf_path": os.path.join(BASE_DIR, "Chapter 15 - Genes and Proteins.pdf"),
        "max_pages": 25,
        "concepts": [
            {
                "id": "bio-central-dogma",
                "name": "The Central Dogma and Triplet Genetic Code",
                "description": "DNA replication, transcription, translation, codon triplets, reading frames, and degenerate genetic code.",
                "prerequisites": [],
                "domain": "Molecular Genetics"
            },
            {
                "id": "bio-prokaryotic-transcription",
                "name": "Prokaryotic Transcription and Promoters",
                "description": "Promoters (-10 and -35 consensus sequences), RNA polymerase core enzyme, sigma factor, elongation, and termination.",
                "prerequisites": ["bio-central-dogma"],
                "domain": "Molecular Genetics"
            },
            {
                "id": "bio-eukaryotic-transcription",
                "name": "Eukaryotic Transcription and RNA Polymerase II",
                "description": "TATA box, basal transcription factors (TFIID), RNA Polymerase II initiation complex, and pre-mRNA elongation.",
                "prerequisites": ["bio-central-dogma"],
                "domain": "Molecular Genetics"
            },
            {
                "id": "bio-rna-processing",
                "name": "Eukaryotic Pre-mRNA Post-Transcriptional Processing",
                "description": "5' 7-methylguanosine cap addition, 3' polyadenylation (poly-A tail), exonuclease resistance, and nuclear export.",
                "prerequisites": ["bio-eukaryotic-transcription"],
                "domain": "Molecular Genetics"
            },
            {
                "id": "bio-splicing",
                "name": "Spliceosomes, Intron Removal, and Exon Ligation",
                "description": "Introns, exons, spliceosome complexes of snRNAs and snRNPs, lariat formation, and alternative splicing isoforms.",
                "prerequisites": ["bio-rna-processing"],
                "domain": "Molecular Genetics"
            },
            {
                "id": "bio-trna-activation",
                "name": "Transfer RNA and Amino Acid Charging",
                "description": "tRNA cloverleaf structure, anticodon loop, aminoacyl-tRNA synthetase enzymes, and high-energy ester bond formation.",
                "prerequisites": ["bio-central-dogma"],
                "domain": "Molecular Genetics"
            },
            {
                "id": "bio-translation",
                "name": "Ribosomal Translation: Initiation, Elongation, and Release",
                "description": "Small/large ribosomal subunits, A (aminoacyl), P (peptidyl), and E (exit) sites, peptide bond synthesis, and stop codon release factors.",
                "prerequisites": ["bio-splicing", "bio-trna-activation"],
                "domain": "Molecular Genetics"
            },
            {
                "id": "bio-mutations",
                "name": "Genetic Mutation Classifications and Phenotypic Impact",
                "description": "Point mutations, silent (synonymous), missense (conservative/non-conservative), nonsense (premature stop), and indels causing frameshift.",
                "prerequisites": ["bio-translation"],
                "domain": "Molecular Genetics"
            }
        ]
    },
    "net": {
        "domain": "Computer Networks",
        "pdf_path": os.path.join(BASE_DIR, "Kurose_Ross_TOC_8E.pdf"),
        "max_pages": 10,
        "concepts": [
            {
                "id": "net-layering",
                "name": "Layered Network Architecture and Protocol Encapsulation",
                "description": "5-layer Internet protocol stack (Application, Transport, Network, Link, Physical), headers, and packet encapsulation.",
                "prerequisites": [],
                "domain": "Computer Networks"
            },
            {
                "id": "net-application-protocols",
                "name": "Application Layer Protocols: HTTP, DNS, and Web Caching",
                "description": "Client-server architecture, HTTP request/response formats, conditional GET with ETags, cookies, and DNS resolution.",
                "prerequisites": ["net-layering"],
                "domain": "Computer Networks"
            },
            {
                "id": "net-udp-transport",
                "name": "Transport Layer Multiplexing and Connectionless UDP",
                "description": "Port numbers, socket multiplexing, UDP segment format, 16-bit checksum error detection, and low-latency streaming trade-offs.",
                "prerequisites": ["net-layering"],
                "domain": "Computer Networks"
            },
            {
                "id": "net-reliable-transfer",
                "name": "Principles of Reliable Data Transfer (RDT)",
                "description": "Positive acknowledgments (ACKs), sequence numbers, retransmission timers, Stop-and-Wait, Go-Back-N, and Selective Repeat.",
                "prerequisites": ["net-udp-transport"],
                "domain": "Computer Networks"
            },
            {
                "id": "net-tcp-connection",
                "name": "TCP Connection Management and Handshakes",
                "description": "TCP 3-way handshake (SYN, SYN-ACK, ACK), connection teardown (FIN, ACK), and TIME_WAIT state protection.",
                "prerequisites": ["net-reliable-transfer"],
                "domain": "Computer Networks"
            },
            {
                "id": "net-tcp-flow-control",
                "name": "TCP Flow Control and Sliding Windows",
                "description": "Receiver advertised window (rwnd), preventing receiver buffer overflow, and dynamic send-window adjustment.",
                "prerequisites": ["net-tcp-connection"],
                "domain": "Computer Networks"
            },
            {
                "id": "net-tcp-congestion",
                "name": "TCP Congestion Control: Slow Start and AIMD",
                "description": "Congestion window (cwnd), Slow Start exponential ramp-up, Congestion Avoidance linear increase, and Multiplicative Decrease on loss.",
                "prerequisites": ["net-tcp-flow-control"],
                "domain": "Computer Networks"
            },
            {
                "id": "net-network-security",
                "name": "Transport Layer Security (TLS) and Cryptography",
                "description": "Symmetric ciphers (AES), asymmetric key exchange (RSA, Diffie-Hellman), digital certificates (X.509, PKI), and TLS 1.3 handshakes.",
                "prerequisites": ["net-tcp-connection"],
                "domain": "Computer Networks"
            }
        ]
    },
    "qc": {
        "domain": "Quantum Computing",
        "pdf_path": os.path.join(BASE_DIR, "QC10th_quantum_Computing.pdf"),
        "start_page": 28,  # PDF Page 29 (Start of Chapter 1)
        "end_page": 88,    # PDF Page 88 (End of Chapter 1: Fundamental Concepts)
        "concepts": [
            {
                "id": "qc-qubits-superposition",
                "name": "Qubits, State Vectors, and Quantum Superposition",
                "description": "Two-level quantum states in C^2, |0> and |1> computational basis, linear superposition alpha|0> + beta|1>, and Bloch sphere visualization.",
                "prerequisites": [],
                "domain": "Quantum Computing"
            },
            {
                "id": "qc-measurement-collapse",
                "name": "Quantum Measurement and Wave-Function Collapse",
                "description": "Born rule, probability amplitudes |alpha|^2 and |beta|^2, normalization constraint, and irreversible projection collapse.",
                "prerequisites": ["qc-qubits-superposition"],
                "domain": "Quantum Computing"
            },
            {
                "id": "qc-single-qubit-gates",
                "name": "Single-Qubit Unitary Logic Gates",
                "description": "2x2 unitary matrices, Pauli operators (X bit-flip, Z phase-flip, Y), Hadamard gate H, and phase rotation gates (S, T).",
                "prerequisites": ["qc-qubits-superposition"],
                "domain": "Quantum Computing"
            },
            {
                "id": "qc-multi-qubit-systems",
                "name": "Composite Quantum Systems and Tensor Products",
                "description": "Tensor product state spaces C^4, 2-qubit basis states (|00>, |01>, |10>, |11>), and Kronecker matrix products.",
                "prerequisites": ["qc-single-qubit-gates"],
                "domain": "Quantum Computing"
            },
            {
                "id": "qc-entanglement-bell",
                "name": "Quantum Entanglement and Bell State Pairs",
                "description": "Non-separable quantum states, EPR pairs, maximally entangled Bell basis, and non-local quantum correlations.",
                "prerequisites": ["qc-multi-qubit-systems"],
                "domain": "Quantum Computing"
            },
            {
                "id": "qc-controlled-gates",
                "name": "Controlled Quantum Operations and CNOT",
                "description": "Controlled-NOT (CNOT) entangling gate, reversible 2-qubit logic, Toffoli gate, and multi-qubit circuit construction.",
                "prerequisites": ["qc-entanglement-bell"],
                "domain": "Quantum Computing"
            },
            {
                "id": "qc-no-cloning",
                "name": "The No-Cloning Theorem",
                "description": "Mathematical proof using linearity of quantum mechanics showing the impossibility of creating identical copies of an arbitrary unknown quantum state.",
                "prerequisites": ["qc-single-qubit-gates", "qc-measurement-collapse"],
                "domain": "Quantum Computing"
            },
            {
                "id": "qc-quantum-teleportation",
                "name": "Quantum Teleportation Protocol",
                "description": "Transmitting unknown quantum states using a shared Bell state, Bell measurement, and 2 classical bits without violating relativity.",
                "prerequisites": ["qc-entanglement-bell", "qc-controlled-gates", "qc-no-cloning"],
                "domain": "Quantum Computing"
            }
        ]
    }
}


def setup_schema(conn: Neo4jConnection):
    """Ensure vector indexes and uniqueness constraints exist."""
    print("Setting up Neo4j schema & vector indexes...")
    conn.query("CREATE CONSTRAINT concept_id IF NOT EXISTS FOR (c:Concept) REQUIRE c.id IS UNIQUE;")
    conn.query("""
        CREATE VECTOR INDEX concept_embedding IF NOT EXISTS
        FOR (c:Concept) ON (c.embedding)
        OPTIONS {indexConfig: {
          `vector.dimensions`: 384,
          `vector.similarity_function`: 'cosine'
        }}
    """)
    conn.query("""
        CREATE VECTOR INDEX pdf_chunk_embedding IF NOT EXISTS
        FOR (c:PDFChunk) ON (c.embedding)
        OPTIONS {indexConfig: {
          `vector.dimensions`: 384,
          `vector.similarity_function`: 'cosine'
        }}
    """)


def seed_single_domain(domain_key: str, conn: Neo4jConnection, model: SentenceTransformer):
    """Seeds one domain into Neo4j without deleting other domains."""
    spec = CURRICULA[domain_key]
    domain_name = spec["domain"]
    concepts = spec["concepts"]
    pdf_path = spec["pdf_path"]
    max_pages = spec.get("max_pages", 30)

    print(f"\n{'='*60}")
    print(f"  SEEDING DOMAIN: {domain_name} ({len(concepts)} concepts)")
    print(f"{'='*60}")

    # 1. Seed Concept Nodes
    print("Seeding Concept nodes with MiniLM embeddings...")
    for c in concepts:
        text_for_embedding = f"{c['name']}. {c['description']}"
        embedding = model.encode(text_for_embedding).tolist()
        cypher = """
        MERGE (node:Concept {id: $id})
        SET node.name = $name,
            node.description = $description,
            node.domain = $domain,
            node.embedding = $embedding,
            node.updated_at = datetime()
        """
        conn.query(cypher, {
            "id": c["id"],
            "name": c["name"],
            "description": c["description"],
            "domain": c["domain"],
            "embedding": embedding,
        })
        print(f"  [Concept] {c['id']:<28} -> {c['name']}")

    # 2. Seed Prerequisite Edges
    edge_count = 0
    for c in concepts:
        for prereq_id in c.get("prerequisites", []):
            cypher_edge = """
            MATCH (prereq:Concept {id: $prereq_id}), (target:Concept {id: $target_id})
            MERGE (prereq)-[:IS_PREREQUISITE_FOR]->(target)
            """
            conn.query(cypher_edge, {"prereq_id": prereq_id, "target_id": c["id"]})
            edge_count += 1
            print(f"  [Edge] {prereq_id} -> {c['id']}")
    print(f"Seeded {len(concepts)} concepts and {edge_count} prerequisite edges.")

    # 3. Ingest PDF Document and Chunks
    if not os.path.exists(pdf_path):
        print(f"Warning: PDF file not found at {pdf_path}. Skipping chunk ingestion.")
        return

    file_name = os.path.basename(pdf_path)
    with open(pdf_path, "rb") as f:
        file_bytes = f.read()

    file_hash = hashlib.sha256(file_bytes).hexdigest()
    doc_id = f"pdf-{domain_key}-{file_hash[:10]}"

    doc = fitz.open(stream=file_bytes, filetype="pdf")
    start_page = spec.get("start_page", 0)
    end_page = spec.get("end_page", len(doc))
    end_page = min(end_page, len(doc))
    page_indices = list(range(start_page, end_page))
    page_count = len(page_indices)
    print(f"\nIngesting '{file_name}' (PDF Pages {start_page+1} to {end_page}, Total: {page_count} pages)...")

    # Document node
    conn.query("""
        MERGE (d:PDFDocument {id: $id})
        SET d.file_name = $file_name,
            d.domain = $domain,
            d.sha256 = $sha256,
            d.page_count = $page_count,
            d.embedding_model = $embedding_model,
            d.updated_at = datetime(),
            d.created_at = coalesce(d.created_at, datetime())
    """, {
        "id": doc_id,
        "file_name": file_name,
        "domain": domain_name,
        "sha256": file_hash,
        "page_count": page_count,
        "embedding_model": MODEL_NAME,
    })

    total_chunks = 0
    all_chunks_data = []

    for page_idx in page_indices:
        page = doc[page_idx]
        text = page.get_text("text") or ""
        chunks = _chunk_page_text(text, chunk_size=800, overlap=120)
        if not chunks:
            continue

        embeddings = model.encode(chunks)
        for c_idx, (chunk_text, emb) in enumerate(zip(chunks, embeddings), start=1):
            chunk_id = f"{doc_id}-p{page_idx + 1}-c{c_idx}"
            all_chunks_data.append({
                "chunk_id": chunk_id,
                "document_id": doc_id,
                "file_name": file_name,
                "domain": domain_name,
                "page_number": page_idx + 1,
                "chunk_number": c_idx,
                "content": chunk_text,
                "embedding": emb.tolist(),
            })
            total_chunks += 1

    doc.close()

    print(f"Creating {total_chunks} PDFChunk nodes in Neo4j...")
    batch_size = 50
    for i in range(0, len(all_chunks_data), batch_size):
        batch = all_chunks_data[i:i + batch_size]
        conn.query("""
            UNWIND $batch AS c
            MATCH (d:PDFDocument {id: c.document_id})
            MERGE (chunk:PDFChunk {id: c.chunk_id})
            SET chunk.document_id = c.document_id,
                chunk.file_name = c.file_name,
                chunk.domain = c.domain,
                chunk.page_number = c.page_number,
                chunk.chunk_number = c.chunk_number,
                chunk.content = c.content,
                chunk.embedding = c.embedding,
                chunk.updated_at = datetime()
            MERGE (d)-[:HAS_CHUNK]->(chunk)
        """, {"batch": batch})

    print(f"Created {total_chunks} PDFChunk nodes.")

    # 4. Link chunks to domain concepts
    print(f"Linking chunks to relevant {domain_name} concepts...")
    link_count = 0
    for c in concepts:
        cypher_link = """
        CALL db.index.vector.queryNodes('pdf_chunk_embedding', 8, $concept_embedding)
        YIELD node AS chunk, score
        WHERE score >= 0.35 AND chunk.domain = $domain
        MATCH (concept:Concept {id: $concept_id})
        MERGE (chunk)-[r:COVERS_CONCEPT]->(concept)
        SET r.relevance_score = score
        RETURN count(r) AS links
        """
        c_emb = model.encode(f"{c['name']}. {c['description']}").tolist()
        res = conn.query(cypher_link, {
            "concept_embedding": c_emb,
            "concept_id": c["id"],
            "domain": domain_name
        })
        if res:
            link_count += res[0].get("links", 0)

    print(f"Created {link_count} COVERS_CONCEPT semantic links for {domain_name}.")


def main():
    parser = argparse.ArgumentParser(description="Seed new curricula into Neo4j")
    parser.add_argument("--domain", choices=list(CURRICULA.keys()), help="Single domain key to seed (dl, db, bio, net, qc)")
    parser.add_argument("--all", action="store_true", help="Seed all 5 domains")
    args = parser.parse_args()

    if not args.all and not args.domain:
        print("Please specify --domain <name> or --all.")
        print("Available domains: dl, db, bio, net, qc")
        sys.exit(1)

    print("=" * 65)
    print("  KGMASAL — Multi-Curriculum Knowledge Seeder")
    print("=" * 65)

    conn = Neo4jConnection(
        os.getenv("NEO4J_URI", ""),
        os.getenv("NEO4J_USERNAME", ""),
        os.getenv("NEO4J_PASSWORD", ""),
    )
    model = SentenceTransformer(MODEL_NAME)

    setup_schema(conn)

    targets = list(CURRICULA.keys()) if args.all else [args.domain]
    for dom in targets:
        seed_single_domain(dom, conn, model)

    from src.pathing.graph_adapter import GraphAdapter
    GraphAdapter.invalidate_cache()

    c_count = conn.query("MATCH (c:Concept) RETURN count(c) AS count")[0]["count"]
    r_count = conn.query("MATCH ()-[r:IS_PREREQUISITE_FOR]->() RETURN count(r) AS count")[0]["count"]
    ch_count = conn.query("MATCH (ch:PDFChunk) RETURN count(ch) AS count")[0]["count"]
    d_count = conn.query("MATCH (d:PDFDocument) RETURN count(d) AS count")[0]["count"]

    conn.close()

    print("\n" + "=" * 65)
    print("  GLOBAL DATABASE VERIFICATION:")
    print(f"    Total Concepts in Neo4j    : {c_count}")
    print(f"    Total Prerequisite edges   : {r_count}")
    print(f"    Total PDF Documents        : {d_count}")
    print(f"    Total PDF Chunks indexed   : {ch_count}")
    print("=" * 65)
    print("  Seeding completed successfully!")


if __name__ == "__main__":
    main()

