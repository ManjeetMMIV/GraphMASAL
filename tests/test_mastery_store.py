"""
Tests for ``src.mastery.store`` (fail-loud Neo4j mastery writes), the policy flag, the Diagnoser /
Tutor wiring, and parity between ``hard_reset_v1`` and the frozen ``baseline_v1`` code.

Offline: an in-memory fake driver interprets the store's ``// mastery:<step>`` statements with
transaction rollback. One ``live`` test (GRAPHMASAL_LIVE=1) runs the real Cypher against the
configured Neo4j instance with a throwaway student that it deletes afterwards.
"""
from __future__ import annotations

import copy
import operator
import os
import re
import typing
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from src.mastery.store import (POLICY_ENV, AmbiguousConceptError, MasteryStore, MasteryWriteError,
                               UnknownConceptError, active_policy_name)
from src.mastery.tracker import (BKT_SEVERITY_V2, HARD_RESET_V1, SEVERITIES, MasteryTracker, Observation)

REPO_ROOT = Path(__file__).resolve().parents[1]
V2 = MasteryTracker(BKT_SEVERITY_V2)
V1 = MasteryTracker(HARD_RESET_V1)
GD, BP, MLP, REG = "dl-gradient-descent", "dl-backpropagation", "dl-multilayer-perceptrons", "dl-regularization"
CHAIN = {GD: "Gradient Descent", BP: "Backpropagation", MLP: "Multilayer Perceptrons", REG: "Regularization"}
CHAIN_EDGES = [(GD, BP), (BP, MLP), (MLP, REG)]          # GD -> BP -> MLP -> REG


# --------------------------------------------------------------------------- #
# In-memory Neo4j fake
# --------------------------------------------------------------------------- #

class FakeGraph:
    """Concepts, prerequisite edges, students and HAS_MASTERY_OF edges (a list per pair, so
    duplicate edges can be modelled). ``fail_on`` maps a step tag to an exception to raise."""

    def __init__(self, concepts: dict[str, str], prereqs=(), mastery: dict | None = None):
        self.concepts = dict(concepts)
        self.prereqs = list(prereqs)
        self.students: dict[str, dict] = {}
        self.mastery: dict[tuple[str, str], list[dict]] = {}
        for (sid, cid), score in (mastery or {}).items():
            self.students.setdefault(sid, {"name": sid})
            self.mastery[(sid, cid)] = [{"score": score}]
        self.queries: list[tuple[str, dict]] = []
        self.fail_on: dict[str, Exception] = {}
        self.write_count_delta = 0
        self.sessions: list[dict] = []

    def score(self, sid: str, cid: str):
        edges = self.mastery.get((sid, cid))
        return edges[0].get("score") if edges else None

    def edge(self, sid: str, cid: str) -> dict:
        return self.mastery[(sid, cid)][0]

    def tags(self) -> list[str]:
        return [tag for tag, _ in self.queries]


class FakeTx:
    def __init__(self, graph: FakeGraph):
        self.g = graph

    def run(self, query: str, **params):
        tag = re.match(r"// mastery:(\w+)", query).group(1)
        self.g.queries.append((tag, params))
        if tag in self.g.fail_on:
            raise self.g.fail_on[tag]
        return getattr(self, f"_{tag}")(query, **params)

    def _lock_student(self, query, student_id):
        st = self.g.students.setdefault(student_id, {"name": student_id})
        st["mastery_version"] = st.get("mastery_version", 0) + 1
        return [{"version": st["mastery_version"]}]

    def _resolve_concept(self, query, concept_id):
        ids = sorted({cid for cid, name in self.g.concepts.items()
                      if cid == concept_id or (name or "").lower() == concept_id.lower()})
        return [{"id": i} for i in ids]

    def _read_score(self, query, student_id, concept_id):
        return [{"score": e.get("score")} for e in self.g.mastery.get((student_id, concept_id), [])]

    def _read_dependents(self, query, student_id, concept_id):
        max_depth = int(re.search(r"\*1\.\.(\d+)\]", query).group(1))
        depth, frontier = {}, [concept_id]
        for d in range(1, max_depth + 1):
            frontier = sorted({v for u, v in self.g.prereqs if u in frontier})
            for v in frontier:
                if v != concept_id:
                    depth.setdefault(v, d)
        rows = [{"id": v, "depth": d, "score": e.get("score")}
                for v, d in depth.items() for e in self.g.mastery.get((student_id, v), [])]
        return sorted(rows, key=lambda r: (r["depth"], r["id"]))

    def _write(self, query, student_id, writes, policy):
        assert student_id in self.g.students
        n = 0
        for w in writes:
            if w["concept_id"] not in self.g.concepts:
                continue
            edges = self.g.mastery.setdefault((student_id, w["concept_id"]), [{}])
            for e in edges:
                e.update({"score": w["score"], "policy": policy, "updated_at": "now"})
                n += 1
        return [{"written": n + self.g.write_count_delta}]


