"""Phase 4 pipeline changes: pooled Neo4j driver, parallel retrieval enrichment, memory nodes and
surfaced (no longer swallowed) degradations. Offline: fakes only."""
from __future__ import annotations

import contextvars
import threading
import time
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage

from phase4_helpers import FakeLLM, live_catalog


# --------------------------------------------------------------------------- #
# Pooled connection
# --------------------------------------------------------------------------- #

class FakeNeo4jConnection:
    made: list["FakeNeo4jConnection"] = []
    fail = False

    def __init__(self, uri, user, pwd):
        self.driver = None if FakeNeo4jConnection.fail else object()
        self.closed = False
        FakeNeo4jConnection.made.append(self)

    def close(self):
        self.closed = True


@pytest.fixture
def pooled(monkeypatch):
    import src.agents.tools as tools

    FakeNeo4jConnection.made, FakeNeo4jConnection.fail = [], False
    monkeypatch.setattr(tools, "Neo4jConnection", FakeNeo4jConnection)
    monkeypatch.setattr(tools, "_shared_conn", None)
    return tools


def test_one_connection_is_shared_and_not_closed_per_use(pooled):
    a = pooled.get_connection()
    with pooled._managed_connection() as b:
        pass
    assert a is b and len(FakeNeo4jConnection.made) == 1 and not a.closed
    pooled.close_shared_connection()
    assert a.closed and pooled._shared_conn is None
    assert pooled.get_connection() is not a                                       # reconnects after close


def test_a_failed_connection_is_returned_but_never_cached(pooled):
    FakeNeo4jConnection.fail = True
    first = pooled.get_connection()
    assert first.driver is None and pooled._shared_conn is None
    FakeNeo4jConnection.fail = False
    second = pooled.get_connection()
    assert second.driver is not None and pooled.get_connection() is second and len(FakeNeo4jConnection.made) == 2


