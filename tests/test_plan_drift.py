"""
Teaching stays on the active plan, and mastery lands on the plan's concepts. Offline and deterministic:
stubbed LLMs, the recorded live catalog plus three PDF-extracted concepts, a fake Neo4j, no network.

Regression (live, 2026-12-24, a 13-concept plan from an uploaded quantum-computing PDF; "Quantum Bits" #1):
- the grader credited the course concept "Qubits, State Vectors, and Quantum Superposition" (a look-alike
  retrieved this turn) instead of the plan's "Quantum Bits", so the roadmap never moved;
- on a misconception turn the Planner sent a whole-graph roadmap ("Calculated Optimal Paths:", "The Central
  Dogma...", "Relational Model..."), the Tutor improvised and asked a Quick Check on plan concept #6
  "Quantum Parallelism", and the on-track guard did not run;
- the grader then credited Quantum Parallelism and kept the Tutor on it until mastered, while #1 was current.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, SystemMessage

from phase4_helpers import FakeLLM, RecordingTool, live_curriculum_rows, tool_call
from src.agents import check_grader, concepts
from test_check_grader import ANSWER, HISTORY, tutor, verdict  # noqa: F401 - tutor is a fixture

QB, QB_NAME = "pdf-qc::quantum-bits", "Quantum Bits"
QCOMP, QCOMP_NAME = "pdf-qc::quantum-computation", "Quantum Computation"
QP, QP_NAME = "pdf-qc::quantum-parallelism", "Quantum Parallelism"
DUP = "qc-qubits-superposition"  # the course's look-alike of Quantum Bits (in the live catalog)
PLAN = [QB, QCOMP, QP]
NAMES = {QB: QB_NAME, QCOMP: QCOMP_NAME, QP: QP_NAME}
PLAN_NAMES = [QB_NAME, QCOMP_NAME, QP_NAME]

# The Tutor's live reply on the misconception turn (2026-12-24 10:00 UTC), shortened: no heading, the drift
# is only in the Quick Check.
LIVE_DRIFT_REPLY = ("You've provided a solid overview of qubits and their roles in quantum computing!\n\n"
                    "To clarify, qubits are two-level systems ... a concept known as quantum parallelism.\n\n---\n\n"
                    "*Quick Check:* Can you explain how quantum parallelism benefits quantum computing through the "
                    "use of superposition?")
ON_PLAN_REPLY = ("A qubit is one two-level system, not four states: alpha|0> + beta|1>.\n\n---\n\n"
                 "*Quick Check:* How many basis states does one qubit have, and what do alpha and beta tell you?")


def plan_catalog():
    rows = [*live_curriculum_rows(), *({"id": cid, "name": name, "description": ""} for cid, name in NAMES.items())]
    return concepts.ConceptCatalog.from_rows(rows)


class PlanConn:
    """Answers the plan lookups (UNWIND $ids ...) of the Tutor and the Planner from ``scores``."""

    def __init__(self, scores):
        self.scores = scores
        self.queries: list = []

    def query(self, q, p):
        self.queries.append((q, p))
        if "UNWIND $ids" in q:
            cat = {c.id: c.name for c in plan_catalog()}
            return [{"id": cid, "name": cat[cid], "desc": "", "score": self.scores.get(cid, 0.0)}
                    for cid in p["ids"] if cid in cat]
        return []


@pytest.fixture
def plan_tutor(tutor, monkeypatch):
    """The Quick Check ``tutor`` fixture inside an active plan; retrieval returns Parallelism and the look-alike."""
    import src.agents.tools as tools
    import src.agents.tutor_agent as tutor_mod
    from src.retrieval import tutor_retrieval

    cat = plan_catalog()
    monkeypatch.setattr(concepts, "get_active_catalog", lambda **kw: cat)
    conn = PlanConn({})
    monkeypatch.setattr(tools, "get_connection", lambda: conn)

    def fake_retrieval(args):
        tutor_retrieval.record_retrieval(concept_ids=[QP, DUP])
        return ""

    monkeypatch.setattr(tutor_mod, "hybrid_retrieval_tool", SimpleNamespace(invoke=fake_retrieval))
    tutor.scores.update({QB: 0.6927, QP: 0.6927})
    plain_run = tutor.run

    def run(tutor_responses, grader_responses, **state):
        state.setdefault("active_plan", PLAN)
        state.setdefault("learning_paths", PLAN_NAMES)
        return plain_run(tutor_responses, grader_responses, **state)

    tutor.run = run
    tutor.conn = conn
    return tutor


def grader_prompt(t) -> tuple[str, str]:
    system, human = t.grader.calls[0]
    return system.content, human.content


def reminder(t) -> str:
    last = t.llm.calls[0][-1]
    return last.content if isinstance(last, SystemMessage) else ""


# --------------------------------------------------------------------------- #
# Grader: plan concepts only, the current one named
# --------------------------------------------------------------------------- #

def test_regression_with_a_plan_the_look_alike_course_concept_is_not_a_candidate(plan_tutor):
    out = plan_tutor.run([AIMessage(content="Right.")], [verdict(concept_id=QB)])
    system, human = grader_prompt(plan_tutor)
    assert f'"{QB}"' in human and f'"{QP}"' in human and DUP not in human
    assert human.index(f'"{QB}"') < human.index(f'"{QCOMP}"') < human.index(f'"{QP}"')
    assert f'CURRENT CONCEPT being taught: "{QB}"' in human
    assert system == check_grader.SYSTEM_PROMPT + check_grader.CURRENT_CONCEPT_RULE
    g = out["check_grade"]
    assert g["current_concept_id"] == QB and g["concept_id"] == QB and g["recorded"] and g["n_candidates"] == 3
    assert plan_tutor.tool.concepts == [QB]


def test_a_look_alike_named_by_the_grader_is_rejected_with_a_plan(plan_tutor):
    out = plan_tutor.run([AIMessage(content="Hmm.")], [verdict(concept_id=DUP)])
    assert "not a candidate" in out["check_grade"]["error"] and plan_tutor.tool.calls == []


def test_the_current_concept_skips_known_and_mastered_ones(plan_tutor):
    plan_tutor.run([AIMessage(content="Right.")], [verdict(concept_id=QCOMP)],
                   learning_paths=[QCOMP_NAME, QP_NAME], known_concepts=[])
    _, human = grader_prompt(plan_tutor)
    assert f'CURRENT CONCEPT being taught: "{QCOMP}"' in human
    assert human.index(f'"{QCOMP}"') < human.index(f'"{QP}"') < human.index(f'"{QB}"')


def test_without_a_plan_the_grader_prompt_is_unchanged(tutor):
    out = tutor.run([AIMessage(content="Right.")], [verdict()])
    system, human = tutor.grader.calls[0]
    assert system.content == check_grader.SYSTEM_PROMPT and "CURRENT CONCEPT" not in human.content
    assert out["check_grade"]["current_concept_id"] is None and out["check_grade"]["n_candidates"] == 2


def test_build_prompt_without_a_current_concept_is_byte_identical():
    cands = [("a", "A"), ("b", "B")]
    assert check_grader.build_prompt("lesson", "answer", cands) == check_grader.build_prompt(
        "lesson", "answer", cands, None)
    assert "CURRENT CONCEPT" not in check_grader.build_prompt("lesson", "answer", cands)
    assert check_grader.system_prompt(None) == check_grader.SYSTEM_PROMPT


def test_a_current_concept_that_is_not_a_candidate_is_dropped():
    llm = FakeLLM([verdict(concept_id="a")])
    out = check_grader.grade_quick_check("Quick Check: x?", "y", [("a", "A")], llm=llm, current_concept_id="zz")
    assert out.current_concept_id is None and "CURRENT CONCEPT" not in llm.calls[0][1].content


# --------------------------------------------------------------------------- #
# Gated Tutor: a detour is recorded, then the Tutor returns to the plan
# --------------------------------------------------------------------------- #

def test_regression_a_check_on_a_later_plan_concept_returns_to_the_current_one(plan_tutor):
    out = plan_tutor.run([AIMessage(content="Correct. Back to qubits ...")], [verdict(concept_id=QP)])
    assert plan_tutor.tool.concepts == [QP] and out["check_grade"]["mastery_after"] == 0.6927  # evidence kept
    system = plan_tutor.system
    assert f"Your CURRENT concept is: **{QB_NAME}**" in system
    assert f"return to the plan's CURRENT concept **{QB_NAME}**" in system
    assert f"Do not continue with **{QP_NAME}**" in system
    assert f"ask ONE new Quick Check on **{QP_NAME}**" not in system
    assert f"Do not continue with **{QP_NAME}**. Return to the plan's current concept **{QB_NAME}**" in reminder(
        plan_tutor)
    assert out["on_track"]["checked"] is True


def test_a_wrong_answer_on_a_detour_also_returns_to_the_plan(plan_tutor):
    out = plan_tutor.run([AIMessage(content="Not quite ...")], [verdict(concept_id=QP, correct=False)])
    assert plan_tutor.tool.calls == [] and out["check_grade"]["recorded"] is False
    assert f"Quick Check on **{QP_NAME}** is NOT correct" in plan_tutor.system
    assert f"return to the plan's CURRENT concept **{QB_NAME}**" in plan_tutor.system


def test_a_detour_that_reaches_mastery_leaves_the_listed_plan(plan_tutor):
    plan_tutor.scores[QP] = 0.92
    plan_tutor.run([AIMessage(content="Correct ...")], [verdict(concept_id=QP)])
    assert f"Your CURRENT concept is: **{QB_NAME}**" in plan_tutor.system
    assert f"3. {QP_NAME}" not in plan_tutor.system and f"2. {QCOMP_NAME}" in plan_tutor.system


def test_a_check_on_the_current_concept_still_stays_until_mastered(plan_tutor):
    plan_tutor.run([AIMessage(content="Right ...")], [verdict(concept_id=QB)])
    assert f"ask ONE new Quick Check on **{QB_NAME}**" in plan_tutor.system
    assert "return to the plan's CURRENT concept" not in plan_tutor.system
    plan_tutor.scores[QB] = 0.92
    plan_tutor.run([AIMessage(content="Mastered ...")], [verdict(concept_id=QB)])
    assert f"start teaching the next concept: **{QCOMP_NAME}**" in plan_tutor.system


def test_a_drift_in_the_quick_check_after_a_detour_is_rewritten(plan_tutor):
    out = plan_tutor.run([AIMessage(content="Correct.\n\n*Quick Check:* What does quantum parallelism buy you?"),
                          AIMessage(content=ON_PLAN_REPLY)], [verdict(concept_id=QP)])
    assert out["on_track"]["rewritten"] is True and out["final_response"].startswith(ON_PLAN_REPLY[:40])
    assert out["on_track"]["violations"] == [
        f"the Quick Check asks about {QP_NAME!r} while the current concept is {QB_NAME!r}"]


# --------------------------------------------------------------------------- #
# Misconception turns inside a plan
# --------------------------------------------------------------------------- #

def test_regression_the_live_misconception_drift_is_anchored_and_rewritten(plan_tutor):
    out = plan_tutor.run([AIMessage(content=LIVE_DRIFT_REPLY), AIMessage(content=ON_PLAN_REPLY)], [],
                         misconception_detected=True, affected_concepts=[QB])
    system = plan_tutor.system
    assert f"The student has a misconception about: {QB_NAME}." in system
    assert f"5. Stay on **{QB_NAME}**: first correct the specific error" in system
    assert "do NOT offer to move on" in system and "never state a mastery score" in system.lower()
    assert f"misconception about **{QB_NAME}**" in reminder(plan_tutor)
    assert plan_tutor.grader.calls == []  # misconception turns are not graded
    assert out["on_track"] == {"checked": True, "rewritten": True, "remaining": [], "violations": [
        f"the Quick Check asks about {QP_NAME!r} while the current concept is {QB_NAME!r}"]}
    assert out["final_response"].startswith(ON_PLAN_REPLY[:40])


def test_a_misconception_outside_the_plan_keeps_the_old_prompt(plan_tutor):
    plan_tutor.run([AIMessage(content="Let's fix that.")], [], misconception_detected=True,
                   affected_concepts=[DUP])
    assert f"The student has a misconception about: {[DUP]}." in plan_tutor.system
    assert "5. Stay on the concept(s) above" in plan_tutor.system


def test_without_a_plan_the_misconception_prompt_is_unchanged(tutor):
    from test_check_grader import BP_NAME

    out = tutor.run([AIMessage(content="Let's fix that.")], [], misconception_detected=True,
                    affected_concepts=[BP_NAME])
    assert f"The student has a misconception about: {[BP_NAME]}." in tutor.system
    assert "5. Stay on the concept(s) above" in tutor.system and out["on_track"]["checked"] is False


# --------------------------------------------------------------------------- #
# Planner: remediation stays inside the plan
# --------------------------------------------------------------------------- #

@pytest.fixture
def planner(monkeypatch):
    import src.agents.planner_agent as planner_mod
    import src.agents.tools as tools

    conn = PlanConn({})
    monkeypatch.setattr(tools, "get_connection", lambda: conn)

    def no_roadmap(args):
        raise AssertionError("the whole-graph roadmap must not be computed inside a plan")

    monkeypatch.setattr(planner_mod, "generate_paths_tool", SimpleNamespace(invoke=no_roadmap))
    return SimpleNamespace(node=planner_mod.planner_node, conn=conn)


def test_regression_a_misconception_inside_a_plan_puts_the_affected_concept_first(planner):
    planner.conn.scores[QB] = 0.92
    out = planner.node({"student_id": "s", "misconception_detected": True, "affected_concepts": [QP],
                        "active_plan": PLAN})
    assert out == {"learning_paths": [QP_NAME, QCOMP_NAME], "pipeline_warnings": []}


def test_a_misconception_on_a_concept_outside_the_plan_is_named_too(planner):
    out = planner.node({"student_id": "s", "misconception_detected": True, "affected_concepts": [DUP],
                        "active_plan": PLAN, "learning_pace": "slow"})
    assert out["learning_paths"] == ["Qubits, State Vectors, and Quantum Superposition", *PLAN_NAMES]


def test_the_plan_lookup_failing_inside_a_misconception_is_surfaced(planner, monkeypatch):
    import src.agents.tools as tools

    monkeypatch.setattr(tools, "get_connection", lambda: SimpleNamespace(query=lambda q, p: None))
    out = planner.node({"student_id": "s", "misconception_detected": True, "affected_concepts": [QB],
                        "active_plan": PLAN})
    assert out["learning_paths"] == PLAN and "query returned None" in out["pipeline_warnings"][0]["error"]

    def boom():
        raise RuntimeError("no driver")

    monkeypatch.setattr(tools, "get_connection", boom)
    out = planner.node({"student_id": "s", "misconception_detected": True, "affected_concepts": [QB],
                        "active_plan": PLAN})
    assert out["learning_paths"] == PLAN
    assert out["pipeline_warnings"] == [{"stage": "planner", "error": "active-plan lookup failed: RuntimeError: "
                                                                      "no driver; raw ids used"}]


def test_mode_2_still_lists_the_next_unmastered_plan_concepts(planner):
    planner.conn.scores[QB] = 0.92
    out = planner.node({"student_id": "s", "active_plan": PLAN})
    assert out == {"learning_paths": [QCOMP_NAME, QP_NAME], "pipeline_warnings": []}
    [(_, params)] = planner.conn.queries
    assert params == {"ids": PLAN, "sid": "s"}  # Mode 2's query is unchanged


# --------------------------------------------------------------------------- #
# Diagnoser: plan concepts only when a plan exists
# --------------------------------------------------------------------------- #

def run_diagnoser(monkeypatch, calls, **state):
    import src.agents.diagnoser_agent as diag

    cat = plan_catalog()
    monkeypatch.setattr(concepts, "get_active_catalog", lambda **kw: cat)
    tool = RecordingTool("record_misconception_tool")
    monkeypatch.setattr(diag, "record_misconception_tool", tool)
    llm = FakeLLM([AIMessage(content="", tool_calls=calls)])
    monkeypatch.setattr(diag, "get_chat_model", lambda **kw: llm)
    out = diag.diagnoser_node({"student_id": "stu", "user_input": "a qubit has four states", "chat_history": [],
                               **state})
    return out, llm, tool


def test_regression_with_a_plan_the_diagnoser_lists_and_records_plan_concepts_only(monkeypatch):
    out, llm, tool = run_diagnoser(monkeypatch, [
        tool_call("record_misconception_tool", 1, student_id="stu", concept_id=DUP, severity="moderate"),
        tool_call("record_misconception_tool", 2, student_id="stu", concept_id=QB, severity="moderate"),
    ], active_plan=PLAN)
    prompt = llm.calls[0][0].content
    assert f"`{QB}`: {QB_NAME}" in prompt and f"`{DUP}`" not in prompt and "dl-backpropagation" not in prompt
    assert tool.concepts == [QB] and out["affected_concepts"] == [QB]
    assert out["mastery_write_errors"] == [{"agent": "Diagnoser", "concept_id": DUP,
                                            "error": f"{DUP!r} is not in the active plan; mastery not recorded"}]


def test_without_a_plan_the_diagnoser_lists_the_whole_catalog(monkeypatch):
    out, llm, tool = run_diagnoser(monkeypatch, [
        tool_call("record_misconception_tool", 1, student_id="stu", concept_id=DUP, severity="moderate")])
    prompt = llm.calls[0][0].content
    assert f"`{DUP}`" in prompt and "`dl-backpropagation`" in prompt and f"`{QB}`" in prompt
    assert tool.concepts == [DUP] and out["mastery_write_errors"] == []


def test_a_plan_with_no_catalog_concept_falls_back_to_the_whole_catalog(monkeypatch):
    _, llm, tool = run_diagnoser(monkeypatch, [
        tool_call("record_misconception_tool", 1, student_id="stu", concept_id=DUP, severity="minor")],
        active_plan=["gone-from-the-graph"])
    assert f"`{DUP}`" in llm.calls[0][0].content and tool.concepts == [DUP]