class FakeSession:
    def __init__(self, graph: FakeGraph):
        self.g = graph

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute_write(self, fn, *args):
        """Commit on success, roll back (restore the snapshot) on any exception."""
        snapshot = copy.deepcopy((self.g.students, self.g.mastery))
        try:
            return fn(FakeTx(self.g), *args)
        except BaseException:
            self.g.students, self.g.mastery = snapshot
            raise


class FakeDriver:
    def __init__(self, graph: FakeGraph):
        self.g = graph

    def session(self, **kwargs):
        self.g.sessions.append(kwargs)
        return FakeSession(self.g)


class FakeConn:
    def __init__(self, graph: FakeGraph | None):
        self.driver = FakeDriver(graph) if graph is not None else None
        self.closed = False

    def close(self):
        self.closed = True


def chain_graph(scores: dict[str, float] | None = None, student: str = "stu") -> FakeGraph:
    return FakeGraph(CHAIN, CHAIN_EDGES, {(student, cid): s for cid, s in (scores or {}).items()})


def expected(tracker, scores, cid, obs, deps=None):
    return tracker.update(scores, cid, obs, deps)


@pytest.fixture(autouse=True)
def default_policy(monkeypatch):
    monkeypatch.delenv(POLICY_ENV, raising=False)


# --------------------------------------------------------------------------- #
# Policy flag
# --------------------------------------------------------------------------- #

def test_policy_flag_defaults_to_v2_and_validates(monkeypatch):
    assert active_policy_name() == BKT_SEVERITY_V2
    assert MasteryStore(FakeConn(chain_graph())).tracker.policy == BKT_SEVERITY_V2
    monkeypatch.setenv(POLICY_ENV, "  ")
    assert active_policy_name() == BKT_SEVERITY_V2
    monkeypatch.setenv(POLICY_ENV, " hard_reset_v1 ")
    assert MasteryStore(FakeConn(chain_graph())).tracker.policy == HARD_RESET_V1
    monkeypatch.setenv(POLICY_ENV, "bkt_v3")
    with pytest.raises(ValueError, match="not a mastery policy"):
        MasteryStore(FakeConn(chain_graph()))


# --------------------------------------------------------------------------- #
# Store: happy paths
# --------------------------------------------------------------------------- #

def test_v2_misconception_updates_concept_and_propagates_in_one_transaction():
    start = {GD: 0.9, BP: 0.9, MLP: 0.9, REG: 0.9}
    g = chain_graph(start)
    update = MasteryStore(FakeConn(g)).record_misconception("stu", GD, "severe")
    want = expected(V2, start, GD, Observation.misconception("severe"), {BP: 1, MLP: 2, REG: 3})
    assert update == want
    assert g.score("stu", GD) == pytest.approx(want.new_score)
    assert g.score("stu", BP) == pytest.approx(0.75)                       # depth 1, capped drop
    assert 0.75 < g.score("stu", MLP) < 0.9                                 # depth 2, attenuated
    assert g.score("stu", REG) == 0.9                                       # depth 3 > max_depth
    assert g.tags() == ["lock_student", "resolve_concept", "read_score", "read_dependents", "write"]
    assert g.edge("stu", GD)["policy"] == BKT_SEVERITY_V2 and g.students["stu"]["mastery_version"] == 1
    write_params = g.queries[-1][1]
    assert write_params["policy"] == BKT_SEVERITY_V2
    assert [w["concept_id"] for w in write_params["writes"]] == [GD, BP, MLP]


