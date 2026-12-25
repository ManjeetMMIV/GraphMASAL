"""
"I already know this" marks (src.agents.known_concepts) and their wiring into the plan, the chat state and
the Tutor. Offline and deterministic: stubbed LLMs, the recorded live catalog, no Neo4j, no MongoDB.

Regression (live, 2026-12-15): the student marked Text Splitters as known; after a detour to Retrieval
Pipeline, the Tutor followed the graph's "Unlocks" line and taught Text Splitters, although the CHECK RESULT
said to stay on the checked concept, and taught it again after "but i know text splitters".
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage

from src.agents import known_concepts as kc
from test_check_grader import BP, BP_NAME, GD_NAME, tutor, verdict  # noqa: F401 - tutor is a fixture

GD = "dl-gradient-descent"


# --------------------------------------------------------------------------- #
# Unit: helpers
# --------------------------------------------------------------------------- #

def test_clean_known_ids_dedupes_and_drops_junk():
    assert kc.clean_known_ids(["a", " a ", "", None, 3, "b"]) == ["a", "b"]
    assert kc.clean_known_ids(None) == []
    assert len(kc.clean_known_ids([f"c{i}" for i in range(kc.MAX_KNOWN_CONCEPTS + 5)])) == kc.MAX_KNOWN_CONCEPTS


def test_known_names_fall_back_to_the_id():
    assert kc.known_concept_names(["text-splitters", "gone"], {"text-splitters": "Text Splitters"}) == [
        "Text Splitters", "gone"]


def test_drop_known_by_name_or_id():
    paths = ["Semantic Chunking", "Text Splitters", "LangChain"]
    assert kc.drop_known(paths, ["text splitters"]) == ["Semantic Chunking", "LangChain"]
    assert kc.drop_known(paths, [], {"LangChain": "langchain"}, ["langchain"]) == ["Semantic Chunking",
                                                                                    "Text Splitters"]


def test_known_block_is_empty_without_marks():
    assert kc.known_block([]) == ""
    block = kc.known_block(["Text Splitters"])
    assert "ALREADY KNOWS" in block and "  - Text Splitters" in block and "Never teach" in block


def test_taught_concepts_strips_lead_ins():
    text = ("You got it.\n\n### Next Concept: Text Splitters\n**What it is:** ...\n### Recap of Chroma DB\n"
            "#### **Example:**\n## Concept: LangChain ##")
    assert kc.taught_concepts(text) == ["Text Splitters", "Chroma DB", "Example:", "LangChain"]


LIVE_REPLY = ("You accurately described the role of embedding models.\n\n### Next Concept: Text Splitters\n"
              "**What it is:** ...\n### Example\n*Quick Check:* ...")
CATALOG = ["Text Splitters", "Embedding Models", "Retrieval Pipeline", "Semantic Chunking"]


def test_the_live_reply_is_flagged_twice_over():
    ws = kc.off_track_warnings(LIVE_REPLY, known_names=["Text Splitters"], catalog_names=CATALOG,
                               current_concept="Embedding Models", must_stay=True)
    assert len(ws) == 1 and "marked as already known" in ws[0]["error"] and ws[0]["stage"] == "tutor_on_track"
    ws = kc.off_track_warnings(LIVE_REPLY, known_names=[], catalog_names=CATALOG,
                               current_concept="Embedding Models", must_stay=True)
    assert len(ws) == 1 and "while the CHECK RESULT said to stay on 'Embedding Models'" in ws[0]["error"]


@pytest.mark.parametrize("text,kw", [
    ("### Embedding Models\nRecap ...", {"current_concept": "Embedding Models", "must_stay": True}),
    ("### Text Splitters\n...", {"current_concept": "Embedding Models", "must_stay": False}),
    ("### Example\n### Quick Check", {"current_concept": "Embedding Models", "must_stay": True}),
])
def test_on_track_replies_are_not_flagged(text, kw):
    assert kc.off_track_warnings(text, known_names=[], catalog_names=CATALOG, **kw) == []


# --------------------------------------------------------------------------- #
# Wiring: plan endpoint and chat state
# --------------------------------------------------------------------------- #

class FakeSessions:
    def __init__(self):
        self.updates = []

    def update_one(self, flt, upd):
        self.updates.append((flt, upd))


@pytest.fixture
def sessions(monkeypatch):
    import src.storage.qa_store as qs
    fake = FakeSessions()
    monkeypatch.setattr(qs, "get_db", lambda: {"sessions": fake})
    return fake


def test_select_plan_stores_the_known_marks(sessions):
    from src.api.controllers.graph_controller import SelectPlanRequest, select_plan_logic
    out = select_plan_logic(SelectPlanRequest(student_id="me", session_id="s1", plan_id="custom_path",
                                              concept_sequence=["retrieval-pipeline"],
                                              known_concept_ids=["text-splitters", "text-splitters", ""]))
    assert sessions.updates == [({"session_id": "s1"}, {"$set": {
        "active_plan": ["retrieval-pipeline"], "plan_id": "custom_path", "known_concepts": ["text-splitters"]}})]
    assert out["known_count"] == 1


def test_older_clients_leave_the_stored_marks_alone(sessions):
    from src.api.controllers.graph_controller import SelectPlanRequest, select_plan_logic
    select_plan_logic(SelectPlanRequest(student_id="me", session_id="s1", plan_id="p", concept_sequence=[]))
    assert "known_concepts" not in sessions.updates[0][1]["$set"]


def test_initial_state_carries_the_marks():
    from src.agents.workflow import initial_state
    assert initial_state("hi", "me", known_concepts=["text-splitters"])["known_concepts"] == ["text-splitters"]
    assert initial_state("hi", "me")["known_concepts"] == []


# --------------------------------------------------------------------------- #
# Integration: the Tutor node
# --------------------------------------------------------------------------- #

def test_known_concepts_are_listed_and_dropped_from_the_plan(tutor):
    tutor.scores[BP] = 0.92
    tutor.run([AIMessage(content="Mastered!")], [verdict()], learning_paths=[BP_NAME, GD_NAME],
              known_concepts=[GD])
    assert "CONCEPTS THE STUDENT ALREADY KNOWS" in tutor.system and f"  - {GD_NAME}" in tutor.system
    # BP was just mastered and GD is known: nothing of the plan is left to teach.
    assert f"1. {GD_NAME}" not in tutor.system and "start teaching the next concept" not in tutor.system


def test_the_tutor_is_told_to_ignore_unlocks_and_honour_i_know(tutor):
    tutor.run([AIMessage(content="Right.")], [verdict()], learning_paths=[BP_NAME])
    assert '"Unlocks" listed in the retrieved knowledge are background only' in tutor.system
    assert "If the student says they already know a concept, do not re-teach it." in tutor.system


def on_track_errors(out):
    return [w["error"] for w in out["pipeline_warnings"] if w["stage"] == "tutor_on_track"]


def test_regression_the_live_jump_to_a_known_concept_is_rewritten(tutor):
    bad = f"Correct.\n\n### Next Concept: {GD_NAME}\n**What it is:** ...\n*Quick Check:* ..."
    good = f"Correct.\n\n*Quick Check:* Where does the chain rule enter {BP_NAME}?"
    out = tutor.run([AIMessage(content=bad), AIMessage(content=good)], [verdict()], learning_paths=[BP_NAME],
                    known_concepts=[GD])
    assert out["check_grade"]["mastered"] is False  # the grader said: stay on BP
    known_err = f"the reply teaches {GD_NAME!r}, which the student marked as already known"
    assert out["on_track"] == {"checked": True, "violations": [known_err], "rewritten": True, "remaining": []}
    assert on_track_errors(out) == [f"{known_err} (fixed by one rewrite)"]
    assert out["final_response"].startswith(good)
    # The rewrite saw the draft and the broken rules, and was not streamed as answer tokens.
    retry = tutor.llm.calls[1]
    assert retry[-2].content == bad and "breaks these rules" in retry[-1].content and known_err in retry[-1].content
    assert tutor.llm.configs[1] == tutor_mod().ON_TRACK_RETRY_CONFIG


def tutor_mod():
    import src.agents.tutor_agent as t
    return t


def test_a_rewrite_that_is_no_better_is_dropped(tutor):
    bad = f"Correct.\n\n### Next Concept: {GD_NAME}\n..."
    out = tutor.run([AIMessage(content=bad), AIMessage(content=bad)], [verdict()], learning_paths=[BP_NAME])
    stay_err = f"the reply starts {GD_NAME!r} while the CHECK RESULT said to stay on {BP_NAME!r}"
    assert out["on_track"]["rewritten"] is False and out["on_track"]["remaining"] == [stay_err]
    assert on_track_errors(out) == [f"{stay_err} (still in the reply)"]
    assert out["final_response"].startswith(bad)


def test_the_reminder_follows_the_students_message(tutor):
    tutor.run([AIMessage(content="Right.")], [verdict()], learning_paths=[BP_NAME, GD_NAME], known_concepts=[GD])
    last = tutor.llm.calls[0][-1]
    assert type(last).__name__ == "SystemMessage" and last.content.startswith("REMINDER")
    assert f"Stay on **{BP_NAME}**" in last.content and f"Never teach, recap or quiz the student on: {GD_NAME}." in last.content


def test_i_know_a_marked_concept_gets_a_directive(tutor):
    lesson = [{"role": "user", "content": "go"},
              {"role": "assistant", "content": f"### {GD_NAME}\n...\n*Quick Check:* What is a mini-batch?"}]
    out = tutor.run([AIMessage(content=f"Got it. *Quick Check:* Why does {BP_NAME} need the chain rule?")],
                    [verdict(answered=False, correct=False, concept_id=None)], chat_history=lesson,
                    user_input="but i already know gradient descent and mini-batch sgd",
                    learning_paths=[BP_NAME], known_concepts=[GD])
    assert "STUDENT SAYS THEY ALREADY KNOW" in tutor.system and f"Do NOT explain, recap or ask a Quick Check about {GD_NAME}" in tutor.system
    assert f"continue with the CURRENT concept **{BP_NAME}**" in tutor.llm.calls[0][-1].content
    assert out["on_track"]["violations"] == []


def test_a_quick_check_on_a_known_concept_is_caught():
    ws = kc.off_track_warnings("Understood.\n\n**Next Quick Check:** What methods can text splitters use?",
                               known_names=["Text Splitters"], catalog_names=CATALOG,
                               current_concept=None, must_stay=False)
    assert [w["error"] for w in ws] == ["the Quick Check asks about 'Text Splitters', which the student marked as already known"]


LIVE_DRIFT_CHECK = ("Now, let's solidify this understanding with a quick check.\n\n---\n\n*Quick Check:* Can you explain "
                    "how quantum parallelism benefits quantum computing through the use of superposition?")
PLAN_NAMES = ["Quantum Bits", "Quantum Computation", "Quantum Parallelism"]


def test_regression_the_live_quick_check_drift_is_caught():
    """2026-12-24: no heading, only the Quick Check left Quantum Bits for Quantum Parallelism."""
    ws = kc.off_track_warnings(LIVE_DRIFT_CHECK, known_names=[], catalog_names=PLAN_NAMES,
                               current_concept="Quantum Bits", must_stay=True, check_names=PLAN_NAMES)
    assert [w["error"] for w in ws] == [
        "the Quick Check asks about 'Quantum Parallelism' while the current concept is 'Quantum Bits'"]


@pytest.mark.parametrize("text,kw", [
    # A check that names the current concept may relate it to another one.
    ("*Quick Check:* How do quantum bits make quantum parallelism possible?", {}),
    # A check on the current concept in other words ("qubit", not the name) is fine.
    ("*Quick Check:* How many basis states does one qubit have?", {}),
    # Without check_names (the callers before this fix), the Quick Check rule is off.
    (LIVE_DRIFT_CHECK, {"check_names": ()}),
    # Without must_stay there is nothing to stay on.
    (LIVE_DRIFT_CHECK, {"must_stay": False}),
])
def test_on_topic_or_unguarded_quick_checks_are_not_flagged(text, kw):
    args = {"known_names": [], "catalog_names": PLAN_NAMES, "current_concept": "Quantum Bits", "must_stay": True,
            "check_names": PLAN_NAMES, **kw}
    assert kc.off_track_warnings(text, **args) == []


def test_a_known_concept_in_the_quick_check_is_reported_once():
    ws = kc.off_track_warnings("*Quick Check:* What does quantum parallelism give you?", known_names=["Quantum Parallelism"],
                               catalog_names=PLAN_NAMES, current_concept="Quantum Bits", must_stay=True,
                               check_names=PLAN_NAMES)
    assert [w["error"] for w in ws] == [
        "the Quick Check asks about 'Quantum Parallelism', which the student marked as already known"]


def test_turn_reminder_variants():
    back = kc.turn_reminder(stay_on="Quantum Bits", next_concept=None, known_names=[], back_from="Quantum Parallelism")
    assert "Do not continue with **Quantum Parallelism**. Return to the plan's current concept **Quantum Bits**" in back
    mis = kc.turn_reminder(stay_on="Quantum Bits", next_concept=None, known_names=[], misconception=True)
    assert "misconception about **Quantum Bits**" in mis and "Correct the specific error" in mis
    plain = kc.turn_reminder(stay_on="Quantum Bits", next_concept=None, known_names=[])
    assert "confirm what was right" in plain  # unchanged without the new flags


@pytest.mark.parametrize("msg,expect", [
    ("but i know text splitters nah", ["Text Splitters"]),
    ("I've already learned semantic chunking", ["Semantic Chunking"]),
    ("i am familiar with text splitter", ["Text Splitters"]),
    ("what are text splitters?", []),
    ("i know", []),
])
def test_claimed_known(msg, expect):
    assert kc.claimed_known(msg, CATALOG) == expect


def test_leaving_the_checked_concept_is_flagged_when_the_policy_is_off(tutor, monkeypatch):
    from src.agents import check_grader
    monkeypatch.setenv(check_grader.GRADER_POLICY_ENV, "off")
    reply = f"### {GD_NAME}\n..."
    out = tutor.run([AIMessage(content=reply)], [], learning_paths=[BP_NAME], known_concepts=[GD])
    assert out["on_track"]["rewritten"] is False and len(tutor.llm.calls) == 1  # flagged only
    assert on_track_errors(out) == [f"the reply teaches {GD_NAME!r}, which the student marked as already known "
                                    "(still in the reply)"]


def test_no_marks_and_no_verdict_add_nothing(tutor):
    out = tutor.run([AIMessage(content=f"### {GD_NAME}\n...")], [verdict(answered=False, correct=False)])
    assert "ALREADY KNOWS" not in tutor.system
    assert not [w for w in out["pipeline_warnings"] if w["stage"] in ("tutor_on_track", "known_concepts")]


# --------------------------------------------------------------------------- #
# Repetition guard (gated plan chats; scenario bench 2026-12-25: "ok next" re-sent the same lesson + check)
# --------------------------------------------------------------------------- #

BENCH_LESSON = ("### Quantum Bits\n\n**What it is:** A qubit is the basic unit of quantum information. Unlike a "
                "classical bit, it can be in a superposition of |0> and |1> until it is measured.\n\n---\n\n"
                "*Quick Check:* What is the main property of qubits that distinguishes them from classical bits?")
RECAP = ("### Quantum Bits\n\nIn short: a qubit can hold a mix of 0 and 1 until measured.\n\n---\n\n"
         "*Quick Check:* What happens to a qubit's superposition when you measure it?")


def guard(text, **kw):
    args = {"known_names": [], "catalog_names": PLAN_NAMES, "current_concept": "Quantum Bits", "must_stay": True,
            "check_names": PLAN_NAMES, **kw}
    return [w["error"] for w in kc.off_track_warnings(text, **args)]


@pytest.mark.parametrize("a,b,expect", [
    ("What is the main property of qubits?", "what is the MAIN property of qubits", True),
    ("What is the main property of qubits that distinguishes them from classical bits?",
     "What is the main property of a qubit that distinguishes it from classical bits?", True),
    ("What is the main property of qubits?", "What happens to a qubit when you measure it?", False),
    ("Why?", "Why?", False),                     # too short to call a repeat
    ("What is a qubit made of?", None, False),
])
def test_is_repeated_check(a, b, expect):
    assert kc.is_repeated_check(a, b) is expect


def test_is_repeated_lesson_compares_the_lesson_before_the_quick_check():
    same_lesson_new_check = BENCH_LESSON.replace("What is the main property", "Which property")
    assert kc.is_repeated_lesson(BENCH_LESSON, BENCH_LESSON)
    assert kc.is_repeated_lesson(same_lesson_new_check, BENCH_LESSON)
    assert not kc.is_repeated_lesson(RECAP, BENCH_LESSON)            # short recap, same heading
    assert not kc.is_repeated_lesson("Right.", "Right.")              # one-liners are never repeats
    assert kc.lesson_body("Intro\n*Quick Check:* q?") == "Intro\n*" and kc.lesson_body("no check") == "no check"


def test_regression_the_repeated_lesson_and_quick_check_are_caught():
    errs = guard(BENCH_LESSON, earlier_checks=[kc.quick_check_text(BENCH_LESSON)], earlier_lessons=[BENCH_LESSON])
    assert errs == ["the Quick Check repeats an earlier one; ask a new question",
                    "the reply repeats an earlier lesson on 'Quantum Bits'; give a two-sentence recap instead"]


def test_a_recap_with_a_new_quick_check_is_not_flagged():
    assert guard(RECAP, earlier_checks=[kc.quick_check_text(BENCH_LESSON)], earlier_lessons=[BENCH_LESSON]) == []


def test_without_history_the_repetition_guard_is_off():
    assert guard(BENCH_LESSON) == []
