"""
Evaluation 3 (Multi-Domain): PathSim + MSMS Ablation across all 5 new curricula
================================================================================
Compares MSMS Optimizer vs BFS Baseline across:
  - Deep Learning (dl)
  - Database Systems (db)
  - Molecular Genetics (bio)
  - Computer Networks (net)
  - Quantum Computing (qc)

Usage:
    uv run python tests/eval_pathsim_multi.py --domain dl
    uv run python tests/eval_pathsim_multi.py --all
"""
import os
import sys
import json
import logging
import warnings
import argparse
from dotenv import load_dotenv

import networkx as nx

warnings.filterwarnings("ignore")
logging.getLogger("neo4j").setLevel(logging.ERROR)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

load_dotenv()
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.graph.db import Neo4jConnection
from src.graph.student import StudentManager
from src.pathing.graph_adapter import GraphAdapter
from src.pathing.state import StateModeler
from src.pathing.msms import MSMSOptimizer
from src.evaluation.pathsim import compute_pathsim

DATA_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "data"))

DOMAIN_SCENARIOS = {
    "dl": {
        "domain_name": "Deep Learning",
        "scenarios": {
            "optimization_path": {
                "description": "Student knows Supervised Setup -> wants to master Gradient Descent",
                "known": {"dl-supervised-setup": 0.95},
                "target_sink": "dl-gradient-descent",
                "expert_path": ["dl-supervised-setup", "dl-cost-functions", "dl-gradient-descent"],
            },
            "backprop_path": {
                "description": "Student knows Activation Functions -> wants to master Backpropagation",
                "known": {"dl-activation-functions": 0.95, "dl-supervised-setup": 0.95},
                "target_sink": "dl-backpropagation",
                "expert_path": ["dl-activation-functions", "dl-multilayer-perceptrons", "dl-backpropagation"],
            },
            "regularization_path": {
                "description": "Student knows Backprop -> wants to master Regularization",
                "known": {"dl-backpropagation": 0.95, "dl-supervised-setup": 0.95},
                "target_sink": "dl-regularization",
                "expert_path": ["dl-backpropagation", "dl-regularization"],
            }
        }
    },
    "db": {
        "domain_name": "Database Systems",
        "scenarios": {
            "slotted_page_path": {
                "description": "Student knows Relational Model -> wants to learn Page Layout",
                "known": {"db-relational-model": 0.95},
                "target_sink": "db-page-layout",
                "expert_path": ["db-relational-model", "db-storage-hierarchy", "db-page-layout"],
            },
            "b_plus_tree_path": {
                "description": "Student knows Page Layout -> wants to learn B+ Trees",
                "known": {"db-relational-model": 0.95, "db-page-layout": 0.95},
                "target_sink": "db-b-plus-trees",
                "expert_path": ["db-page-layout", "db-b-plus-trees"],
            },
            "buffer_replacement_path": {
                "description": "Student knows Storage Hierarchy -> wants to learn Buffer Replacement",
                "known": {"db-storage-hierarchy": 0.95},
                "target_sink": "db-replacement-policies",
                "expert_path": ["db-storage-hierarchy", "db-buffer-pool", "db-replacement-policies"],
            }
        }
    },
    "bio": {
        "domain_name": "Molecular Genetics",
        "scenarios": {
            "splicing_path": {
                "description": "Student knows Central Dogma -> wants to learn Splicing",
                "known": {"bio-central-dogma": 0.95},
                "target_sink": "bio-splicing",
                "expert_path": ["bio-central-dogma", "bio-eukaryotic-transcription", "bio-rna-processing", "bio-splicing"],
            },
            "translation_path": {
                "description": "Student knows Splicing & tRNA -> wants to learn Ribosomal Translation",
                "known": {"bio-splicing": 0.95, "bio-trna-activation": 0.90},
                "target_sink": "bio-translation",
                "expert_path": ["bio-splicing", "bio-translation"],
            },
            "mutations_path": {
                "description": "Student knows Translation -> wants to learn Mutations",
                "known": {"bio-translation": 0.95},
                "target_sink": "bio-mutations",
                "expert_path": ["bio-translation", "bio-mutations"],
            }
        }
    },
    "net": {
        "domain_name": "Computer Networks",
        "scenarios": {
            "rdt_path": {
                "description": "Student knows Layering -> wants to learn Reliable Data Transfer",
                "known": {"net-layering": 0.95},
                "target_sink": "net-reliable-transfer",
                "expert_path": ["net-layering", "net-udp-transport", "net-reliable-transfer"],
            },
            "flow_control_path": {
                "description": "Student knows Reliable Transfer -> wants to learn TCP Flow Control",
                "known": {"net-reliable-transfer": 0.95},
                "target_sink": "net-tcp-flow-control",
                "expert_path": ["net-reliable-transfer", "net-tcp-connection", "net-tcp-flow-control"],
            },
            "congestion_path": {
                "description": "Student knows Flow Control -> wants to learn TCP Congestion Control",
                "known": {"net-tcp-flow-control": 0.95},
                "target_sink": "net-tcp-congestion",
                "expert_path": ["net-tcp-flow-control", "net-tcp-congestion"],
            }
        }
    },
    "qc": {
        "domain_name": "Quantum Computing",
        "scenarios": {
            "gates_path": {
                "description": "Student knows Qubits -> wants to learn Single-Qubit Gates",
                "known": {"qc-qubits-superposition": 0.95},
                "target_sink": "qc-single-qubit-gates",
                "expert_path": ["qc-qubits-superposition", "qc-single-qubit-gates"],
            },
            "entanglement_path": {
                "description": "Student knows Single-Qubit Gates -> wants to learn Bell States",
                "known": {"qc-single-qubit-gates": 0.95},
                "target_sink": "qc-entanglement-bell",
                "expert_path": ["qc-single-qubit-gates", "qc-multi-qubit-systems", "qc-entanglement-bell"],
            },
            "teleportation_path": {
                "description": "Student knows Entanglement -> wants to learn Quantum Teleportation",
                "known": {"qc-entanglement-bell": 0.95},
                "target_sink": "qc-quantum-teleportation",
                "expert_path": ["qc-entanglement-bell", "qc-controlled-gates", "qc-quantum-teleportation"],
            }
        }
    }
}