def test_correct_check_creates_the_edge_from_p_init_without_reading_dependents():
    g = chain_graph()
    update = MasteryStore(FakeConn(g)).record_correct_check("new-student", BP)
    assert update.prior is None and update.new_score == pytest.approx(0.6927, abs=1e-4)
    assert g.score("new-student", BP) == pytest.approx(update.new_score)
    assert g.students["new-student"] == {"name": "new-student", "mastery_version": 1}    # MERGEd
    assert g.tags() == ["lock_student", "resolve_concept", "read_score", "write"]


def test_concept_resolves_by_case_insensitive_name():
    g = chain_graph()
    update = MasteryStore(FakeConn(g)).record_correct_check("stu", "backPROPagation")
    assert update.concept_id == BP and g.score("stu", BP) is not None


def test_legacy_v1_zero_prior_is_clamped_not_rejected():
    g = chain_graph({GD: 0.0})
    update = MasteryStore(FakeConn(g)).record_correct_check("stu", GD)
    assert update.prior == 0.0 and update.new_score == pytest.approx(step_from(0.01))


def step_from(p: float) -> float:
    return V2.update({"x": p}, "x", Observation.correct_check()).new_score


def test_hard_reset_v1_store_writes_zero_and_one_and_never_propagates():
    start = {GD: 0.9, BP: 0.9}
    g = chain_graph(start)
    store = MasteryStore(FakeConn(g), V1)
    store.record_misconception("stu", GD, "minor")
    assert g.score("stu", GD) == 0.0 and g.score("stu", BP) == 0.9
    assert "read_dependents" not in g.tags()
    store.record_correct_check("stu", GD)
    assert g.score("stu", GD) == 1.0 and g.edge("stu", GD)["policy"] == HARD_RESET_V1


# --------------------------------------------------------------------------- #
# Store: fail-loud
# --------------------------------------------------------------------------- #

def test_unknown_concept_raises_and_commits_nothing():
    g = chain_graph({GD: 0.9})
    before = copy.deepcopy((g.students, g.mastery))
    with pytest.raises(UnknownConceptError, match="qc-no-cloning"):
        MasteryStore(FakeConn(g)).record_misconception("stu", "qc-no-cloning", "minor")
    assert "write" not in g.tags() and (g.students, g.mastery) == before


def test_ambiguous_concept_raises():
    g = FakeGraph({"paging": "Paging", "paging-2": "PAGING"})
    with pytest.raises(AmbiguousConceptError, match="2 concepts"):
        MasteryStore(FakeConn(g)).record_correct_check("stu", "paging")
    assert "write" not in g.tags()


@pytest.mark.parametrize("corrupt", [None, "high", True, 1.5, -0.2, float("nan")])
def test_corrupt_stored_score_raises(corrupt):
    g = chain_graph({GD: corrupt})
    with pytest.raises(MasteryWriteError):
        MasteryStore(FakeConn(g)).record_correct_check("stu", GD)
    assert "write" not in g.tags() and g.score("stu", GD) is corrupt


def test_corrupt_dependent_score_raises():
    g = chain_graph({GD: 0.9, BP: "n/a"})
    with pytest.raises(MasteryWriteError, match="non-numeric"):
        MasteryStore(FakeConn(g)).record_misconception("stu", GD, "severe")
    assert g.score("stu", GD) == 0.9


def test_duplicate_mastery_edges_raise():
    g = chain_graph({GD: 0.9})
    g.mastery[("stu", GD)].append({"score": 0.4})
    with pytest.raises(MasteryWriteError, match="2 HAS_MASTERY_OF edges"):
        MasteryStore(FakeConn(g)).record_correct_check("stu", GD)


def test_write_count_mismatch_raises_and_rolls_back():
    g = chain_graph({GD: 0.9})
    g.write_count_delta = -1
    with pytest.raises(MasteryWriteError, match="expected to write 1"):
        MasteryStore(FakeConn(g)).record_correct_check("stu", GD)
    assert g.score("stu", GD) == 0.9 and "mastery_version" not in g.students["stu"]


