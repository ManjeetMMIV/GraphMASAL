"""
Evaluation 3 (multi-domain): PathSim of MSMS-CPO v2 vs frozen v1 vs BFS on 15 expert scenarios
================================================================================================
Five curricula x 3 scenarios: Deep Learning (dl), Database Systems (db), Molecular Genetics (bio),
Computer Networks (net), Quantum Computing (qc). Every scenario has exactly ONE target sink.

Arms (every arm gets the same graph, sources, sink and mastery in a scenario):
  msms_cpo      src.pathing.msms.MSMSOptimizer   (v2: paper Algorithm 1 + Eq. 1)
  msms_cpo_v1   baseline_v1.api.plan_msms        (frozen v1: the planner behind the paper's PathSim table)
  bfs_baseline  baseline_v1.api.plan_bfs         (the BFS baseline of the same table)

Per scenario, against live Neo4j (NEO4J_* in .env), as the legacy script did: one eval student
``eval_pathsim_<domain>_<scenario>`` gets mastery 0.0 on every Concept and then the scenario's
``known`` scores. SIDE EFFECT: this writes to Neo4j. Mastery is read back and checked. Sources come
from StateModeler (mastery >= 0.8), and the target sink is the only sink. As in the legacy script, the
first emitted path is scored against the expert path. Inputs are built with src's graph_adapter,
state and student modules, which are byte-identical to their baseline_v1 copies apart from import paths.

Determinism: the Neo4j graph is rebuilt with nodes and edges inserted in sorted order, sources are
sorted, and the script relaunches itself with PYTHONHASHSEED=--seed (frozen v1 iterates Python
sets) unless --in-process is given. There are no LLM calls, so --no-cache is a no-op.

Fail-loud: before anything is written to Neo4j, the run stops with exit 1 if a graph query fails
(``GraphQueryError``), the graph has no concepts or no prerequisite edges, it is not a DAG
(Kahn's algorithm), or a scenario concept id is missing from it. A mastery read-back mismatch, a
Neo4j error or a planner exception during a scenario is logged as that scenario's error; the
remaining scenarios still run, but the table, CSV (``run_status``) and summary are marked
INCOMPLETE / FAILED RUN, and the run exits 1.

Artifacts (eval/artifacts/<run_id>/; the legacy data/eval_pathsim_*_report.json files are not written):
  config.json        run config, selected scenarios and their SHA-256, graph fingerprint, arms, hash seed
  samples.jsonl      one row per scenario: inputs, sources, every arm's paths, metrics and runtime
  summary.json       per-domain and overall means per arm, deltas, path agreement
  pathsim_table.csv  the comparison table

Usage:
    uv run python tests/eval_pathsim_multi.py --all --seed 42
    uv run python tests/eval_pathsim_multi.py --domain qc --seed 42
    uv run python tests/eval_pathsim_multi.py --all --smoke-test --seed 42
"""
from __future__ import annotations

import argparse
import csv
import logging
import os
import random
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

import networkx as nx

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from eval.cache import stable_hash  # noqa: E402
from eval.config import ARTIFACTS_DIR, add_common_args, make_run_config, set_global_seed  # noqa: E402
from eval.dag_generator import CycleError, assert_dag  # noqa: E402
from src.evaluation.pathsim import compute_pathsim  # noqa: E402
from src.pathing.msms import DEFAULT_LAMBDAS, MSMSOptimizer, cognitive_cost_table  # noqa: E402

RUN_NAME = "pathsim_multi"
HASHSEED_MARKER = "PATHSIM_MULTI_HASHSEED_PINNED"
KNOWN_THRESHOLD = 0.8      # StateModeler default (src and baseline_v1)
UNKNOWN_THRESHOLD = 0.5

