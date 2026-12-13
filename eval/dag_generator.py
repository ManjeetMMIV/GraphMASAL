"""
Deterministic synthetic prerequisite DAGs for the MSMS-CPO scaling benchmark.

Every parameter below was fixed before any benchmark result was seen; changing one
changes ``GENERATOR_VERSION`` and therefore every instance hash.

One instance = (V, density, |W|, trial):

- **Shape.** ``L = max(4, round(sqrt(V)))`` layers of near-equal size. Node ids come from a
  seeded permutation, so tie-breaking by id never follows the layer order. Every node
  outside layer 0 gets ``k`` distinct prerequisites (sparse: 1 + Poisson(0.5), at most 3;
  dense: 2 + Poisson(1.5), at most 6). Each prerequisite comes from layer
  ``l - 1 - (Geometric(0.6) - 1)`` (clipped at 0): mostly the previous layer, sometimes further back.
- **Difficulty** ``delta(v) = clip(0.15 + 0.55 * depth(v) + N(0, 0.15), 0.02, 1)`` with depth = layer / (L - 1).
- **Mastery.** A target fraction ``f ~ U[0.2, 0.5]``; S is grown as the ancestor closure of
  random nodes from the shallower 60% of layers until ``|S| >= f * V``, so S is
  ancestor-closed (a student who knows a concept knows its prerequisites).
  mu ~ U[0.8, 1] on S, U[0, 0.5) on targets and 0.8 * Beta(2, 3) elsewhere.
- **Targets** (weak sinks): non-mastered nodes reachable from S, preferring hop distance
  >= 2 (at least one intermediate concept), topped up from distance 1.

When fewer than |W| nodes are eligible, the instance is redrawn from the next sub-seed (at
most ``MAX_ATTEMPTS``); ``attempts`` is recorded. Every instance is checked with Kahn's algorithm.

The graph is built with nodes and edges in sorted order, the same order ``to_record()`` stores
them in, so an instance rebuilt from ``instances.jsonl.gz`` has the same adjacency order.
"""
from __future__ import annotations

import hashlib
import heapq
import json
import math
from dataclasses import dataclass, field
from typing import Any, Callable, Hashable, Iterator, Sequence

import networkx as nx
import numpy as np

GENERATOR_VERSION = "1"

SIZES: tuple[int, ...] = (20, 50, 100, 250, 500)
DENSITIES: tuple[str, ...] = ("sparse", "dense")
SINK_COUNTS: tuple[int, ...] = (3, 6, 10)
TRIALS = 30

SMOKE_GRID: dict[str, tuple] = {"sizes": (20, 50), "densities": ("sparse", "dense"), "sinks": (3, 6), "trials": 1}

DENSITY_PARAMS: dict[str, dict[str, float]] = {
    "sparse": {"k_min": 1, "poisson_lambda": 0.5, "k_max": 3},
    "dense": {"k_min": 2, "poisson_lambda": 1.5, "k_max": 6},
}
LAYER_BACKOFF_GEOMETRIC_P = 0.6
DIFFICULTY_BASE, DIFFICULTY_DEPTH_SLOPE, DIFFICULTY_NOISE_SD = 0.15, 0.55, 0.15
DIFFICULTY_CLIP = (0.02, 1.0)
MASTERED_FRACTION_RANGE = (0.2, 0.5)
MASTERED_POOL_DEPTH = 0.6
MASTERY_SOURCE_RANGE = (0.8, 1.0)
MASTERY_TARGET_RANGE = (0.0, 0.5)
MASTERY_OTHER_SCALE, MASTERY_OTHER_BETA = 0.8, (2.0, 3.0)
TARGET_MIN_HOPS_PREFERRED = 2
MAX_ATTEMPTS = 20