def bfs_shortest_paths(G: nx.DiGraph, sources: list[str], sinks: list[str]) -> list[list[str]]:
    """Find the shortest unweighted path from any source to each sink."""
    paths = []
    for sink in sinks:
        best_path = None
        best_len = float("inf")
        for source in sources:
            try:
                path = nx.shortest_path(G, source, sink)
                if len(path) < best_len:
                    best_path = path
                    best_len = len(path)
            except (nx.NetworkXNoPath, nx.NodeNotFound):
                continue
        if best_path:
            paths.append(best_path)
    return paths


def path_efficiency(expert_path: list[str], generated_path: list[str]) -> float:
    if not generated_path:
        return 0.0
    return round(len(expert_path) / len(generated_path), 4)


def prerequisite_integrity(G: nx.DiGraph, path: list[str]) -> float:
    if len(path) < 2:
        return 1.0
    valid = 0
    total = len(path) - 1
    for i in range(total):
        if G.has_edge(path[i], path[i + 1]) or nx.has_path(G, path[i], path[i + 1]):
            valid += 1
    return round(valid / total, 4) if total > 0 else 1.0


def run_scenario(scenario_name: str, scenario: dict, G: nx.DiGraph, manager: StudentManager, method: str) -> dict:
    """Run one scenario with either MSMS or BFS. Mirrors eval_pathsim_api.py logic."""
    student_id = f"eval_multi_{method}_{scenario_name}"
    manager.create_student_from_dict(student_id, student_id, {})

    # Batch initialize all nodes to 0 mastery
    manager.conn.query("""
        MATCH (s:Student {id: $student_id}), (c:Concept)
        MERGE (s)-[r:HAS_MASTERY_OF]->(c)
        SET r.score = 0.0
    """, {"student_id": student_id})

    # Set known concepts
    for concept_id, score in scenario["known"].items():
        manager.conn.query("""
            MATCH (s:Student {id: $student_id}), (c:Concept {id: $cid})
            MERGE (s)-[r:HAS_MASTERY_OF]->(c)
            SET r.score = $score
        """, {"student_id": student_id, "cid": concept_id, "score": float(score)})

    # Get mastery snapshot and compute sources/sinks
    mastery = manager.get_student_mastery(student_id)
    modeler = StateModeler(manager)
    sources, _ = modeler.get_sources_and_sinks(student_id, list(G.nodes()))
    sinks = [scenario["target_sink"]]

    if method == "msms":
        optimizer = MSMSOptimizer(G, sources, sinks, mastery)
        generated_paths = optimizer.greedy_set_cover()
    else:
        generated_paths = bfs_shortest_paths(G, sources, sinks)

    expert_path = scenario["expert_path"]
    if not generated_paths:
        return {
            "scenario": scenario_name,
            "method": method,
            "description": scenario["description"],
            "expert_path": expert_path,
            "generated_path": [],
            "pathsim": 0.0,
            "node_similarity": 0.0,
            "edge_similarity": 0.0,
            "sequence_similarity": 0.0,
            "path_efficiency": 0.0,
            "prerequisite_integrity": 0.0,
            "sink_reached": False,
        }

    gen_path = generated_paths[0]
    breakdown = compute_pathsim(gen_path, expert_path)

    return {
        "scenario": scenario_name,
        "method": method,
        "description": scenario["description"],
        "expert_path": [G.nodes[n].get("name", n) for n in expert_path if n in G.nodes],
        "expert_path_ids": expert_path,
        "generated_path": [G.nodes[n].get("name", n) for n in gen_path if n in G.nodes],
        "generated_path_ids": gen_path,
        "pathsim": breakdown.total_score,
        "node_similarity": breakdown.node_similarity,
        "edge_similarity": breakdown.edge_similarity,
        "sequence_similarity": breakdown.sequence_similarity,
        "path_efficiency": path_efficiency(expert_path, gen_path),
        "prerequisite_integrity": prerequisite_integrity(G, gen_path),
        "sink_reached": scenario["target_sink"] in gen_path,
    }