@pytest.mark.parametrize("step", ["lock_student", "resolve_concept", "read_score", "write"])
def test_neo4j_errors_propagate_and_are_never_swallowed(step):
    g = chain_graph({GD: 0.9})
    boom = RuntimeError(f"neo4j down at {step}")
    g.fail_on[step] = boom
    with pytest.raises(MasteryWriteError, match=f"neo4j down at {step}") as info:
        MasteryStore(FakeConn(g)).record_correct_check("stu", GD)
    assert info.value.__cause__ is boom and g.score("stu", GD) == 0.9


def test_missing_driver_raises():
    with pytest.raises(MasteryWriteError, match="no Neo4j driver"):
        MasteryStore(FakeConn(None)).record_correct_check("stu", GD)


@pytest.mark.parametrize("args,exc", [
    (("", GD, Observation.correct_check()), ValueError),
    (("stu", None, Observation.correct_check()), ValueError),
    (("stu", "  ", Observation.correct_check()), ValueError),
    (("stu", GD, "correct"), TypeError),
])
def test_invalid_arguments_raise_before_touching_neo4j(args, exc):
    g = chain_graph()
    with pytest.raises(exc):
        MasteryStore(FakeConn(g)).record_observation(*args)
    assert g.queries == [] and g.sessions == []


def test_invalid_severity_raises_before_touching_neo4j():
    g = chain_graph()
    with pytest.raises(ValueError):
        MasteryStore(FakeConn(g)).record_misconception("stu", GD, "catastrophic")
    assert g.queries == []


def test_store_rejects_a_non_tracker():
    with pytest.raises(TypeError):
        MasteryStore(FakeConn(chain_graph()), tracker="bkt_severity_v2")


# --------------------------------------------------------------------------- #
# Agent wiring (stubbed LLM, fake Neo4j through src.agents.tools.get_connection)
# --------------------------------------------------------------------------- #

class FakeLLM:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[list] = []
        self.configs: list = []
        self.bound: list[str] = []

    def bind_tools(self, tools):
        self.bound = [t.name for t in tools]
        return self

    def invoke(self, messages, config=None, **kwargs):
        self.calls.append(list(messages))
        self.configs.append(config)
        return self.responses.pop(0)


def tool_call(name, i=1, **args):
    return {"name": name, "args": args, "id": f"call_{i}"}


@pytest.fixture
def agent_env(monkeypatch):
    """Routes every tools._managed_connection() to one fake graph, whose concepts are the active catalog."""
    import src.agents.concepts as concepts
    import src.agents.tools as tools

    g = chain_graph({GD: 0.9, BP: 0.9, MLP: 0.9}, student="stu")
    monkeypatch.setattr(tools, "get_connection", lambda: FakeConn(g))
    catalog = concepts.ConceptCatalog.from_rows([{"id": c, "name": n, "description": ""} for c, n in CHAIN.items()])
    monkeypatch.setattr(concepts, "get_active_catalog", lambda **kw: catalog)
    return g


def run_diagnoser(monkeypatch, calls):
    import src.agents.diagnoser_agent as diag

    llm = FakeLLM([AIMessage(content="", tool_calls=calls)])
    monkeypatch.setattr(diag, "get_chat_model", lambda **kw: llm)
    out = diag.diagnoser_node({"student_id": "stu", "user_input": "Backprop needs no chain rule", "chat_history": []})
    return out, llm


def test_misconception_tool_schema_requires_a_severity_enum():
    from langchain_core.utils.function_calling import convert_to_openai_tool

    from src.agents.tools import record_misconception_tool

    params = convert_to_openai_tool(record_misconception_tool)["function"]["parameters"]
    assert set(params["required"]) == {"student_id", "concept_id", "severity"}
    assert params["properties"]["severity"]["enum"] == ["minor", "moderate", "severe"]