def generator_config() -> dict[str, Any]:
    """Every generator parameter, for ``config.json``."""
    return {
        "version": GENERATOR_VERSION, "density_params": DENSITY_PARAMS,
        "layers": "max(4, round(sqrt(V)))", "layer_backoff_geometric_p": LAYER_BACKOFF_GEOMETRIC_P,
        "difficulty": {"base": DIFFICULTY_BASE, "depth_slope": DIFFICULTY_DEPTH_SLOPE,
                       "noise_sd": DIFFICULTY_NOISE_SD, "clip": DIFFICULTY_CLIP},
        "mastered_fraction_range": MASTERED_FRACTION_RANGE, "mastered_pool_depth": MASTERED_POOL_DEPTH,
        "mastery": {"source": MASTERY_SOURCE_RANGE, "target": MASTERY_TARGET_RANGE,
                    "other": f"{MASTERY_OTHER_SCALE} * Beta{MASTERY_OTHER_BETA}"},
        "target_min_hops_preferred": TARGET_MIN_HOPS_PREFERRED, "max_attempts": MAX_ATTEMPTS,
    }


# --------------------------------------------------------------------------- #
# Kahn's algorithm
# --------------------------------------------------------------------------- #

class CycleError(ValueError):
    """Raised by ``kahn_order`` when the graph is not a DAG."""

    def __init__(self, remaining: Sequence[Hashable]):
        self.nodes = sorted(remaining, key=str)
        super().__init__(f"not a DAG: Kahn's algorithm left {len(self.nodes)} node(s) on or behind a cycle, "
                         f"e.g. {self.nodes[:8]}")


def kahn_order(graph: nx.DiGraph, priority: Callable[[Hashable], Any] | None = None) -> list[Hashable]:
    """Topological order by Kahn's algorithm; among ready nodes the smallest ``priority(v)``
    (then ``str(v)``) goes first. Raises ``CycleError`` if any node is never released."""
    key = priority or (lambda v: 0)
    indeg = {v: graph.in_degree(v) for v in graph}
    heap: list[tuple[Any, str, int]] = []
    nodes: list[Hashable] = []

    def push(v: Hashable) -> None:
        nodes.append(v)
        heapq.heappush(heap, (key(v), str(v), len(nodes) - 1))

    for v in graph:
        if indeg[v] == 0:
            push(v)
    order: list[Hashable] = []
    while heap:
        _, _, idx = heapq.heappop(heap)
        v = nodes[idx]
        order.append(v)
        for w in graph.successors(v):
            indeg[w] -= 1
            if indeg[w] == 0:
                push(w)
    if len(order) != graph.number_of_nodes():
        raise CycleError([v for v, d in indeg.items() if d > 0])
    return order


def assert_dag(graph: nx.DiGraph) -> list[Hashable]:
    """Kahn-validate ``graph``; returns its topological order or raises ``CycleError``."""
    return kahn_order(graph)


# --------------------------------------------------------------------------- #
# Instances
# --------------------------------------------------------------------------- #

def trial_seed(base_seed: int, V: int, density: str, n_sinks: int, trial: int, attempt: int = 0) -> int:
    """64-bit seed from SHA-256: stable across platforms and independent of PYTHONHASHSEED."""
    tag = f"graph_scaling|gen{GENERATOR_VERSION}|{base_seed}|{V}|{density}|{n_sinks}|{trial}|{attempt}"
    return int.from_bytes(hashlib.sha256(tag.encode()).digest()[:8], "big")


def instance_id(V: int, density: str, n_sinks: int, trial: int) -> str:
    return f"V{V}-{density}-W{n_sinks}-t{trial:02d}"