def test_concurrent_callers_get_one_connection(pooled):
    got = []
    threads = [threading.Thread(target=lambda: got.append(pooled.get_connection())) for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len({id(c) for c in got}) == 1 and len(FakeNeo4jConnection.made) == 1


# --------------------------------------------------------------------------- #
# Parallel enrichment in hybrid_retrieval_tool
# --------------------------------------------------------------------------- #

RESULTS = [
    {"concept": f"Concept {i}", "description": f"Description {i} " * 30, "mastery": 0.1 * i, "hybrid_score": 0.5,
     "embedding": [float(i)] * 3, "graph_neighborhood": {"prerequisites": [f"P{i}"], "downstream": []}}
    for i in range(3)
]
PROBE = contextvars.ContextVar("probe", default="unset")


@pytest.fixture
def retrieval(monkeypatch):
    import src.agents.tools as tools
    import src.retrieval.compressor as compressor

    seen = {"threads": set(), "probe": []}

    def compress(query, text, **kw):
        seen["threads"].add(threading.get_ident())
        seen["probe"].append(PROBE.get())
        time.sleep(0.05 if "Description 0" in text else 0.0)                    # the first result is slowest
        return f"[{query}] {text[:20]}"

    class Conn:
        def query(self, q, params):
            return [{"content": f"chunk for {params['emb'][0]} " * 40}]

    monkeypatch.setattr(compressor, "compress_context", compress)
    monkeypatch.setattr(tools, "get_connection", lambda: Conn())
    monkeypatch.setattr(tools, "HybridRetriever", lambda conn: SimpleNamespace(retrieve=lambda q, s, top_k: list(RESULTS)))
    return SimpleNamespace(tools=tools, seen=seen, conn=Conn())


def test_parallel_enrichment_output_equals_the_sequential_output(retrieval):
    tools = retrieval.tools
    token = PROBE.set("request-42")
    try:
        out = tools.hybrid_retrieval_tool.invoke({"query": "q", "student_id": "stu"})
    finally:
        PROBE.reset(token)
    sequential = "\n".join(["=== Retrieved Knowledge Context ==="] +
                           [tools._enrich_result(retrieval.conn, "q", r) for r in RESULTS])
    assert out == sequential
    assert [out.index(f"Concept {i}") for i in range(3)] == sorted(out.index(f"Concept {i}") for i in range(3))
    assert "Relevant document excerpt" in out
    assert len(retrieval.seen["threads"]) > 1                                     # really ran concurrently
    assert set(retrieval.seen["probe"][:6]) == {"request-42"}                      # contextvars reached the workers


def test_enrichment_failures_still_fall_back_per_result(retrieval, monkeypatch):
    import src.retrieval.compressor as compressor

    def boom(query, text, **kw):
        raise TimeoutError("llm down")

    monkeypatch.setattr(compressor, "compress_context", boom)
    out = retrieval.tools.hybrid_retrieval_tool.invoke({"query": "q", "student_id": "stu"})
    assert "Description 0 Description 0" in out                                   # full description kept


def test_compressor_cache_is_thread_safe(monkeypatch):
    import src.retrieval.compressor as compressor

    class LLM:
        def invoke(self, messages):
            return AIMessage(content="relevant sentence " * 5)

    monkeypatch.setattr(compressor, "get_chat_model", lambda **kw: LLM())
    monkeypatch.setattr(compressor, "_MAX_CACHE", 8)
    compressor.clear_compression_cache()
    errors = []

    def work(i):
        try:
            for j in range(40):
                compressor.compress_context(f"q{(i * 40 + j) % 23}", "x" * 300 + str(j % 5))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == [] and len(compressor._compression_cache) <= 8
    compressor.clear_compression_cache()


# --------------------------------------------------------------------------- #
# Memory nodes
# --------------------------------------------------------------------------- #

def test_memory_nodes_make_v1s_calls(monkeypatch):
    import src.agents.memory_agent as mem

    calls = {}
    monkeypatch.setattr(mem, "recall_memory_tool", SimpleNamespace(invoke=lambda a: calls.setdefault("recall", a) and "M"))
    monkeypatch.setattr(mem, "store_memory_tool", SimpleNamespace(invoke=lambda a: calls.setdefault("store", a)))
    assert mem.memory_recall_node({"user_input": "why paging", "student_id": "stu"}) == {"long_term_memory": "M"}
    assert calls["recall"] == {"query": "why paging", "student_id": "stu"}
    state = {"student_id": "stu", "user_input": "u", "route": "diagnose", "final_response": "F" * 400,
             "affected_concepts": ["dl-backpropagation"], "misconception_detected": True}
    assert mem.memory_writer_node(state) == {}
    assert calls["store"] == {"student_id": "stu", "memory_type": "diagnose",
                              "content": f"User said: u | Route: diagnose | Tutor taught: {'F' * 300}",
                              "topics": "dl-backpropagation", "importance": 0.8}


def test_memory_record_matches_frozen_v1s_tutor_store_call():
    import inspect

    import baseline_v1.agents.tutor_agent as v1_tutor
    from src.agents.memory_agent import memory_record

    src = inspect.getsource(v1_tutor.tutor_node)
    for fragment in ('f"User said: {user_input} | "', 'f"Route: {state.get(\'route\', \'retrieve\')} | "',
                     'f"Tutor taught: {final_content[:300]}"',
                     '"importance": 0.8 if state.get("misconception_detected", False) else 0.5'):
        assert fragment in src
    rec = memory_record({"student_id": "s", "user_input": "x", "final_response": "y"})
    assert rec == {"student_id": "s", "memory_type": "retrieve", "content": "User said: x | Route: retrieve | Tutor taught: y",
                   "topics": "retrieve", "importance": 0.5}


# --------------------------------------------------------------------------- #
# Degradations are surfaced
# --------------------------------------------------------------------------- #

def test_planner_surfaces_path_generation_failures(monkeypatch):
    import src.agents.planner_agent as planner

    def boom(args):
        raise RuntimeError("msms failed")

    monkeypatch.setattr(planner, "generate_paths_tool", SimpleNamespace(invoke=boom))
    out = planner.planner_node({"student_id": "s", "misconception_detected": True, "affected_concepts": ["a"]})
    assert out["learning_paths"] == [] and out["pipeline_warnings"] == [
        {"stage": "planner", "error": "generate_paths_tool failed: RuntimeError: msms failed"}]


def test_planner_surfaces_a_swallowed_plan_query(monkeypatch):
    import src.agents.tools as tools

    monkeypatch.setattr(tools, "get_connection", lambda: SimpleNamespace(query=lambda q, p: None))
    import src.agents.planner_agent as planner

    out = planner.planner_node({"student_id": "s", "active_plan": ["c1", "c2"]})
    assert out["learning_paths"] == ["c1", "c2"]
    assert "query returned None" in out["pipeline_warnings"][0]["error"]


@pytest.fixture
def tutor(monkeypatch):
    import src.agents.concepts as concepts
    import src.agents.tutor_agent as tutor_mod
    import src.retrieval.crag as crag_mod

    cat = live_catalog()
    monkeypatch.setattr(concepts, "get_active_catalog", lambda **kw: cat)
    monkeypatch.setattr(tutor_mod, "hybrid_retrieval_tool", SimpleNamespace(invoke=lambda a: "context " * 20))

    def run(answer, crag_llm, **state):
        llm = FakeLLM([AIMessage(content=answer)])
        monkeypatch.setattr(tutor_mod, "get_chat_model", lambda **kw: llm)
        monkeypatch.setattr(crag_mod, "get_chat_model", lambda **kw: crag_llm)
        return tutor_mod.tutor_node({"student_id": "s", "user_input": "explain", "chat_history": [], **state})

    return run


def test_tutor_reports_crag_outcomes(tutor):
    out = tutor("A" * 150, FakeLLM(["GROUNDED"]))
    assert out["crag"] == {"checked": True, "corrected": False, "error": None, "skipped": None}
    out = tutor("A" * 150, FakeLLM(["UNGROUNDED: x", "B" * 120]))
    assert out["crag"]["corrected"] and out["final_response"] == "B" * 120

    class Down:
        def invoke(self, messages):
            raise TimeoutError("verifier down")

    out = tutor("A" * 150, Down())
    assert out["final_response"] == "A" * 150
    assert out["crag"]["error"] == "verifier: TimeoutError: verifier down" and not out["crag"]["checked"]
    assert out["pipeline_warnings"] == [{"stage": "crag", "error": "verifier: TimeoutError: verifier down"}]
    assert tutor("short", FakeLLM([]))["crag"]["skipped"] == "answer of 100 characters or fewer"


def test_tutor_surfaces_concept_map_failures(tutor, monkeypatch):
    import src.agents.tools as tools

    monkeypatch.setattr(tools, "get_connection", lambda: SimpleNamespace(query=lambda q, p: None))
    out = tutor("short", FakeLLM([]), active_plan=["dl-backpropagation"])
    assert out["pipeline_warnings"][0]["stage"] == "tutor_concept_map"

    def boom():
        raise RuntimeError("no driver")

    monkeypatch.setattr(tools, "get_connection", boom)
    out = tutor("short", FakeLLM([]), active_plan=["dl-backpropagation"])
    assert out["pipeline_warnings"] == [{"stage": "tutor_concept_map", "error": "RuntimeError: no driver"}]


def test_tutor_no_longer_writes_memory_itself():
    import src.agents.tutor_agent as tutor_mod

    assert not hasattr(tutor_mod, "store_memory_tool")


# --------------------------------------------------------------------------- #
# Audit fixes #5 and #12b: enrichment/compression failures surfaced; encode lock
# --------------------------------------------------------------------------- #

def test_the_warning_collector_reaches_worker_threads_and_is_scoped():
    from langchain_core.runnables.config import ContextThreadPoolExecutor

    from src.agents.guardrails import collect_pipeline_warnings, report_pipeline_warning

    report_pipeline_warning("outside", "no collector: logged only")             # must not raise
    with collect_pipeline_warnings() as outer:
        with ContextThreadPoolExecutor(max_workers=3) as pool:
            for f in [pool.submit(report_pipeline_warning, "worker", f"w{i}") for i in range(3)]:
                f.result()
        with collect_pipeline_warnings() as inner:
            report_pipeline_warning("inner", "x")
        report_pipeline_warning("outer", "y")
    assert sorted(w["error"] for w in outer if w["stage"] == "worker") == ["w0", "w1", "w2"]
    assert inner == [{"stage": "inner", "error": "x"}] and outer[-1] == {"stage": "outer", "error": "y"}
    assert all(w["stage"] != "inner" for w in outer)


def test_every_enrichment_failure_reaches_the_tutors_pipeline_warnings(monkeypatch):
    """The three former bare `except Exception: pass` blocks, plus a None from the frozen db layer:
    each still falls back, and each becomes a warning on the Tutor's output (through the LangChain
    tool run and the enrichment worker threads)."""
    import src.agents.concepts as concepts
    import src.agents.tools as tools
    import src.agents.tutor_agent as tutor_mod
    import src.retrieval.compressor as compressor

    def compress(query, text, **kw):
        raise TimeoutError("compressor down")

    class Conn:
        def query(self, q, params):
            emb = params["emb"][0]
            if emb == 0.0:
                raise ConnectionError("aura reset")
            if emb == 1.0:
                return None                                   # what the frozen db layer returns on error
            return [{"content": "chunk text " * 40}]

    monkeypatch.setattr(compressor, "compress_context", compress)
    monkeypatch.setattr(tools, "get_connection", lambda: Conn())
    monkeypatch.setattr(tools, "HybridRetriever", lambda conn: SimpleNamespace(retrieve=lambda q, s, top_k: list(RESULTS)))
    cat = live_catalog()
    monkeypatch.setattr(concepts, "get_active_catalog", lambda **kw: cat)
    monkeypatch.setattr(tutor_mod, "get_chat_model", lambda **kw: FakeLLM([AIMessage(content="short")]))

    out = tutor_mod.tutor_node({"student_id": "s", "user_input": "explain", "chat_history": []})
    warnings = [w for w in out["pipeline_warnings"] if w["stage"] == "retrieval_enrichment"]
    errors = sorted(w["error"] for w in warnings)
    assert len(warnings) == 6, errors
    assert sum("description compression" in e and "TimeoutError: compressor down" in e for e in errors) == 3
    assert any("PDF-chunk lookup for 'Concept 0' failed (ConnectionError: aura reset)" in e for e in errors)
    assert any("PDF-chunk lookup for 'Concept 1' failed (query returned None)" in e for e in errors)
    assert any("excerpt compression for 'Concept 2'" in e for e in errors)
    # The fallbacks are unchanged: full descriptions, and the uncompressed excerpt for Concept 2.
    assert "Description 0 Description 0" in out["retrieved_context"]
    assert out["retrieved_context"].count("Relevant document excerpt") == 1


def test_a_compressor_llm_error_is_reported_and_not_cached(monkeypatch):
    import src.retrieval.compressor as compressor
    from src.agents.guardrails import collect_pipeline_warnings

    calls = []

    class LLM:
        def invoke(self, messages):
            calls.append(1)
            if len(calls) == 1:
                raise TimeoutError("transient")
            return AIMessage(content="the relevant sentence, long enough to keep " * 2)

    monkeypatch.setattr(compressor, "get_chat_model", lambda **kw: LLM())
    compressor.clear_compression_cache()
    chunk = "some long chunk text " * 20
    with collect_pipeline_warnings() as warnings:
        first = compressor.compress_context("q", chunk)
        assert first == chunk and compressor._cache_key("q", chunk) not in compressor._compression_cache
        second = compressor.compress_context("q", chunk)                         # retried, not served from cache
    assert len(calls) == 2 and second.startswith("the relevant sentence")
    assert compressor._compression_cache[compressor._cache_key("q", chunk)] == second
    assert warnings == [{"stage": "compression",
                         "error": "context compression failed (TimeoutError: transient); uncompressed text used"}]
    compressor.clear_compression_cache()


def test_hybrid_search_encodes_under_the_shared_lock(monkeypatch):
    import numpy as np

    import src.retrieval.hybrid_search as hs
    import src.retrieval.search as search

    held = []

    class Model:
        def encode(self, text):
            held.append(search.ENCODE_LOCK.locked())
            return np.zeros(3)

    monkeypatch.setattr(search, "_get_sentence_transformer", lambda name: Model())
    embed = hs.default_embed_fn()
    assert embed("hello") == [0.0, 0.0, 0.0] and held == [True]
    assert not search.ENCODE_LOCK.locked()