def test_diagnoser_records_the_llm_severity(agent_env, monkeypatch):
    out, llm = run_diagnoser(monkeypatch, [tool_call("record_misconception_tool", student_id="stu",
                                                     concept_id=BP, severity="minor")])
    assert llm.bound == ["record_misconception_tool"]
    assert out == {"misconception_detected": True, "affected_concepts": [BP], "mastery_write_errors": []}
    want = expected(V2, {BP: 0.9, MLP: 0.9}, BP, Observation.misconception("minor"), {MLP: 1})
    assert agent_env.score("stu", BP) == pytest.approx(want.new_score)
    assert agent_env.score("stu", BP) > 0.7                                    # a slip, not a wipe-out


def test_diagnoser_counts_one_statement_once_with_the_most_severe_flag(agent_env, monkeypatch):
    out, _ = run_diagnoser(monkeypatch, [
        tool_call("record_misconception_tool", 1, student_id="stu", concept_id=BP, severity="minor"),
        tool_call("record_misconception_tool", 2, student_id="stu", concept_id=BP, severity="severe"),
    ])
    assert out["affected_concepts"] == [BP]
    assert [t for t in agent_env.tags() if t == "write"] == ["write"]
    want = expected(V2, {BP: 0.9, MLP: 0.9}, BP, Observation.misconception("severe"), {MLP: 1})
    assert agent_env.score("stu", BP) == pytest.approx(want.new_score)


def test_diagnoser_surfaces_unknown_concepts_and_keeps_going(agent_env, monkeypatch):
    out, _ = run_diagnoser(monkeypatch, [
        tool_call("record_misconception_tool", 1, student_id="stu", concept_id="qc-no-cloning", severity="severe"),
        tool_call("record_misconception_tool", 2, student_id="stu", concept_id=GD, severity="moderate"),
    ])
    # Only the recorded concept is affected; the rejected one is surfaced, never reported as lowered.
    assert out["misconception_detected"] is True and out["affected_concepts"] == [GD]
    [err] = out["mastery_write_errors"]
    assert err["agent"] == "Diagnoser" and err["concept_id"] == "qc-no-cloning" and "no Concept" in err["error"]
    assert agent_env.score("stu", GD) < 0.9                                     # the known concept was recorded
    _, llm = run_tutor(monkeypatch, [], **out)
    prompt = llm.calls[0][0].content
    assert f"The student has a misconception about: {[GD]}." in prompt and "qc-no-cloning" not in prompt


def test_diagnoser_reports_no_misconception_when_every_flagged_concept_is_rejected(agent_env, monkeypatch):
    out, _ = run_diagnoser(monkeypatch, [tool_call("record_misconception_tool", student_id="stu",
                                                   concept_id="qc-no-cloning", severity="severe")])
    assert out["misconception_detected"] is False and out["affected_concepts"] == []
    [err] = out["mastery_write_errors"]
    assert err["concept_id"] == "qc-no-cloning" and "no Concept" in err["error"]
    assert "write" not in agent_env.tags() and "mastery_version" not in agent_env.students["stu"]   # rolled back
    _, llm = run_tutor(monkeypatch, [], **out)
    assert "has been lowered" not in llm.calls[0][0].content


@pytest.mark.parametrize("severity", ["catastrophic", None])
def test_diagnoser_rejects_invalid_severity_and_writes_nothing(agent_env, monkeypatch, severity):
    with pytest.raises(ValueError):
        run_diagnoser(monkeypatch, [
            tool_call("record_misconception_tool", 1, student_id="stu", concept_id=GD, severity="minor"),
            tool_call("record_misconception_tool", 2, student_id="stu", concept_id=BP, severity=severity),
        ])
    assert agent_env.queries == []


def test_diagnoser_does_not_swallow_neo4j_errors(agent_env, monkeypatch):
    agent_env.fail_on["write"] = RuntimeError("aura unavailable")
    with pytest.raises(MasteryWriteError, match="aura unavailable"):
        run_diagnoser(monkeypatch, [tool_call("record_misconception_tool", student_id="stu", concept_id=BP,
                                              severity="moderate")])


def test_diagnoser_without_tool_calls_records_nothing(agent_env, monkeypatch):
    out, _ = run_diagnoser(monkeypatch, [])
    assert out == {"misconception_detected": False, "affected_concepts": [], "mastery_write_errors": []}
    assert agent_env.queries == []