ARMS: tuple[str, ...] = ("msms_cpo", "msms_cpo_v1", "bfs_baseline")
ARM_LABELS = {"msms_cpo": "MSMS v2", "msms_cpo_v1": "MSMS v1", "bfs_baseline": "BFS"}
ARM_DESCRIPTIONS = {
    "msms_cpo": "src.pathing.msms.MSMSOptimizer(G, sources, sinks, mastery).greedy_set_cover() (v2)",
    "msms_cpo_v1": "baseline_v1.api.plan_msms(G, sources, sinks, mastery) (frozen v1)",
    "bfs_baseline": "baseline_v1.api.plan_bfs(G, sources, sinks)",
}
METRIC_KEYS: tuple[str, ...] = ("pathsim", "node_similarity", "edge_similarity", "sequence_similarity",
                                "path_efficiency", "prerequisite_integrity")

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


class ScenarioDataError(RuntimeError):
    """A scenario references concept ids that are not in the Neo4j graph."""


class MasteryReadbackError(RuntimeError):
    """The mastery read back from Neo4j is not the mastery the scenario wrote."""


class GraphIntegrityError(RuntimeError):
    """The concept graph from Neo4j is empty, has no prerequisite edges, or is not a DAG."""


# --------------------------------------------------------------------------- #
# Scenario selection and inputs
# --------------------------------------------------------------------------- #

def iter_scenarios(domains: Sequence[str]) -> list[tuple[str, str, dict]]:
    """(domain, scenario name, spec) in catalogue order."""
    return [(d, name, spec) for d in domains for name, spec in DOMAIN_SCENARIOS[d]["scenarios"].items()]


def select_scenarios(domains: Sequence[str], limit: int | None, seed: int) -> list[tuple[str, str, dict]]:
    """All scenarios of ``domains``, or a seeded subset of ``limit`` kept in catalogue order."""
    items = iter_scenarios(domains)
    if limit is None or limit >= len(items):
        return items
    keep = sorted(random.Random(seed).sample(range(len(items)), limit))
    return [items[i] for i in keep]


def scenario_catalogue(selected: Sequence[tuple[str, str, dict]]) -> dict[str, dict[str, dict]]:
    out: dict[str, dict[str, dict]] = {}
    for domain, name, spec in selected:
        out.setdefault(domain, {})[name] = spec
    return out


def student_id_for(domain: str, scenario: str) -> str:
    return f"eval_pathsim_{domain}_{scenario}"


def canonical_graph(G: nx.DiGraph) -> nx.DiGraph:
    """A copy of ``G`` with nodes and edges inserted in sorted order (attributes kept), so planners
    that depend on adjacency order do not depend on the order Neo4j returned rows in."""
    H = nx.DiGraph()
    for v in sorted(G.nodes, key=str):
        H.add_node(v, **G.nodes[v])
    for u, v in sorted(G.edges, key=lambda e: (str(e[0]), str(e[1]))):
        H.add_edge(u, v, **G.edges[u, v])
    return H


def graph_fingerprint(G: nx.DiGraph) -> dict[str, Any]:
    nodes = sorted(str(v) for v in G.nodes)
    edges = sorted([str(u), str(v)] for u, v in G.edges)
    return {"n_nodes": len(nodes), "n_edges": len(edges), "is_dag": nx.is_directed_acyclic_graph(G),
            "sha256": stable_hash({"nodes": nodes, "edges": edges})}


def check_graph(G: nx.DiGraph) -> None:
    """Raise GraphIntegrityError unless ``G`` has concepts, has prerequisite edges and is a DAG.
    A 0-edge graph would make every planner return no path, and every metric would then score 0."""
    if G.number_of_nodes() == 0:
        raise GraphIntegrityError("the concept graph has no Concept nodes")
    if G.number_of_edges() == 0:
        raise GraphIntegrityError(f"the concept graph has {G.number_of_nodes()} concepts but 0 prerequisite edges")
    try:
        assert_dag(G)
    except CycleError as exc:
        raise GraphIntegrityError(f"the prerequisite graph is not a DAG: {exc}") from exc


