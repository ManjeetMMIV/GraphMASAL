"""
Smoke tests for the frozen v1 baseline (``baseline_v1``) and the untouched FastAPI app.

Offline by default: no Neo4j, no OpenAI and no network (MiniLM loads from the local HF
cache). ``live`` tests check the configured Neo4j instance and run only with
GRAPHMASAL_LIVE=1.
"""
from __future__ import annotations

import ast
import hashlib
import importlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import networkx as nx
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
BASELINE = REPO_ROOT / "baseline_v1"
MANIFEST = json.loads((BASELINE / "MANIFEST.json").read_text(encoding="utf-8"))

BASELINE_MODULES = [
    "baseline_v1",
    "baseline_v1.api",
    "baseline_v1.legacy_eval",
    *[f["dst"][:-3].replace("/", ".") for f in MANIFEST["files"]],
]


def _lf(text: str) -> str:
    return text.replace("\r\n", "\n")


def _sha(text: str) -> str:
    return hashlib.sha256(_lf(text).encode("utf-8")).hexdigest()


class FakeConn:
    """Stands in for v1 ``Neo4jConnection``: records every Cypher call and returns no rows."""

    def __init__(self):
        self.calls: list[tuple[str, dict | None]] = []

    def query(self, query, parameters=None, db=None):
        self.calls.append((query, parameters))
        return []

    def close(self):
        pass


# --------------------------------------------------------------------------- #
# Imports and graph
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("module", BASELINE_MODULES)
def test_v1_module_imports(module):
    importlib.import_module(module)


def test_v1_graph_builds_with_four_agents():
    from baseline_v1.api import build_graph

    g = build_graph().get_graph()
    assert {"Router", "Diagnoser", "Planner", "Tutor"} <= set(g.nodes)
    edges = {(e.source, e.target): e.conditional for e in g.edges}
    assert edges[("__start__", "Router")] is False
    assert edges[("Router", "Diagnoser")] is True
    assert edges[("Router", "Planner")] is True
    assert edges[("Diagnoser", "Planner")] is False
    assert edges[("Planner", "Tutor")] is False
    assert edges[("Tutor", "__end__")] is False


def test_v1_nodes_are_frozen_copies_not_src():
    import baseline_v1.agents.workflow as v1_workflow
    import src.agents.router_agent as live_router

    assert v1_workflow.router_node is not live_router.router_node
    assert Path(v1_workflow.router_node.__code__.co_filename).resolve().is_relative_to(BASELINE)
    # The v1 tool chain must not reach back into src/
    import baseline_v1.agents.tools as v1_tools
    assert v1_tools.StudentManager.__module__ == "baseline_v1.graph.student"
    assert v1_tools.HybridRetriever.__module__ == "baseline_v1.retrieval.hybrid"


# --------------------------------------------------------------------------- #
# Snapshot integrity
# --------------------------------------------------------------------------- #

def test_snapshot_files_match_manifest():
    for entry in MANIFEST["files"]:
        text = (REPO_ROOT / entry["dst"]).read_text(encoding="utf-8")
        assert _sha(text) == entry["dst_sha256"], f"{entry['dst']} was edited; regenerate with scripts/snapshot_baseline_v1.py"
    legacy = (BASELINE / "legacy_eval.py").read_text(encoding="utf-8")
    assert _sha(legacy) == MANIFEST["legacy_eval_sha256"]


def test_no_src_imports_left_in_snapshot():
    pattern = re.compile(r"^\s*(from|import)\s+src\.", re.M)
    offenders = [str(p) for p in BASELINE.rglob("*.py") if pattern.search(p.read_text(encoding="utf-8"))]
    assert offenders == []


@pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
def test_snapshot_equals_v1_source_commit_modulo_imports():
    """Undo the import rewrite and compare byte-for-byte with the committed v1 source."""
    commit = MANIFEST["source_commit"]
    undo = re.compile(r"^(\s*(?:from|import)\s+)baseline_v1\.", re.M)

    def git_show(path):
        out = subprocess.run(["git", "show", f"{commit}:{path}"], cwd=REPO_ROOT, capture_output=True, check=True)
        return _lf(out.stdout.decode("utf-8"))

    for entry in MANIFEST["files"]:
        snap = _lf((REPO_ROOT / entry["dst"]).read_text(encoding="utf-8"))
        assert undo.sub(r"\1src.", snap) == git_show(entry["src"]), entry["dst"]

    legacy = _lf((BASELINE / "legacy_eval.py").read_text(encoding="utf-8"))
    for unit in MANIFEST["legacy_units"]:
        source = git_show(unit["src"])
        node = next(n for n in ast.parse(source).body
                    if getattr(n, "name", None) == unit["name"]
                    or any(getattr(t, "id", None) == unit["name"] for t in getattr(n, "targets", [])))
        original = ast.get_source_segment(source, node)
        assert _sha(original) == unit["src_sha256"], unit
        rewritten = re.sub(r"^(\s*(?:from|import)\s+)src\.", r"\1baseline_v1.", original, flags=re.M)
        assert rewritten in legacy, unit["name"]


# --------------------------------------------------------------------------- #
# Offline behaviour of v1 logic
# --------------------------------------------------------------------------- #

def test_v1_msms_plans_valid_paths_on_toy_dag():
    from baseline_v1.api import plan_bfs, plan_msms

    g = nx.DiGraph()
    g.add_edges_from([("a", "b"), ("b", "c"), ("a", "d"), ("d", "c"), ("c", "e")])
    sources, sinks = ["a"], ["c", "e"]
    for paths in (plan_msms(g, sources, sinks, {"a": 1.0}), plan_bfs(g, sources, sinks)):
        assert paths, "planner returned no paths"
        covered = set()
        for path in paths:
            assert path[0] in sources
            assert all(g.has_edge(u, v) for u, v in zip(path, path[1:]))
            covered |= set(path) & set(sinks)
        assert covered == set(sinks)


def test_v1_mastery_update_cypher_and_bounds():
    from baseline_v1.api import update_mastery

    conn = FakeConn()
    update_mastery(conn, "stu-1", "paging", 1)
    query, params = conn.calls[-1]
    assert "MERGE (s)-[r:HAS_MASTERY_OF]->(c)" in query and "SET r.score = $score" in query
    assert params == {"student_id": "stu-1", "concept_id": "paging", "score": 1.0}
    assert isinstance(params["score"], float)
    for bad in (-0.1, 1.01):
        with pytest.raises(ValueError):
            update_mastery(conn, "stu-1", "paging", bad)


def test_v1_hybrid_retriever_initialises_offline(monkeypatch):
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setenv("TRANSFORMERS_OFFLINE", "1")
    from baseline_v1.api import hybrid_retriever

    conn = FakeConn()
    retriever = hybrid_retriever(conn)
    assert retriever.semantic_search.model.get_sentence_embedding_dimension() == 384
    assert retriever.semantic_search.use_hyde is False  # v1 never enables HyDE
    assert retriever.retrieve("what is paging", "stu-1") == []
    assert "db.index.vector.queryNodes('concept_embedding'" in conn.calls[0][0]


def test_fastapi_app_unaffected():
    from src.api.server import app

    paths = {getattr(r, "path", None) for r in app.routes}
    assert {"/", "/api/chat", "/api/compute_path", "/api/roadmap", "/api/auth/login"} <= paths


# --------------------------------------------------------------------------- #
# Live (opt-in): the configured Neo4j instance
# --------------------------------------------------------------------------- #

@pytest.mark.live
def test_live_neo4j_seeded_schema():
    from dotenv import load_dotenv

    load_dotenv(REPO_ROOT / ".env", override=True)
    from baseline_v1.api import connect

    conn = connect()
    try:
        assert conn.driver is not None, "could not connect to NEO4J_URI"
        assert conn.query("MATCH (c:Concept) RETURN count(c) AS n")[0]["n"] > 0
        assert conn.query("MATCH ()-[r:IS_PREREQUISITE_FOR]->() RETURN count(r) AS n")[0]["n"] > 0
        names = {r["name"] for r in conn.query("SHOW VECTOR INDEXES YIELD name RETURN name")}
        assert {"concept_embedding", "pdf_chunk_embedding"} <= names
    finally:
        conn.close()