def run_tutor(monkeypatch, first_calls, followup="Correct! Next we cover MLPs.", **state):
    import src.agents.tutor_agent as tutor

    llm = FakeLLM([AIMessage(content="", tool_calls=first_calls), AIMessage(content=followup)])
    monkeypatch.setattr(tutor, "get_chat_model", lambda **kw: llm)
    monkeypatch.setattr(tutor, "hybrid_retrieval_tool", SimpleNamespace(invoke=lambda args: ""))
    out = tutor.tutor_node({"student_id": "stu", "user_input": "It applies the chain rule backwards",
                            "chat_history": [], "learning_pace": "normal", **state})
    return out, llm


def test_tutor_records_a_correct_check_as_bkt_evidence(agent_env, monkeypatch):
    out, llm = run_tutor(monkeypatch, [tool_call("record_correct_check_tool", student_id="stu", concept_id=BP)])
    assert llm.bound == ["record_correct_check_tool"]
    assert agent_env.score("stu", BP) == pytest.approx(step_from(0.9))          # recovery, not a jump to 1.0
    assert out["final_response"] == "Correct! Next we cover MLPs." and out["mastery_write_errors"] == []
    [tool_msg] = [m for m in llm.calls[1] if isinstance(m, ToolMessage)]
    assert tool_msg.content.startswith("Recorded.") and BP in tool_msg.content


def test_tutor_ignores_an_llm_supplied_student_id(agent_env, monkeypatch):
    # The LLM names another student; the check must still be recorded for the turn's student.
    out, llm = run_tutor(monkeypatch, [tool_call("record_correct_check_tool", student_id="student_123",
                                                 concept_id=BP)])
    assert set(agent_env.students) == {"stu"}                                   # no phantom Student node
    assert {p["student_id"] for _, p in agent_env.queries if "student_id" in p} == {"stu"}
    assert agent_env.score("stu", BP) == pytest.approx(step_from(0.9))
    assert out["mastery_write_errors"] == []
    [tool_msg] = [m for m in llm.calls[1] if isinstance(m, ToolMessage)]
    assert "'stu'" in tool_msg.content and "student_123" not in tool_msg.content


def test_tutor_surfaces_unknown_concepts_and_keeps_going(agent_env, monkeypatch):
    out, llm = run_tutor(monkeypatch, [tool_call("record_correct_check_tool", student_id="stu",
                                                 concept_id="What is Motion?")])
    [err] = out["mastery_write_errors"]
    assert err == {"agent": "Tutor", "concept_id": "What is Motion?", "error": err["error"]}
    assert "no Concept" in err["error"] and out["final_response"]
    [tool_msg] = [m for m in llm.calls[1] if isinstance(m, ToolMessage)]
    assert tool_msg.content.startswith("Not recorded")


def test_tutor_does_not_swallow_neo4j_errors(agent_env, monkeypatch):
    agent_env.fail_on["read_score"] = RuntimeError("timeout")
    with pytest.raises(MasteryWriteError, match="timeout"):
        run_tutor(monkeypatch, [tool_call("record_correct_check_tool", student_id="stu", concept_id=BP)])


def test_tutor_and_diagnoser_errors_accumulate_in_state():
    from src.agents.state import AgentState

    hints = typing.get_type_hints(AgentState, include_extras=True)
    assert hints["mastery_write_errors"].__metadata__ == (operator.add,)

    from src.agents.workflow import build_graph

    assert {"Router", "MemoryRecall", "Diagnoser", "Planner", "Tutor", "MemoryWriter"} <= set(build_graph().get_graph().nodes)


# --------------------------------------------------------------------------- #
# Parity with the frozen v1 code (baseline_v1 is only monkeypatched at runtime, never edited)
# --------------------------------------------------------------------------- #

class RecordingConn:
    """v1 ``Neo4jConnection`` stand-in: records every Cypher call and returns no rows."""

    def __init__(self):
        self.calls: list[tuple[str, dict | None]] = []

    def query(self, query, parameters=None, db=None):
        self.calls.append((query, parameters))
        return []

    def close(self):
        pass