def validate_scenarios(G: nx.DiGraph, selected: Sequence[tuple[str, str, dict]]) -> None:
    """Raise ScenarioDataError if any known, target or expert concept id is missing from ``G``."""
    missing: dict[str, list[str]] = {}
    for domain, name, spec in selected:
        ids = list(spec["known"]) + [spec["target_sink"]] + list(spec["expert_path"])
        absent = sorted({c for c in ids if c not in G})
        if absent:
            missing[f"{domain}/{name}"] = absent
    if missing:
        raise ScenarioDataError(f"scenario concept ids missing from the graph: {missing}")


def check_mastery_readback(readback: Mapping[str, float], known: Mapping[str, float]) -> None:
    """Every known concept reads back its score; every other concept reads back 0.0."""
    wrong_known = {c: readback.get(c) for c, s in known.items() if readback.get(c) != float(s)}
    nonzero_other = {c: s for c, s in readback.items() if c not in known and s != 0.0}
    if wrong_known or nonzero_other:
        raise MasteryReadbackError(f"known mismatches: {wrong_known}; unexpected non-zero mastery: "
                                   f"{dict(sorted(nonzero_other.items())[:10])}")


def prepare_student(manager, student_id: str, known: Mapping[str, float]) -> dict[str, float]:
    """Legacy setup: mastery 0.0 on every Concept, then the known scores. Returns the read-back mastery."""
    manager.create_student_from_dict(student_id, student_id, {})
    manager.conn.query("""
        MATCH (s:Student {id: $student_id}), (c:Concept)
        MERGE (s)-[r:HAS_MASTERY_OF]->(c)
        SET r.score = 0.0
    """, {"student_id": student_id})
    for concept_id, score in known.items():
        manager.conn.query("""
            MATCH (s:Student {id: $student_id}), (c:Concept {id: $cid})
            MERGE (s)-[r:HAS_MASTERY_OF]->(c)
            SET r.score = $score
        """, {"student_id": student_id, "cid": concept_id, "score": float(score)})
    mastery = manager.get_student_mastery(student_id)
    check_mastery_readback(mastery, known)
    return mastery


# --------------------------------------------------------------------------- #
# Metrics (legacy definitions, unchanged)
# --------------------------------------------------------------------------- #

def path_efficiency(expert_path: list[str], generated_path: list[str]) -> float:
    if not generated_path:
        return 0.0
    return round(len(expert_path) / len(generated_path), 4)


def prerequisite_integrity(G: nx.DiGraph, path: list[str]) -> float:
    """Share of consecutive pairs (a, b) with b reachable from a (the legacy definition)."""
    if len(path) < 2:
        return 1.0
    valid = 0
    total = len(path) - 1
    for i in range(total):
        if G.has_edge(path[i], path[i + 1]) or nx.has_path(G, path[i], path[i + 1]):
            valid += 1
    return round(valid / total, 4) if total > 0 else 1.0


# --------------------------------------------------------------------------- #
# Arms
# --------------------------------------------------------------------------- #

def run_planner(arm: str, G: nx.DiGraph, sources: list[str], sinks: list[str],
                mastery: Mapping[str, float]) -> tuple[list[list[str]], dict[str, Any]]:
    if arm == "msms_cpo":
        opt = MSMSOptimizer(G, sources, sinks, mastery)
        paths = opt.greedy_set_cover()
        plan = opt.plan()
        return paths, {"independent_sinks": plan.independent_sinks, "dependent_sinks": plan.dependent_sinks,
                       "uncovered_sinks": plan.uncovered_sinks, "mastered_sinks": plan.mastered_sinks,
                       "n_candidates": plan.n_candidates, "selection_trace": plan.selection_trace}
    if arm == "msms_cpo_v1":
        from baseline_v1.api import plan_msms

        return plan_msms(G, sources, sinks, dict(mastery)), {}
    if arm == "bfs_baseline":
        from baseline_v1.api import plan_bfs

        return plan_bfs(G, sources, sinks), {}
    raise ValueError(f"unknown arm {arm!r}")


