"""
Plan chats (GRAPHMASAL_PLAN_CHAT_POLICY=v2): grade-first turn order, retrieval anchored on the plan,
materials-only scope, the always-on on-track guard, the missing-Quick-Check check and off-material answers.
Offline and deterministic: stubbed LLMs, the recorded live catalog plus a PDF plan, a fake Neo4j, no network.

Regression (live 2026-12-25, student s01, QC10th-PDF plan, current concept "Quantum Bits"; turns from Mongo
``qa_sessions``): "Let's begin" -> two answers -> the Tutor's reply had no Quick Check -> the student typed
"ok next" -> the Tutor taught "TCP Connection Management and Handshakes" (a built-in course concept), because
"ok next" was searched as text and no on-track check ran without a pending Quick Check.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from langchain_core.messages import SystemMessage

from phase4_helpers import FakeLLM, RecordingTool, live_curriculum_rows
from src.agents import answer_hygiene, check_grader, concepts, turn_intent
from src.retrieval import document_scope, tutor_retrieval
from test_check_grader import verdict

DOC = "pdf-qc10th-quantum-computing-1-a7010b2cf36c"
COPY = "pdf-qc10th-quantum-computing-a7010b2cf36c"
QB, QB_NAME = f"{DOC}::quantum-bits", "Quantum Bits"
QCOMP, QCOMP_NAME = f"{DOC}::quantum-computation", "Quantum Computation"
QCIRC, QCIRC_NAME = f"{DOC}::quantum-circuits", "Quantum Circuits"
PLAN = [QB, QCOMP, QCIRC]
NAMES = {QB: QB_NAME, QCOMP: QCOMP_NAME, QCIRC: QCIRC_NAME}
DESC = {QB: "Quantum bits, or qubits, are the fundamental units of quantum information.",
        QCOMP: "Quantum computation uses quantum-mechanical phenomena to compute.",
        QCIRC: "Quantum circuits use quantum gates to manipulate qubits."}
TCP_NAME = "TCP Connection Management and Handshakes"

LESSON_QB = ("### Quantum Bits\n\n**What it is:** Qubits are the fundamental units of quantum information.\n\n---\n\n"
             "*Quick Check:* What is the main property of qubits that distinguishes them from classical bits?")
# The live turn-3 reply after the CRAG v1 rewrite: no Quick Check.
COLLAPSED = ("Qubits indeed serve as the foundational elements in quantum circuits. However, the provided context "
             "does not specify any particular physical systems that can realize a qubit.")
LIVE_HISTORY = [{"role": "user", "content": "Let's begin"},
                {"role": "assistant", "content": LESSON_QB},
                {"role": "user", "content": "Qubits differ from classical bits ..."},
                {"role": "assistant", "content": "Right.\n\n---\n\n*Quick Check:* Can you give a physical qubit?"},
                {"role": "user", "content": "Qubits serve as the foundational elements in quantum circuits"},
                {"role": "assistant", "content": COLLAPSED}]
PENDING = [{"role": "user", "content": "Let's begin"}, {"role": "assistant", "content": LESSON_QB}]
ANSWER = "A qubit can be in a superposition of 0 and 1, a classical bit is only ever one of them."

ON_PLAN = ("### Quantum Bits\n\nA qubit is a two-level system: alpha|0> + beta|1>.\n\n---\n\n"
           "*Quick Check:* What do the amplitudes alpha and beta tell you about measuring a qubit?")
NEXT_LESSON = ("### Quantum Computation\n\nQuantum computation applies gates to qubits.\n\n---\n\n"
               "*Quick Check:* Why does quantum computation need qubits rather than bits?")
# The live turn-4 reply (shortened).
TCP_REPLY = ("### TCP Connection Management and Handshakes\n\n**What it is:** The TCP 3-way handshake.\n\n---\n\n"
             "*Quick Check:* What are the steps involved in the TCP 3-way handshake?")


def plan_catalog():
    rows = [*live_curriculum_rows(), *({"id": cid, "name": n, "description": DESC[cid]} for cid, n in NAMES.items())]
    return concepts.ConceptCatalog.from_rows(rows)


class PlanConn:
    """Answers the Tutor's plan lookup (UNWIND $ids ...) with the plan's concepts and their material."""

    def __init__(self, fail=False):
        self.fail = fail
        self.queries: list = []

    def query(self, q, p=None):
        self.queries.append((q, p))
        if "UNWIND $ids" in q:
            if self.fail:
                return None
            return [{"id": cid, "name": NAMES[cid], "desc": DESC[cid], "source_document": DOC, "domain": None}
                    for cid in p["ids"] if cid in NAMES]
        return []


@pytest.fixture
def chat(monkeypatch):
    """``run(tutor_responses, grader_responses, **state)`` -> out. ``box.retrievals`` records every plan-chat
    retrieval (query, anchor, gate, materials, and how many grader calls happened before it)."""
    import src.agents.tools as tools
    import src.agents.tutor_agent as tutor_mod
    import src.retrieval.crag as crag_mod

    for env in (check_grader.GRADER_POLICY_ENV, "GRAPHMASAL_CONCEPT_VIDEO_LINKS", "GRAPHMASAL_CRAG_POLICY",
                tutor_retrieval.GATE_POLICY_ENV, turn_intent.PLAN_CHAT_POLICY_ENV):
        monkeypatch.delenv(env, raising=False)
    cat = plan_catalog()
    monkeypatch.setattr(concepts, "get_active_catalog", lambda **kw: cat)
    box = SimpleNamespace(conn=PlanConn(), tool=RecordingTool("record_correct_check_tool"), scores={},
                          retrievals=[], hybrid=[], grader=FakeLLM([]),
                          retrieval=tutor_retrieval.PlanTutorRetrieval(context="", passed=True, gate_score=None,
                                                                       tau_gate=None, domain=DOC, concept_ids=[QB]))
    monkeypatch.setattr(tools, "get_connection", lambda: box.conn)
    monkeypatch.setattr(tutor_mod, "record_correct_check_tool", box.tool)
    monkeypatch.setattr(tutor_mod, "_read_mastery", lambda sid, cid: box.scores.get(cid))
    monkeypatch.setattr(crag_mod, "get_chat_model", lambda **kw: FakeLLM([]))

    def fake_plan_retrieval(conn, query, student_id, *, plan, anchor, enforce_gate):
        box.retrievals.append({"query": query, "anchor": anchor.id if anchor else None, "enforce_gate": enforce_gate,
                               "materials": document_scope.active_materials(), "plan": [c.id for c in plan],
                               "graded_before": len(box.grader.calls)})
        return box.retrieval

    def fake_hybrid(args):
        box.hybrid.append(args["query"])
        return ""

    monkeypatch.setattr(tutor_retrieval, "retrieve_for_plan_chat_live", fake_plan_retrieval)
    monkeypatch.setattr(tutor_mod, "hybrid_retrieval_tool", SimpleNamespace(invoke=fake_hybrid))

    def run(tutor_responses, grader_responses=(), *, user_input="ok next", chat_history=LIVE_HISTORY, **state):
        box.llm = FakeLLM(tutor_responses)
        box.grader = FakeLLM(list(grader_responses))
        monkeypatch.setattr(tutor_mod, "get_chat_model", lambda **kw: box.llm)
        monkeypatch.setattr(check_grader, "get_chat_model", lambda **kw: box.grader)
        state.setdefault("active_plan", PLAN)
        state.setdefault("learning_paths", [QB_NAME, QCOMP_NAME, QCIRC_NAME])
        out = tutor_mod.tutor_node({"student_id": "stu", "user_input": user_input, "chat_history": chat_history,
                                    "learning_pace": "normal", "long_term_memory": "", **state})
        box.system = box.llm.calls[0][0].content if box.llm.calls else None
        last = box.llm.calls[0][-1] if box.llm.calls else None
        box.reminder = last.content if isinstance(last, SystemMessage) else ""
        return out

    box.run = run
    box.monkeypatch = monkeypatch
    return box


# --------------------------------------------------------------------------- #
# "ok next" follows the plan
# --------------------------------------------------------------------------- #

def test_regression_ok_next_retrieves_the_current_plan_concept_within_the_chats_materials(chat):
    out = chat.run([ON_PLAN])
    (r,) = chat.retrievals
    assert r["query"] == f"{QB_NAME}. {DESC[QB]}" and r["anchor"] == QB and r["enforce_gate"] is False
    assert r["materials"].documents == frozenset({DOC}) and r["plan"] == PLAN
    assert chat.hybrid == [] and chat.grader.calls == []          # a continuation is never graded
    trace = out["retrieval_trace"]
    assert trace["query_source"] == "active_plan" and trace["policy"] == "plan_v2" and not trace["off_material"]
    assert trace["materials"] == {"documents": [DOC], "domains": []}
    assert out["on_track"] == {"checked": True, "violations": [], "rewritten": False, "remaining": []}


def test_regression_a_tcp_lesson_is_caught_and_rewritten_back_onto_the_plan(chat):
    out = chat.run([TCP_REPLY, ON_PLAN])
    assert any(f"starts {TCP_NAME!r}" in v for v in out["on_track"]["violations"])
    assert out["on_track"]["rewritten"] and out["on_track"]["remaining"] == []
    assert out["final_response"].startswith(ON_PLAN) and "TCP" not in out["final_response"]


@pytest.mark.parametrize("text", ["next please", "ok let's continue", "can we move on", "Ok, next!"])
def test_go_on_variants_follow_the_plan(chat, text):
    out = chat.run([ON_PLAN], user_input=text)
    assert out["retrieval_trace"]["query_source"] == "active_plan" and chat.retrievals[0]["anchor"] == QB


def test_a_continuation_uses_the_first_unmastered_plan_concept_not_the_plans_first_entry(chat):
    chat.run([NEXT_LESSON], learning_paths=[QCOMP_NAME, QCIRC_NAME])    # Quantum Bits already mastered
    assert chat.retrievals[0]["anchor"] == QCOMP and chat.retrievals[0]["query"].startswith(f"{QCOMP_NAME}.")


# --------------------------------------------------------------------------- #
# Grade first, then retrieve for the concept the reply must be about
# --------------------------------------------------------------------------- #

def test_an_answer_is_graded_before_retrieval_and_a_mastered_concept_moves_the_anchor_on(chat):
    chat.scores[QB] = 0.92
    out = chat.run([NEXT_LESSON], [verdict(concept_id=QB)], user_input=ANSWER, chat_history=PENDING)
    (r,) = chat.retrievals
    assert r["graded_before"] == 1 and r["anchor"] == QCOMP and r["query"].startswith(f"{QCOMP_NAME}.")
    assert out["check_grade"]["mastered"] and chat.tool.concepts == [QB]
    assert out["on_track"]["violations"] == []


def test_an_answer_not_yet_mastered_stays_on_the_concept_and_searches_with_the_quick_check(chat):
    chat.scores[QB] = 0.6927
    out = chat.run([ON_PLAN], [verdict(concept_id=QB)], user_input=ANSWER, chat_history=PENDING)
    (r,) = chat.retrievals
    assert r["anchor"] == QB and "distinguishes them from classical bits" in r["query"]
    assert out["retrieval_trace"]["query_source"] == "active_plan" and not out["check_grade"]["mastered"]


def test_a_grader_failure_still_counts_as_an_answer_and_stays_on_the_plan(chat):
    chat.run([ON_PLAN], ["not json"], user_input=ANSWER, chat_history=PENDING)
    assert chat.retrievals[0]["anchor"] == QB


# --------------------------------------------------------------------------- #
# Free questions: searched by the message, gated under gate v2, flagged when off the material
# --------------------------------------------------------------------------- #

QUESTION = "How can a qubit be realized physically?"
NO_PENDING = [{"role": "user", "content": "Let's begin"}, {"role": "assistant", "content": "Welcome."}]


def test_a_free_question_is_searched_by_the_message_and_gated_only_under_gate_v2(chat):
    chat.run([ON_PLAN], user_input=QUESTION, chat_history=NO_PENDING)
    assert chat.retrievals[-1] == {**chat.retrievals[-1], "query": QUESTION, "anchor": None, "enforce_gate": False}
    chat.monkeypatch.setenv(tutor_retrieval.GATE_POLICY_ENV, "v2")
    chat.run([ON_PLAN], user_input=QUESTION, chat_history=NO_PENDING)
    assert chat.retrievals[-1]["enforce_gate"] is True


def test_regression_an_off_material_question_gets_a_short_flagged_answer_and_goes_back_to_the_plan(chat):
    chat.monkeypatch.setenv(tutor_retrieval.GATE_POLICY_ENV, "v2")
    chat.retrieval = tutor_retrieval.PlanTutorRetrieval(context="", passed=False, gate_score=0.001,
                                                        tau_gate=0.0139, domain=DOC)
    reply = ("TCP is the internet's reliable transport protocol; it opens a connection with a handshake.\n\n---\n\n"
             "*Quick Check:* What are the two basis states of a qubit?")
    out = chat.run([reply], user_input="what is TCP?", chat_history=NO_PENDING)
    assert "OFF-MATERIAL QUESTION" in chat.system and f"**{QB_NAME}**" in chat.system
    assert "OFF-MATERIAL QUESTION" in chat.reminder
    assert chat.llm.bound == [] and chat.tool.calls == []                     # never mastery evidence
    assert out["final_response"] == reply + answer_hygiene.GROUNDING_NOTE  # the fixed note, no video block
    assert out["retrieval_trace"]["off_material"] and out["crag"]["skipped"] == "no retrieval context"
    assert out["abstained"] is False and out["on_track"]["violations"] == []


# --------------------------------------------------------------------------- #
# The Quick Check loop and the prompt
# --------------------------------------------------------------------------- #

def test_regression_a_reply_without_a_quick_check_is_rewritten_once(chat):
    out = chat.run(["### Quantum Bits\n\nQubits are the units of quantum information.", ON_PLAN])
    assert out["on_track"]["violations"] == [f"the reply does not end with a Quick Check on {QB_NAME!r}"]
    assert out["on_track"]["rewritten"] and out["final_response"].startswith(ON_PLAN)


def test_plan_chats_are_told_to_teach_from_the_excerpts(chat):
    from src.agents.tutor_agent import PLAN_GROUNDING_RULE

    chat.run([ON_PLAN])
    assert PLAN_GROUNDING_RULE in chat.system


def test_a_misconception_searches_by_the_affected_plan_concept_and_the_students_claim(chat):
    claim = "a qubit is just a classical bit that is hidden"
    out = chat.run([ON_PLAN], user_input=claim, chat_history=PENDING, misconception_detected=True,
                   affected_concepts=[QB])
    (r,) = chat.retrievals
    assert r["query"] == f"{QB_NAME}. {claim}" and r["anchor"] == QB
    assert out["retrieval_trace"]["query_source"] == "affected_concepts"


def test_the_materials_add_the_chats_visible_uploads_and_course_domains(chat):
    chat.run([ON_PLAN], material_document_ids=[COPY], material_domains=["Quantum Computing"])
    m = chat.retrievals[0]["materials"]
    assert m.documents == frozenset({DOC, COPY}) and m.domains == frozenset({"Quantum Computing"})


# --------------------------------------------------------------------------- #
# Fallbacks and the unchanged paths
# --------------------------------------------------------------------------- #

def test_a_failed_plan_lookup_falls_back_to_the_policy_retrieval(chat):
    chat.conn = PlanConn(fail=True)
    out = chat.run(["Hello."])
    assert chat.retrievals == [] and chat.hybrid and out["pipeline_warnings"][0]["stage"] == "tutor_concept_map"


def test_policy_v1_keeps_the_old_plan_path(chat):
    chat.monkeypatch.setenv(turn_intent.PLAN_CHAT_POLICY_ENV, "v1")
    out = chat.run([TCP_REPLY])
    assert chat.retrievals == [] and chat.hybrid == ["ok next"]            # the live bug, kept for ablation
    assert out["retrieval_trace"]["query_source"] == "user_input" and not out["on_track"]["checked"]
    chat.run([ON_PLAN], user_input="Let's begin", chat_history=[], learning_paths=[QCOMP_NAME, QCIRC_NAME])
    assert chat.hybrid[-1] == f"{QB_NAME}. {DESC[QB]}"                     # active_plan[0], as before


def test_without_a_plan_both_policies_send_the_same_messages_and_retrieval(chat):
    runs = []
    for policy in ("v1", "v2"):
        chat.monkeypatch.setenv(turn_intent.PLAN_CHAT_POLICY_ENV, policy)
        out = chat.run([ON_PLAN], active_plan=[], learning_paths=[])
        runs.append(([type(m).__name__ + ":" + str(m.content) for m in chat.llm.calls[0]], out["retrieval_trace"],
                     out["on_track"], out["final_response"]))
    assert runs[0] == runs[1] and chat.retrievals == [] and chat.hybrid == ["ok next", "ok next"]


def test_without_a_plan_the_policy_flag_is_not_even_read(chat):
    chat.monkeypatch.setenv(turn_intent.PLAN_CHAT_POLICY_ENV, "bogus")
    chat.run([ON_PLAN], active_plan=[], learning_paths=[])                 # no ValueError
    with pytest.raises(ValueError):
        chat.run([ON_PLAN])


# --------------------------------------------------------------------------- #
# "ok next" before mastery: recap + a new Quick Check, never the same lesson again
# --------------------------------------------------------------------------- #

LONG_LESSON = ("### Quantum Bits\n\n**What it is:** A qubit is the basic unit of quantum information. Unlike a "
               "classical bit, it can be in a superposition of |0> and |1> until it is measured.\n\n---\n\n"
               "*Quick Check:* What is the main property of qubits that distinguishes them from classical bits?")
TAUGHT = [{"role": "user", "content": "Let's begin"}, {"role": "assistant", "content": LONG_LESSON},
          {"role": "user", "content": "ok"}, {"role": "assistant", "content": "Take your time.\n\n" + LONG_LESSON}]


def test_regression_ok_next_before_mastery_is_told_to_recap_and_ask_a_new_check(chat):
    chat.run([ON_PLAN], chat_history=TAUGHT)
    assert f"**{QB_NAME}** is not mastered yet" in chat.reminder
    assert "ONE new Quick Check" in chat.reminder


def test_regression_the_same_lesson_and_check_again_is_rewritten_once(chat):
    out = chat.run([LONG_LESSON, ON_PLAN], chat_history=TAUGHT)
    assert out["on_track"]["violations"] == [
        "the Quick Check repeats an earlier one; ask a new question",
        f"the reply repeats an earlier lesson on {QB_NAME!r}; give a two-sentence recap instead"]
    assert out["on_track"]["rewritten"] and out["final_response"].startswith(ON_PLAN)


def test_the_first_lesson_gets_no_move_on_line(chat):
    chat.run([ON_PLAN], chat_history=[])
    assert "is not mastered yet" not in chat.reminder