def evaluate_domain(domain_key: str, conn: Neo4jConnection):
    spec = DOMAIN_SCENARIOS[domain_key]
    domain_name = spec["domain_name"]
    scenarios = spec["scenarios"]

    print(f"\n{'='*65}")
    print(f"  EVALUATING PATHSIM: {domain_name} ({domain_key})")
    print(f"{'='*65}")

    manager = StudentManager(conn)
    adapter = GraphAdapter(conn)
    G = adapter.get_networkx_graph()

    print(f"  Graph: {G.number_of_nodes()} concepts, {G.number_of_edges()} prerequisites")
    print(f"  Scenarios: {len(scenarios)}\n")

    msms_results = []
    bfs_results = []

    for s_name, s_data in scenarios.items():
        print(f"  Scenario: {s_data['description']}")
        msms_r = run_scenario(s_name, s_data, G, manager, "msms")
        bfs_r = run_scenario(s_name, s_data, G, manager, "bfs")

        msms_results.append(msms_r)
        bfs_results.append(bfs_r)

        print(f"    MSMS Path : {' -> '.join(msms_r.get('generated_path', []) or ['(empty)'])}")
        print(f"    BFS Path  : {' -> '.join(bfs_r.get('generated_path', []) or ['(empty)'])}")
        print(f"    Expert    : {' -> '.join(msms_r.get('expert_path', []) or ['(empty)'])}")
        print(f"    PathSim   : MSMS={msms_r['pathsim']:.4f}  BFS={bfs_r['pathsim']:.4f}")
        print()

    # ── Aggregate metrics ─────────────────────────────────
    def avg(items, key):
        vals = [i[key] for i in items]
        return round(sum(vals) / len(vals), 4) if vals else 0.0

    metrics_keys = ["pathsim", "node_similarity", "edge_similarity", "sequence_similarity",
                    "path_efficiency", "prerequisite_integrity"]

    summary = {"msms": {}, "bfs": {}, "delta_msms_minus_bfs": {}}
    for key in metrics_keys:
        summary["msms"][key] = avg(msms_results, key)
        summary["bfs"][key] = avg(bfs_results, key)
        summary["delta_msms_minus_bfs"][key] = round(
            summary["msms"][key] - summary["bfs"][key], 4
        )

    summary["msms"]["sink_coverage"] = sum(1 for r in msms_results if r["sink_reached"]) / len(msms_results)
    summary["bfs"]["sink_coverage"] = sum(1 for r in bfs_results if r["sink_reached"]) / len(bfs_results)

    print("=" * 65)
    print(f"  PATHSIM ABLATION RESULTS ({domain_name})")
    print("=" * 65)
    print(f"\n  {'Metric':<25} {'MSMS':>10} {'BFS':>10} {'Delta':>10}")
    print("  " + "-" * 55)
    for key in metrics_keys:
        m = summary["msms"][key]
        b = summary["bfs"][key]
        d = summary["delta_msms_minus_bfs"][key]
        print(f"  {key:<25} {m:>10.4f} {b:>10.4f} {d:>+10.4f}")

    print(f"  {'sink_coverage':<25} {summary['msms']['sink_coverage']:>10.2%} {summary['bfs']['sink_coverage']:>10.2%}")
    print("=" * 65)

    report = {
        "domain": domain_name,
        "domain_key": domain_key,
        "summary": summary,
        "msms_per_scenario": msms_results,
        "bfs_per_scenario": bfs_results,
    }

    report_path = os.path.join(DATA_DIR, f"eval_pathsim_{domain_key}_report.json")
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2)

    print(f"\n  Report saved to: {os.path.abspath(report_path)}")
    return report


def main():
    parser = argparse.ArgumentParser(description="Multi-Domain PathSim Evaluation")
    parser.add_argument("--domain", choices=list(DOMAIN_SCENARIOS.keys()), help="Single domain key")
    parser.add_argument("--all", action="store_true", help="Evaluate all 5 domains")
    args = parser.parse_args()

    if not args.all and not args.domain:
        print("Please specify --domain <name> or --all.")
        print("Available domains: dl, db, bio, net, qc")
        sys.exit(1)

    conn = Neo4jConnection(
        os.getenv("NEO4J_URI", ""),
        os.getenv("NEO4J_USERNAME", ""),
        os.getenv("NEO4J_PASSWORD", ""),
    )

    targets = list(DOMAIN_SCENARIOS.keys()) if args.all else [args.domain]
    for dom in targets:
        evaluate_domain(dom, conn)

    conn.close()


if __name__ == "__main__":
    main()