def score_arm(arm: str, G: nx.DiGraph, sources: list[str], target_sink: str, mastery: Mapping[str, float],
              expert_path: list[str], costs: Mapping[str, float]) -> dict[str, Any]:
    """Run one arm and score its first emitted path against the expert path (legacy scoring)."""
    t0 = time.perf_counter_ns()
    paths, info = run_planner(arm, G, sources, [target_sink], mastery)
    runtime_ms = (time.perf_counter_ns() - t0) / 1e6
    paths = [list(p) for p in paths]
    gen = paths[0] if paths else []
    out: dict[str, Any] = {
        "paths": paths,
        "scored_path": gen,
        "scored_path_names": [G.nodes[n].get("name", n) for n in gen if n in G.nodes],
        "sink_reached": target_sink in gen,
        "n_studied": sum(1 for v in dict.fromkeys(gen) if v not in set(sources)),
        "eq1_cost": sum(costs[v] for v in dict.fromkeys(gen)) if gen else None,
        "runtime_ms": round(runtime_ms, 4),
        "info": info,
    }
    if not gen:
        out.update({k: 0.0 for k in METRIC_KEYS})
        return out
    b = compute_pathsim(gen, expert_path)
    out.update({
        "pathsim": b.total_score,
        "node_similarity": b.node_similarity,
        "edge_similarity": b.edge_similarity,
        "sequence_similarity": b.sequence_similarity,
        "path_efficiency": path_efficiency(expert_path, gen),
        "prerequisite_integrity": prerequisite_integrity(G, gen),
    })
    return out


# --------------------------------------------------------------------------- #
# Aggregation and reporting
# --------------------------------------------------------------------------- #

def _mean(values: Sequence[float]) -> float | None:
    return sum(values) / len(values) if values else None


def _arm_stats(rows: Sequence[dict], arm: str) -> dict[str, Any]:
    outs = [r["arms"][arm] for r in rows]
    stats: dict[str, Any] = {k: _mean([o[k] for o in outs]) for k in METRIC_KEYS}
    stats["sink_coverage"] = _mean([1.0 if o["sink_reached"] else 0.0 for o in outs])
    stats["n"] = len(outs)
    return stats


def summarize(rows: Sequence[dict], arms: Sequence[str], n_selected: int | None = None) -> dict[str, Any]:
    """Per-domain and overall means per arm (overall = mean over scenarios; macro = mean of domain means).

    ``rows`` are the scored (error-free) scenarios out of ``n_selected`` selected ones (default: all
    of them scored). When some errored, ``run_status`` is "INCOMPLETE" and ``n_failed`` counts them.
    """
    n_selected = len(rows) if n_selected is None else n_selected
    if n_selected < len(rows):
        raise ValueError(f"n_selected={n_selected} < {len(rows)} scored rows")
    n_failed = n_selected - len(rows)
    by_domain: dict[str, dict[str, Any]] = {}
    for domain in dict.fromkeys(r["domain"] for r in rows):
        d_rows = [r for r in rows if r["domain"] == domain]
        by_domain[domain] = {"domain_name": DOMAIN_SCENARIOS[domain]["domain_name"], "n": len(d_rows),
                             "arms": {arm: _arm_stats(d_rows, arm) for arm in arms}}
    overall = {arm: _arm_stats(rows, arm) for arm in arms} if rows else {}
    macro = {arm: {k: _mean([d["arms"][arm][k] for d in by_domain.values()])
                   for k in (*METRIC_KEYS, "sink_coverage")} for arm in arms} if rows else {}
    deltas: dict[str, dict[str, float | None]] = {}
    pairs = [(a, b) for i, a in enumerate(arms) for b in arms[i + 1:]]
    for a, b in pairs:
        if rows:
            deltas[f"{a}_minus_{b}"] = {k: overall[a][k] - overall[b][k] for k in (*METRIC_KEYS, "sink_coverage")}
    agreement = {f"{a}_vs_{b}": sum(r["arms"][a]["scored_path"] == r["arms"][b]["scored_path"] for r in rows)
                 for a, b in pairs}
    return {"n_scenarios": len(rows), "n_selected": n_selected, "n_failed": n_failed,
            "run_status": "INCOMPLETE" if n_failed else "complete",
            "arms": list(arms), "by_domain": by_domain, "overall": overall,
            "macro_over_domains": macro, "deltas_overall": deltas, "identical_scored_path_count": agreement}