@dataclass
class ScalingInstance:
    instance_id: str
    V: int
    density: str
    n_sinks: int
    trial: int
    seed: int
    attempts: int
    graph: nx.DiGraph
    layers: dict[str, int]
    difficulty: dict[str, float]
    mastery: dict[str, float]
    sources: list[str]                 # S, sorted
    targets: list[str]                 # W, sorted
    meta: dict[str, Any] = field(default_factory=dict)

    def topology(self) -> dict[str, list]:
        return {"nodes": sorted(self.graph.nodes()), "edges": sorted([u, v] for u, v in self.graph.edges())}

    @property
    def graph_sha256(self) -> str:
        return hashlib.sha256(json.dumps(self.topology(), separators=(",", ":")).encode()).hexdigest()

    def to_record(self) -> dict[str, Any]:
        """Full planner inputs (for ``instances.jsonl.gz``)."""
        rec = {
            "instance_id": self.instance_id, "generator_version": GENERATOR_VERSION,
            "V": self.V, "density": self.density, "n_sinks": self.n_sinks, "trial": self.trial,
            "seed": self.seed, "attempts": self.attempts, **self.topology(),
            "layers": dict(sorted(self.layers.items())),
            "difficulty": {k: round(v, 12) for k, v in sorted(self.difficulty.items())},
            "mastery": {k: round(v, 12) for k, v in sorted(self.mastery.items())},
            "sources": self.sources, "targets": self.targets, "meta": self.meta,
        }
        rec["graph_sha256"] = self.graph_sha256
        rec["instance_sha256"] = hashlib.sha256(json.dumps(rec, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return rec

    @classmethod
    def from_record(cls, rec: dict[str, Any]) -> "ScalingInstance":
        """Rebuild an instance from a ``to_record()`` row (one line of ``instances.jsonl.gz``).

        Nodes and edges are inserted in the stored (sorted) order, which is the generator's order, so
        planners that break ties by adjacency order behave as in the run. ``mastery`` and
        ``difficulty`` are stored rounded to 12 decimals. Raises ValueError if the stored topology
        does not match its ``graph_sha256``.
        """
        G = nx.DiGraph()
        G.add_nodes_from(rec["nodes"])
        G.add_edges_from(tuple(e) for e in rec["edges"])
        inst = cls(instance_id=rec["instance_id"], V=rec["V"], density=rec["density"], n_sinks=rec["n_sinks"],
                   trial=rec["trial"], seed=rec["seed"], attempts=rec["attempts"], graph=G,
                   layers=dict(rec["layers"]), difficulty=dict(rec["difficulty"]), mastery=dict(rec["mastery"]),
                   sources=list(rec["sources"]), targets=list(rec["targets"]), meta=dict(rec["meta"]))
        if inst.graph_sha256 != rec["graph_sha256"]:
            raise ValueError(f"{rec['instance_id']}: topology does not match its graph_sha256")
        return inst


def _hop_distances(graph: nx.DiGraph, sources: Sequence[str]) -> dict[str, int]:
    dist = {s: 0 for s in sources}
    frontier = sorted(sources)
    while frontier:
        nxt = []
        for u in frontier:
            for v in graph.successors(u):
                if v not in dist:
                    dist[v] = dist[u] + 1
                    nxt.append(v)
        frontier = sorted(nxt)
    return dist


def _attempt(V: int, density: str, n_sinks: int, seed: int) -> dict[str, Any] | None:
    if density not in DENSITY_PARAMS:
        raise ValueError(f"unknown density {density!r}; choose from {sorted(DENSITY_PARAMS)}")
    if V < 4:
        raise ValueError("V must be >= 4")
    rng = np.random.default_rng(seed)
    params = DENSITY_PARAMS[density]
    L = max(4, round(math.sqrt(V)))
    width = len(str(V - 1))
    ids = [f"c{int(j):0{width}d}" for j in rng.permutation(V)]     # position i -> node id
    layer_of = {ids[i]: min(L - 1, i * L // V) for i in range(V)}
    layers: list[list[str]] = [[] for _ in range(L)]
    for i in range(V):
        layers[layer_of[ids[i]]].append(ids[i])

    edges: list[tuple[str, str]] = []
    for i in range(V):
        v, lv = ids[i], layer_of[ids[i]]
        if lv == 0:
            continue
        k = int(min(params["k_max"], params["k_min"] + rng.poisson(params["poisson_lambda"])))
        chosen: list[str] = []
        tries = 0
        while len(chosen) < k and tries < 50 * k:
            tries += 1
            back = int(rng.geometric(LAYER_BACKOFF_GEOMETRIC_P)) - 1
            pool = layers[max(0, lv - 1 - back)]
            u = pool[int(rng.integers(len(pool)))]
            if u not in chosen:
                chosen.append(u)
        edges += [(u, v) for u in chosen]
    # Nodes and edges go in sorted order: the adjacency order is then the one a graph rebuilt from
    # ``instances.jsonl.gz`` has, so planners that break ties by adjacency order reproduce from the file.
    G = nx.DiGraph()
    G.add_nodes_from(sorted(ids))
    G.add_edges_from(sorted(edges))

    difficulty = {}
    for v in sorted(ids):
        depth = layer_of[v] / (L - 1)
        d = DIFFICULTY_BASE + DIFFICULTY_DEPTH_SLOPE * depth + rng.normal(0.0, DIFFICULTY_NOISE_SD)
        difficulty[v] = float(min(max(d, DIFFICULTY_CLIP[0]), DIFFICULTY_CLIP[1]))

    f_target = float(rng.uniform(*MASTERED_FRACTION_RANGE))
    pool_max_layer = math.floor(MASTERED_POOL_DEPTH * (L - 1))
    pool = sorted(v for v in ids if layer_of[v] <= pool_max_layer)
    mastered: set[str] = set()
    for idx in rng.permutation(len(pool)):
        if len(mastered) >= math.ceil(f_target * V):
            break
        v = pool[int(idx)]
        mastered.add(v)
        mastered |= nx.ancestors(G, v)
    sources = sorted(mastered)

    dist = _hop_distances(G, sources)
    far = sorted(v for v, d in dist.items() if d >= TARGET_MIN_HOPS_PREFERRED)
    near = sorted(v for v, d in dist.items() if d == 1)
    if len(far) + len(near) < n_sinks:
        return None
    take_far = min(n_sinks, len(far))
    targets = [far[int(i)] for i in rng.choice(len(far), size=take_far, replace=False)] if take_far else []
    if take_far < n_sinks:
        targets += [near[int(i)] for i in rng.choice(len(near), size=n_sinks - take_far, replace=False)]
    targets = sorted(targets)

    target_set = set(targets)
    mastery = {}
    for v in sorted(ids):
        if v in mastered:
            mastery[v] = float(rng.uniform(*MASTERY_SOURCE_RANGE))
        elif v in target_set:
            mastery[v] = float(rng.uniform(*MASTERY_TARGET_RANGE))
        else:
            mastery[v] = float(MASTERY_OTHER_SCALE * rng.beta(*MASTERY_OTHER_BETA))

    in_degrees = [G.in_degree(v) for v in G if layer_of[v] > 0]
    meta = {
        "E": G.number_of_edges(), "L": L, "n_roots": len(layers[0]),
        "avg_in_degree_nonroot": round(sum(in_degrees) / len(in_degrees), 6) if in_degrees else 0.0,
        "mastered_frac_target": round(f_target, 6), "mastered_frac": round(len(sources) / V, 6),
        "n_sources": len(sources), "target_hops": [dist[w] for w in targets],
        "n_eligible_far": len(far), "n_eligible_near": len(near),
    }
    return {"graph": G, "layers": layer_of, "difficulty": difficulty, "mastery": mastery,
            "sources": sources, "targets": targets, "meta": meta}


def generate_instance(V: int, density: str, n_sinks: int, trial: int, base_seed: int = 42) -> ScalingInstance:
    """Deterministic, Kahn-validated instance; redraws (next sub-seed) while it has too few eligible targets."""
    for attempt in range(MAX_ATTEMPTS):
        seed = trial_seed(base_seed, V, density, n_sinks, trial, attempt)
        drawn = _attempt(V, density, n_sinks, seed)
        if drawn is None:
            continue
        assert_dag(drawn["graph"])
        return ScalingInstance(instance_id=instance_id(V, density, n_sinks, trial), V=V, density=density,
                               n_sinks=n_sinks, trial=trial, seed=seed, attempts=attempt + 1, **drawn)
    raise RuntimeError(f"no feasible instance for V={V} density={density} |W|={n_sinks} trial={trial} "
                       f"after {MAX_ATTEMPTS} attempts")


def iter_grid(sizes: Sequence[int] = SIZES, densities: Sequence[str] = DENSITIES,
              sinks: Sequence[int] = SINK_COUNTS, trials: int | Sequence[int] = TRIALS) -> Iterator[tuple[int, str, int, int]]:
    """(V, density, |W|, trial) in a fixed order. ``trials`` is a count or an explicit list of trial indices."""
    trial_ids = range(trials) if isinstance(trials, int) else trials
    for V in sizes:
        for density in densities:
            for n in sinks:
                for t in trial_ids:
                    yield V, density, n, t