def test_frozen_v1_diagnoser_writes_what_hard_reset_v1_computes(monkeypatch):
    import baseline_v1.agents.diagnoser_agent as v1_diag
    import baseline_v1.agents.tools as v1_tools

    conn = RecordingConn()
    monkeypatch.setattr(v1_tools, "get_connection", lambda: conn)
    # The LLM even proposes 0.7: frozen v1 ignores it and writes 0.0 itself.
    llm = FakeLLM([AIMessage(content="", tool_calls=[tool_call("update_mastery_tool", student_id="stu-1",
                                                               concept_id="paging", mastery_score=0.7)])])
    monkeypatch.setattr(v1_diag, "get_chat_model", lambda **kw: llm)
    out = v1_diag.diagnoser_node({"student_id": "stu-1", "user_input": "Paging has external fragmentation",
                                  "chat_history": []})
    assert out == {"misconception_detected": True, "affected_concepts": ["paging"]}
    writes = [p for q, p in conn.calls if "HAS_MASTERY_OF" in q and p and "score" in p]
    assert writes == [{"student_id": "stu-1", "concept_id": "paging", "score": 0.0}]
    for sev in SEVERITIES:
        assert V1.update({"paging": 0.9}, "paging", Observation.misconception(sev)).new_score == writes[0]["score"]


def test_frozen_v1_tutor_instructs_a_score_of_one_on_a_correct_check():
    source = (REPO_ROOT / "baseline_v1" / "agents" / "tutor_agent.py").read_text(encoding="utf-8")
    assert "set their mastery score to 1.0" in source
    assert V1.update({}, "paging", Observation.correct_check()).new_score == 1.0


# --------------------------------------------------------------------------- #
# Live (opt-in): real Cypher against the configured Neo4j instance
# --------------------------------------------------------------------------- #

@pytest.mark.live
def test_live_store_round_trip_with_throwaway_student():
    from dotenv import load_dotenv

    from src.graph.db import Neo4jConnection

    load_dotenv(REPO_ROOT / ".env", override=True)
    conn = Neo4jConnection(os.environ["NEO4J_URI"], os.environ["NEO4J_USERNAME"], os.environ["NEO4J_PASSWORD"])
    assert conn.driver is not None, "could not connect to NEO4J_URI"
    sid = f"pytest-mastery-{uuid.uuid4().hex[:10]}"
    try:
        [pair] = conn.query("MATCH (c:Concept)-[:IS_PREREQUISITE_FOR]->(d:Concept) "
                            "RETURN c.id AS c, d.id AS d ORDER BY c, d LIMIT 1")
        c, d = pair["c"], pair["d"]
        store = MasteryStore(conn, V2)
        for cid in (c, d):
            for _ in range(3):
                store.record_correct_check(sid, cid)
        scores = {r["id"]: r["score"] for r in conn.query(
            "MATCH (:Student {id: $sid})-[r:HAS_MASTERY_OF]->(c:Concept) RETURN c.id AS id, r.score AS score",
            {"sid": sid})}
        assert scores[c] == pytest.approx(0.9827, abs=1e-3) and scores[d] == pytest.approx(scores[c])
        update = store.record_misconception(sid, c, "severe")
        lowered = {ch.concept_id: ch for ch in update.propagated}
        assert d in lowered and 0 < lowered[d].before - lowered[d].after <= 0.15 + 1e-12
        rows = conn.query("MATCH (:Student {id: $sid})-[r:HAS_MASTERY_OF]->(c:Concept {id: $cid}) "
                          "RETURN r.score AS score, r.policy AS policy, r.updated_at IS NOT NULL AS stamped",
                          {"sid": sid, "cid": c})
        assert rows[0]["score"] == pytest.approx(update.new_score) and rows[0]["policy"] == BKT_SEVERITY_V2
        assert rows[0]["stamped"] is True
        with pytest.raises(UnknownConceptError):
            store.record_correct_check(sid, f"no-such-concept-{uuid.uuid4().hex[:6]}")
    finally:
        conn.query("MATCH (s:Student {id: $sid}) DETACH DELETE s", {"sid": sid})
        left = conn.query("MATCH (s:Student {id: $sid}) RETURN count(s) AS n", {"sid": sid})
        conn.close()
        assert left and left[0]["n"] == 0