def _fmt(x: float | None, signed: bool = False) -> str:
    if x is None:
        return "n/a"
    return f"{x:+.4f}" if signed else f"{x:.4f}"


def format_table(summary: dict[str, Any]) -> str:
    arms = summary["arms"]
    head = f"  {'Domain':<24}{'n':>3}" + "".join(f"{ARM_LABELS[a]:>10}" for a in arms)
    has_v1_v2 = "msms_cpo" in arms and "msms_cpo_v1" in arms
    has_v2_bfs = "msms_cpo" in arms and "bfs_baseline" in arms
    head += (f"{'v2-v1':>9}" if has_v1_v2 else "") + (f"{'v2-BFS':>9}" if has_v2_bfs else "")

    def line(name: str, n: int, stats: dict[str, dict], key: str) -> str:
        s = f"  {name:<24}{n:>3}" + "".join(f"{_fmt(stats[a][key]):>10}" for a in arms)
        if has_v1_v2:
            s += f"{_fmt(stats['msms_cpo'][key] - stats['msms_cpo_v1'][key], True):>9}"
        if has_v2_bfs:
            s += f"{_fmt(stats['msms_cpo'][key] - stats['bfs_baseline'][key], True):>9}"
        return s

    incomplete = summary.get("n_failed", 0) > 0
    out = []
    if incomplete:
        out += [f"INCOMPLETE RUN: {summary['n_failed']} of {summary['n_selected']} scenarios errored; the "
                f"numbers below cover only the {summary['n_scenarios']} scored ones. Do not report them.", ""]
    out += ["PathSim (first emitted path vs expert path)", head, "  " + "-" * (len(head) - 2)]
    for d in summary["by_domain"].values():
        out.append(line(d["domain_name"], d["n"], d["arms"], "pathsim"))
    if summary["n_scenarios"]:
        out.append("  " + "-" * (len(head) - 2))
        label = "Average (scored only, INCOMPLETE)" if incomplete else "Average (all scenarios)"
        out.append(line(label, summary["n_scenarios"], summary["overall"], "pathsim"))
        out.append("")
        out.append("Overall, scored scenarios only (INCOMPLETE RUN)" if incomplete else "Overall, all scored scenarios")
        out.append(f"  {'Metric':<25}" + "".join(f"{ARM_LABELS[a]:>10}" for a in arms))
        for key in (*METRIC_KEYS, "sink_coverage"):
            out.append(f"  {key:<25}" + "".join(f"{_fmt(summary['overall'][a][key]):>10}" for a in arms))
        out.append("")
        out.append("Identical scored path (scenarios): " + ", ".join(
            f"{k}={v}/{summary['n_scenarios']}" for k, v in summary["identical_scored_path_count"].items()))
    return "\n".join(out)


def write_table_csv(path: Path, summary: dict[str, Any]) -> None:
    """One row per (domain, arm) and per overall arm. Every row carries ``run_status`` ("complete",
    or "INCOMPLETE" when scenarios errored), so a partial table cannot pass for a full one."""
    arms = summary["arms"]
    cols = [*METRIC_KEYS, "sink_coverage"]
    status = summary.get("run_status", "complete")
    overall_name = "All scenarios" if status == "complete" else "Scored scenarios only (INCOMPLETE)"
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["run_status", "level", "domain", "domain_name", "n", "arm", *cols])
        for key, d in summary["by_domain"].items():
            for arm in arms:
                w.writerow([status, "domain", key, d["domain_name"], d["n"], arm, *(d["arms"][arm][c] for c in cols)])
        for arm in arms:
            if summary["overall"]:
                o = summary["overall"][arm]
                w.writerow([status, "overall", "all", overall_name, o["n"], arm, *(o[c] for c in cols)])


def print_scenario(row: dict, arms: Sequence[str], G: nx.DiGraph) -> None:
    names = lambda ids: " -> ".join(G.nodes[n].get("name", n) for n in ids) or "(empty)"  # noqa: E731
    print(f"  [{row['domain']}/{row['scenario']}] {row['description']}")
    for arm in arms:
        print(f"    {ARM_LABELS[arm]:<8}: {names(row['arms'][arm]['scored_path'])}")
    print(f"    {'Expert':<8}: {names(row['expected'])}")
    print("    PathSim : " + "  ".join(f"{ARM_LABELS[a]}={row['arms'][a]['pathsim']:.4f}" for a in arms))


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    target = p.add_mutually_exclusive_group(required=True)
    target.add_argument("--domain", choices=list(DOMAIN_SCENARIOS), help="single domain key")
    target.add_argument("--all", action="store_true", help="evaluate all 5 domains (15 scenarios)")
    p.add_argument("--arms", nargs="+", choices=list(ARMS), default=list(ARMS), help="planner arms to run")
    p.add_argument("--in-process", action="store_true",
                   help="run here instead of relaunching with PYTHONHASHSEED pinned to --seed")
    p.add_argument("--artifacts-root", type=Path, default=ARTIFACTS_DIR, help="where <run_id>/ is written")
    add_common_args(p)
    return p


def main(argv: list[str] | None = None) -> int:
    argv_list = sys.argv[1:] if argv is None else list(argv)
    args = build_parser().parse_args(argv_list)
    if not args.in_process and os.environ.get(HASHSEED_MARKER) != str(args.seed):
        env = {**os.environ, "PYTHONHASHSEED": str(args.seed), HASHSEED_MARKER: str(args.seed)}
        return subprocess.run([sys.executable, str(Path(__file__).resolve()), *argv_list],
                              cwd=REPO_ROOT, env=env).returncode
    pinned_hash_seed = os.environ.get("PYTHONHASHSEED") if os.environ.get(HASHSEED_MARKER) == str(args.seed) else None

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    logging.getLogger("neo4j").setLevel(logging.ERROR)
    from dotenv import load_dotenv

    load_dotenv(REPO_ROOT / ".env", override=True)
    set_global_seed(args.seed)

    domains = list(DOMAIN_SCENARIOS) if args.all else [args.domain]
    arms = [a for a in ARMS if a in args.arms]
    cfg = make_run_config(RUN_NAME, args, domains=domains, arms=arms)
    selected = select_scenarios(domains, cfg.sample_limit, cfg.seed)

    missing_env = [k for k in ("NEO4J_URI", "NEO4J_USERNAME", "NEO4J_PASSWORD") if not os.getenv(k)]
    if missing_env:
        print(f"ERROR: missing {', '.join(missing_env)} in the environment/.env", file=sys.stderr)
        return 1

    from eval.logger import RunLogger
    from src.graph.db import Neo4jConnection
    from src.graph.student import StudentManager
    from src.pathing.graph_adapter import GraphAdapter, GraphQueryError
    from src.pathing.state import StateModeler

    conn = Neo4jConnection(os.environ["NEO4J_URI"], os.environ["NEO4J_USERNAME"], os.environ["NEO4J_PASSWORD"])
    try:
        try:                                   # every check runs before anything is written to Neo4j
            G = canonical_graph(GraphAdapter(conn).get_networkx_graph())
            check_graph(G)
            validate_scenarios(G, selected)
        except (GraphQueryError, GraphIntegrityError, ScenarioDataError) as exc:
            print(f"ERROR ({type(exc).__name__}): {exc}", file=sys.stderr)
            return 1
        fingerprint = graph_fingerprint(G)

        catalogue = scenario_catalogue(selected)
        logger = RunLogger(cfg, root=args.artifacts_root, extra_config={
            "arms": {a: ARM_DESCRIPTIONS[a] for a in arms},
            "scenarios": catalogue,
            "scenarios_sha256": stable_hash(catalogue),
            "full_catalogue_sha256": stable_hash({d: v["scenarios"] for d, v in DOMAIN_SCENARIOS.items()}),
            "graph": fingerprint,
            "pythonhashseed": pinned_hash_seed,
            "cost_lambdas": list(DEFAULT_LAMBDAS),
            "state_thresholds": {"known": KNOWN_THRESHOLD, "unknown": UNKNOWN_THRESHOLD},
            "scoring": "first emitted path vs expert path: src.evaluation.pathsim.compute_pathsim "
                       "(node 0.4, edge 0.3, sequence 0.3); legacy path_efficiency and prerequisite_integrity",
            "inputs": "graph, mastery and sources built once per scenario with src.pathing.graph_adapter, "
                      "src.pathing.state and src.graph.student (byte-identical to baseline_v1 except imports), "
                      "shared by all arms; graph canonicalized to sorted node/edge order; sources sorted",
        })
        print(f"Run {cfg.run_id}: {len(selected)} scenario(s), arms {arms}, seed {cfg.seed}, "
              f"PYTHONHASHSEED={pinned_hash_seed or 'not pinned'}")
        print(f"Graph: {fingerprint['n_nodes']} concepts, {fingerprint['n_edges']} prerequisites, "
              f"DAG={fingerprint['is_dag']}, sha256={fingerprint['sha256'][:16]}\n")

        manager = StudentManager(conn)
        modeler = StateModeler(manager, KNOWN_THRESHOLD, UNKNOWN_THRESHOLD)
        scored: list[dict] = []
        for domain, name, spec in selected:
            student_id = student_id_for(domain, name)
            with logger.sample(f"{domain}/{name}", input={"known": spec["known"], "target_sink": spec["target_sink"]},
                               expected=list(spec["expert_path"]), domain=domain, scenario=name,
                               description=spec["description"], student_id=student_id) as rec:
                mastery = prepare_student(manager, student_id, spec["known"])
                sources, _ = modeler.get_sources_and_sinks(student_id, list(G.nodes()))
                sources = sorted(sources)
                costs = cognitive_cost_table(G, mastery, sources)
                rec["sources"] = sources
                rec["sinks"] = [spec["target_sink"]]
                rec["mastery_nonzero"] = {c: s for c, s in sorted(mastery.items()) if s}
                rec["n_mastery_entries"] = len(mastery)
                rec["expert_path_integrity"] = prerequisite_integrity(G, list(spec["expert_path"]))
                rec["expert_eq1_cost"] = sum(costs[v] for v in dict.fromkeys(spec["expert_path"]))
                rec["arms"] = {arm: score_arm(arm, G, sources, spec["target_sink"], mastery,
                                              list(spec["expert_path"]), costs) for arm in arms}
                rec["output"] = {arm: rec["arms"][arm]["scored_path"] for arm in arms}
                rec["scores"] = {arm: {k: rec["arms"][arm][k] for k in (*METRIC_KEYS, "sink_reached")}
                                 for arm in arms}
            if rec.get("error"):
                print(f"  [{domain}/{name}] ERROR: {rec['error']}\n")
                continue
            scored.append(rec)
            print_scenario(rec, arms, G)
            print()
    finally:
        conn.close()

    summary = summarize(scored, arms, n_selected=len(selected))
    table = format_table(summary)
    print("=" * 78)
    print(table)
    print("=" * 78)
    write_table_csv(logger.dir / "pathsim_table.csv", summary)
    notes = [f"FAILED RUN: {summary['n_failed']} of {summary['n_selected']} scenarios errored; the summary "
             f"covers only the scored ones. Do not report these numbers."] if summary["n_failed"] else []
    if cfg.smoke_test:
        notes.append("smoke test: not a benchmark result")
    final = logger.finalize({**summary, "table_text": table}, notes=" ".join(notes) or None, quiet=True)
    n_errors = max(summary["n_failed"], final["n_errors"])
    print(f"INTEGRITY: n_errors={n_errors} scored={summary['n_scenarios']}/{summary['n_selected']} "
          f"run_status={summary['run_status']}")
    print(f"Artifacts: {logger.dir}")
    if n_errors:
        print(f"FAILED RUN: {n_errors} scenario(s) errored (see samples.jsonl); do not report these numbers.",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
