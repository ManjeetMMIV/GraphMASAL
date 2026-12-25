import logging
import urllib.parse

from langchain_core.messages import SystemMessage, HumanMessage, AIMessage, ToolMessage

from src.agents import check_grader, concepts, known_concepts, turn_intent
from src.agents.guardrails import (CORRECT_CHECK_TOOL, MAX_TUTOR_CORRECT_CHECKS_PER_TURN, UNTRUSTED_NOTE,
                                   CorrectCheckToolArgs, collect_pipeline_warnings, fence_untrusted,
                                   validated_tool_calls)
from src.agents.llm import get_chat_model
from src.agents.router_v2 import CONTINUATION_SIGNALS
from src.agents.state import AgentState
from src.agents.tools import _managed_connection, hybrid_retrieval_tool, record_correct_check_tool
from src.mastery import MASTERY_THRESHOLD
from src.mastery.store import UnknownConceptError
from src.agents import answer_hygiene
from src.retrieval import document_scope, tutor_retrieval
from src.retrieval.crag import get_crag_policy

# Callback tag on the Tutor's answer-generating LLM calls. The SSE layer streams tokens only from
# calls carrying it, so CRAG, compression, the Router and the Diagnoser never leak tokens.
TUTOR_ANSWER_TAG = "tutor_answer"
ANSWER_CONFIG = {"tags": [TUTOR_ANSWER_TAG]}
# The one rewrite of an off-track reply is not streamed: the final message replaces the streamed draft.
ON_TRACK_RETRY_CONFIG = {"tags": ["tutor_on_track_retry"]}

# Gated teaching: the model quoted made-up or stale mastery figures live ("75%" for a stored 0.69); the
# chat page shows the exact figure from the turn metadata instead.
NO_SCORES_RULE = ("Never state a mastery score, percentage or progress figure, even if one appears in the "
                  "material above; the app shows the student's progress.")

# Plan chats (GRAPHMASAL_PLAN_CHAT_POLICY=v2, src.agents.turn_intent). The concept lookup also returns each
# plan concept's material (seeded domain or uploaded document) for materials-only retrieval.
Q_PLAN_CONCEPTS = ("UNWIND $ids AS cid MATCH (c:Concept {id: cid}) RETURN c.id AS id, c.name AS name, "
                   "c.description AS desc")
Q_PLAN_CONCEPTS_V2 = Q_PLAN_CONCEPTS + ", c.source_document AS source_document, c.domain AS domain"
# Live 2026-12-25: with only one-line concept cards the Tutor asked a Quick Check the material could not
# answer ("give an example of a physical system that realizes a qubit") and the next turn had nothing to build on.
PLAN_GROUNDING_RULE = ("COURSE MATERIAL: teach from the course excerpts in the retrieved knowledge when they are "
                       "given, and ask each Quick Check only about what your lesson or those excerpts state.")


def off_material_rule(current_concept: str | None) -> str:
    """The plan-chat instruction for a question the chat's material does not cover (the gate failed)."""
    back = (f"Then return to the CURRENT concept **{current_concept}**: end with ONE Quick Check on "
            f"**{current_concept}**." if current_concept else "Then offer to continue with the learning plan.")
    return ("OFF-MATERIAL QUESTION: this chat's course material does not cover the student's question. Answer it "
            "in 2-3 plain sentences, without a heading, without starting a lesson on it and without quizzing it. "
            + back)


def _make_youtube_links(concept_name: str) -> str:
    """
    Build a small markdown block with 2 YouTube search links for `concept_name`.
    Uses YouTube search URLs so no API key is needed.
    """
    encoded = urllib.parse.quote_plus(concept_name)
    links = [
        f"[🎥 {concept_name} — Tutorial](https://www.youtube.com/results?search_query={encoded}+tutorial+explained)",
        f"[🎬 {concept_name} — Visual Explanation](https://www.youtube.com/results?search_query={encoded}+visual+explanation+animation)",
    ]
    block = (
        "\n\n---\n"
        "**📺 Suggested Videos** *(click to search on YouTube)*\n"
        + "\n".join(f"- {l}" for l in links)
    )
    return block


def _build_messages_with_history(system_prompt: str, chat_history: list, current_input: str) -> list:
    """Build a LangChain messages list: system + prior turns + current user message.

    Earlier answers lose their "Suggested Videos" block: the system appends it, and a model that sees
    it in the history copies it into its own answer (students then saw the block twice).
    """
    messages = [SystemMessage(content=system_prompt)]
    for turn in chat_history:
        role = turn.get("role", "")
        content = turn.get("content", "")
        if role == "user":
            messages.append(HumanMessage(content=content))
        elif role == "assistant":
            messages.append(AIMessage(content=answer_hygiene.strip_video_blocks(content)))
    messages.append(HumanMessage(content=current_input))
    return messages


def tutor_node(state: AgentState):
    """
    The Tutor Agent.
    Proactively teaches the student, structured as a real lesson.

    Retrieval runs inside the chat's document scope (``excluded_document_ids``, set by the API from the
    documents the student ticked for this chat); without it nothing is filtered.
    """
    with document_scope.scoped(state.get("excluded_document_ids")):
        return _tutor_turn(state)


def _tutor_turn(state: AgentState):
    print("\n--- [Tutor Agent] Executing ---")
    crag_policy = get_crag_policy()
    gate_policy = tutor_retrieval.get_gate_policy()
    video_policy = answer_hygiene.get_video_link_policy()

    llm = get_chat_model(temperature=0.7)
    memory_context = state.get("long_term_memory", "")
    retrieval_context = state.get("retrieved_context", "")
    student_id = state["student_id"]
    user_input = state["user_input"]
    chat_history = state.get("chat_history", [])
    pace = state.get("learning_pace", "normal")

    _PACE_INSTRUCTIONS = {
        "slow": """
PACE INSTRUCTIONS — this student prefers a SLOW, deliberate learning pace:
- Use very simple, everyday language. Avoid jargon unless you define it first.
- Break each concept into 2-3 tiny digestible pieces. Never explain more than one idea per paragraph.
- Provide TWO concrete examples per concept (one familiar analogy + one technical).
- Always end with a warm, encouraging sentence before your Quick Check question.
- If the student answers incorrectly, re-explain using a completely fresh analogy — never just repeat the same explanation.
- Keep your total response SHORT (under 200 words). One concept per response only.""",

        "normal": """
PACE INSTRUCTIONS — this student prefers a NORMAL learning pace:
- Use clear language with appropriate technical terms.
- One concrete example per concept is sufficient.
- Encourage but stay focused on the content.""",

        "fast": """
PACE INSTRUCTIONS — this student prefers a FAST learning pace:
- Skip basic preamble. Get straight to the core idea in one sentence.
- Assume they understand standard terminology — no need to define basics.
- ONE crisp example maximum, then immediately ask your check question.
- If they answer the check question correctly, DO NOT pause — immediately begin teaching the NEXT concept in the same response.
- Use a direct, efficient tone. Cut all filler phrases like 'Great question!' or 'That's correct!'.
- Aim for dense, information-packed responses.""",
    }
    pace_block = _PACE_INSTRUCTIONS.get(pace, _PACE_INSTRUCTIONS["normal"])

    active_plan = state.get("active_plan", [])
    # Plan chats (GRAPHMASAL_PLAN_CHAT_POLICY=v2): only read with an active plan, so a chat without one never
    # depends on the flag and keeps every prompt and path byte-identical.
    plan_chat = bool(active_plan) and turn_intent.get_plan_chat_policy() == "v2"

    # Determine if this is a "start/continue" signal or an actual question
    # (the signal set now lives in router_v2, whose Tier-1 rule uses the same test). A plan chat also takes
    # short "go on" messages ("ok next", live 2026-12-25) as a continuation.
    is_continuation = (turn_intent.is_continuation(user_input) if plan_chat
                       else user_input.strip().lower() in CONTINUATION_SIGNALS)
    pipeline_warnings = []

    # Quick Check grading policy. "on": the answer is graded before the Tutor replies and the Tutor stays
    # on a concept until it is mastered ("gated" teaching). "off" (or an invalid value): the pre-fix flow.
    try:
        grader_policy = check_grader.get_grader_policy()
    except ValueError as exc:
        pipeline_warnings.append({"stage": "check_grader", "error": str(exc)})
        grader_policy = None
    gated = grader_policy == "on"
    if gated:
        pace_block = pace_block.replace(
            "- If they answer the check question correctly, DO NOT pause — immediately begin teaching the NEXT "
            "concept in the same response.",
            "- When the CHECK RESULT says the concept is MASTERED, DO NOT pause — immediately begin teaching the "
            "NEXT concept in the same response; otherwise ask the next Quick Check right away.")

    # ------------------------------------------------------------------ #
    # Build retrieval query + concept ID mapping for the LLM
    # ------------------------------------------------------------------ #
    next_concept_name = None
    concept_id_map = {}  # name → id mapping so LLM can pass correct IDs to tools
    rows = []  # Bug 5 fix: initialize before try block to prevent NameError

    # Pre-fetch concept ID → name mapping for the entire active plan
    if active_plan:
        try:
            # Phase 4: the shared pooled connection instead of a new driver per turn.
            with _managed_connection() as _conn:
                rows = _conn.query(Q_PLAN_CONCEPTS_V2 if plan_chat else Q_PLAN_CONCEPTS, {"ids": active_plan})
            if rows is None:
                # The frozen db layer returns None when the query raised (it only prints the error).
                pipeline_warnings.append({"stage": "tutor_concept_map",
                                          "error": "active-plan concept lookup failed (query returned None)"})
            for r in (rows or []):
                concept_id_map[r["name"]] = r["id"]
        except Exception as _e:
            logging.warning(f"Tutor: could not load concept ID map: {_e}")
            pipeline_warnings.append({"stage": "tutor_concept_map", "error": f"{type(_e).__name__}: {_e}"})

    # "I already know this" marks from the plan modal: never taught as a next concept (known_concepts).
    known_ids = known_concepts.clean_known_ids(state.get("known_concepts"))
    known_names: list = []
    if known_ids:
        try:
            _names = {c.id: c.name for c in concepts.get_active_catalog()}
        except Exception as exc:  # noqa: BLE001 - surfaced; the ids still go into the prompt
            _names = {}
            pipeline_warnings.append({"stage": "known_concepts", "error": f"catalog: {type(exc).__name__}: {exc}"})
        known_names = known_concepts.known_concept_names(known_ids, _names)
    known_section = known_concepts.known_block(known_names)
    # The active plan's CURRENT concept: the first unmastered plan concept the Planner listed (known ones
    # dropped). None without a plan, or when the first entry is not a plan concept (e.g. "mastered it all").
    plan_paths = list(state.get("learning_paths", []))
    if known_ids:
        plan_paths = known_concepts.drop_known(plan_paths, known_names, concept_id_map, known_ids)
    plan_current = plan_paths[0] if active_plan and plan_paths and plan_paths[0] in concept_id_map else None
    stay_on = None  # the concept a CHECK RESULT keeps the Tutor on this turn (gated only)
    back_from = None  # gated: the off-plan concept a Quick Check was on; the Tutor returns to plan_current
    current_concept = None
    reminder = ""  # gated: the short reminder placed after the student's message
    _catalog: list = []

    def catalog_names() -> list:
        """Every concept name of the active catalog, read once per turn ([] and a warning on failure)."""
        if not _catalog:
            try:
                _catalog.extend(c.name for c in concepts.get_active_catalog())
            except Exception as exc:  # noqa: BLE001 - surfaced; plan, retrieved and known names still used
                _catalog.append(None)
                pipeline_warnings.append({"stage": "tutor_on_track", "error": f"catalog: {type(exc).__name__}: {exc}"})
        return [n for n in _catalog if n]

    # ------------------------------------------------------------------ #
    # Plan chats: grade first, so the retrieval query can follow the verdict
    # ------------------------------------------------------------------ #
    # With an active plan the grader's candidates are the plan's concepts only, so grading does not depend on
    # this turn's retrieval. The query is then anchored on the concept the reply must be about.
    mastery_write_errors = []
    grade = None
    anchor_name = None
    answered_turn = False
    plan_by_id = {}
    if plan_chat:
        grade = _grade_pending_check(
            policy=grader_policy, state=state, chat_history=chat_history, user_input=user_input,
            is_continuation=is_continuation, plan_rows=rows, retrieval_trace=None, student_id=student_id,
            mastery_write_errors=mastery_write_errors, pipeline_warnings=pipeline_warnings,
            plan_order=[concept_id_map[n] for n in plan_paths if n in concept_id_map],
            current_concept_id=concept_id_map.get(plan_current) if plan_current else None)
        anchor_name = _plan_anchor(grade, plan_paths, plan_current, concept_id_map)
        # An answer to the pending Quick Check (or an attempt the grader could not grade) stays on the plan.
        answered_turn = bool((grade.has_verdict and grade.answered_check) or (grade.ran and grade.error))
        plan_by_id = {r["id"]: r for r in (rows or []) if r.get("id")}

    query_source = "user_input"
    if state.get("misconception_detected", False):
        affected = state.get("affected_concepts", [])
        query = ", ".join(affected) or user_input
        query_source = "affected_concepts" if affected else "user_input"
        mis_anchor = next((plan_by_id[c] for c in affected if c in plan_by_id), None)
        if plan_chat and mis_anchor:
            # Ledger R9, for plan chats: search by the affected plan concept and the student's own claim,
            # not by a list of concept ids.
            anchor_name = mis_anchor.get("name") or mis_anchor["id"]
            query = f"{anchor_name}. {user_input}"

    elif plan_chat and anchor_name and (is_continuation or not chat_history or answered_turn):
        # Follow the plan: the current concept (the next one once the CHECK RESULT says it is mastered).
        anchor_row = plan_by_id.get(concept_id_map[anchor_name], {})
        next_concept_name = anchor_name
        query = f"{anchor_name}. {anchor_row.get('desc') or ''}".strip()
        pending = check_grader.pending_quick_check(chat_history) if answered_turn else None
        asked = known_concepts.quick_check_text(pending) if pending else ""
        if asked:
            query = f"{query} {asked}"
        query_source = "active_plan"

    elif active_plan and (is_continuation or not chat_history):
        # Follow the selected plan — teach the first concept
        next_concept_id = active_plan[0]
        # Look up the name from our pre-fetched map
        row = next((r for r in (rows or []) if r["id"] == next_concept_id), None)
        if row:
            next_concept_name = row["name"]
            next_concept_desc = row.get("desc", "")
            query = f"{next_concept_name}. {next_concept_desc}"
        else:
            query = next_concept_id
        query_source = "active_plan"

    elif is_continuation and chat_history:
        # Pick up where we left off using the last AI response as context
        last_ai = next(
            (t["content"] for t in reversed(chat_history) if t.get("role") == "assistant"),
            user_input,
        )
        query = last_ai[:200]
        query_source = "continuation"

    else:
        query = user_input

    print(f"Tutor invoking hybrid retrieval with query: '{query[:80]}...'")
    retrieved_concept_names: list = []
    off_material = False
    if plan_chat and plan_by_id:
        # Materials-only, document-aware retrieval (src.retrieval.tutor_retrieval.retrieve_for_plan_chat).
        # The gate runs only on a free question and only under gate policy v2; when it fails the question is
        # off the chat's material: a short flagged answer, no mastery write, back to the plan.
        # Without the plan's concepts (the lookup failed, already surfaced as tutor_concept_map) there is
        # nothing to anchor or scope on, and the policy's retrieval below runs as before.
        enforce_gate = gate_policy == "v2" and query_source == "user_input"
        plan_concepts = [tutor_retrieval.PlanConcept(id=r["id"], name=r.get("name") or r["id"],
                                                     description=r.get("desc") or "",
                                                     source_document=r.get("source_document"),
                                                     domain=r.get("domain"))
                         for r in plan_by_id.values()]
        anchor = next((c for c in plan_concepts if anchor_name and c.name == anchor_name
                       and query_source != "user_input"), None)
        materials = _plan_materials(plan_concepts, state)
        with document_scope.materials_only(materials), _managed_connection() as _conn:
            retrieval = tutor_retrieval.retrieve_for_plan_chat_live(_conn, query, student_id, plan=plan_concepts,
                                                                    anchor=anchor, enforce_gate=enforce_gate)
        off_material = not retrieval.passed
        retrieval_trace = {**retrieval.trace(), "query_source": query_source, "gate_enforced": enforce_gate,
                           "off_material": off_material,
                           "materials": {"documents": sorted(materials.documents), "domains": sorted(materials.domains)}}
        pipeline_warnings.extend({"stage": "retrieval_gate", "error": w} for w in retrieval.warnings)
        retrieval_context = retrieval.context if retrieval.passed else ""
        retrieved_concept_names = list(retrieval.concept_names) if retrieval.passed else []
    elif gate_policy == "v2":
        # Phase 5: domain-coherent retrieval with a relevance gate (src.retrieval.tutor_retrieval).
        enforce_gate = query_source == "user_input"
        with _managed_connection() as _conn:
            retrieval = tutor_retrieval.retrieve_for_tutor(_conn, query, student_id, enforce_gate=enforce_gate)
            subjects = None if retrieval.passed else tutor_retrieval.seeded_subjects(_conn)
        retrieval_trace = {**retrieval.trace(), "query_source": query_source, "gate_enforced": enforce_gate}
        pipeline_warnings.extend({"stage": "retrieval_gate", "error": w} for w in retrieval.warnings)
        if not retrieval.passed:
            # Out of curriculum: the fixed abstention message, no LLM call, no video, no mastery write.
            if subjects is None:
                pipeline_warnings.append({"stage": "retrieval_gate",
                                          "error": "seeded-subject lookup failed (query returned None)"})
            final_content = answer_hygiene.abstention_message(subjects or [])
            return {
                "final_response": final_content,
                "retrieved_context": "",
                "chat_history": [*chat_history, {"role": "user", "content": user_input},
                                 {"role": "assistant", "content": final_content}],
                "mastery_write_errors": [],
                "pipeline_warnings": pipeline_warnings,
                "crag": {"checked": False, "corrected": False, "error": None, "skipped": "out of curriculum",
                         "policy": crag_policy},
                "retrieval_trace": retrieval_trace,
                "abstained": True,
            }
        retrieval_context = retrieval.context
        retrieved_concept_names = list(retrieval.concept_names)
    else:
        # Enrichment and compression failures inside the tool (worker threads included) are collected
        # here and surfaced, instead of silently falling back.
        with collect_pipeline_warnings() as retrieval_warnings, \
                tutor_retrieval.collect_retrieval_trace() as trace:
            retrieval_context = hybrid_retrieval_tool.invoke({
                "query": query,
                "student_id": student_id,
            })
        pipeline_warnings.extend(retrieval_warnings)
        retrieval_trace = {"policy": "off", "query_source": query_source, **trace}

    # ------------------------------------------------------------------ #
    # Quick Check grading, before the Tutor writes its answer
    # ------------------------------------------------------------------ #
    if grade is None:  # plan chats graded before retrieval
        grade = _grade_pending_check(
            policy=grader_policy, state=state, chat_history=chat_history, user_input=user_input,
            is_continuation=is_continuation, plan_rows=rows, retrieval_trace=retrieval_trace, student_id=student_id,
            mastery_write_errors=mastery_write_errors, pipeline_warnings=pipeline_warnings,
            plan_order=[concept_id_map[n] for n in plan_paths if n in concept_id_map],
            current_concept_id=concept_id_map.get(plan_current) if plan_current else None)
    # With a verdict the grader has already recorded the evidence; the Tutor gets no tool (no double write).
    # Without one (policy off, nothing to grade, grader failure) the Tutor keeps its own tool call.
    # An off-material answer is never mastery evidence.
    bind_tool = not grade.has_verdict and not off_material

    # ------------------------------------------------------------------ #
    # Build the system prompt
    # ------------------------------------------------------------------ #
    # Phase 4: memories and retrieved documents can contain text a student (or a document author)
    # wrote, so they enter the prompt as fenced, explicitly untrusted data.
    fenced_memory = fence_untrusted(memory_context, "long_term_memory")
    fenced_retrieval = fence_untrusted(retrieval_context, "knowledge_graph_retrieval")
    if state.get("misconception_detected", False):
        affected = state.get("affected_concepts", [])
        paths = "\n".join(state.get("learning_paths", []))
        # Gated + active plan (live 2026-12-24): anchor the remediation on the affected plan concept, by name,
        # and guard the reply; the unanchored reply drifted into a Quick Check on a later plan concept.
        plan_names_by_id = {cid: name for name, cid in concept_id_map.items()}
        anchored = [plan_names_by_id[c] for c in affected if c in plan_names_by_id] if gated and active_plan else []
        if anchored:
            current_concept = stay_on = anchored[0]
            reminder = known_concepts.turn_reminder(stay_on=stay_on, next_concept=None, known_names=known_names,
                                                    misconception=True)
        system_prompt = f"""You are an expert, structured AI tutor. The student is: {student_id}.
{pace_block}
{UNTRUSTED_NOTE}
Long-term memory:
{fenced_memory}

The student has a misconception about: {", ".join(anchored) if anchored else affected}.
Their mastery estimate for these concepts has been lowered.
Knowledge context:
{fenced_retrieval}
Recommended learning path: {paths}
{known_section}
TEACHING RULES — follow these strictly:
1. Gently acknowledge the student's confusion without being harsh.
2. Immediately begin teaching the FIRST concept in the learning path using this format:
   - **Concept:** [name]
   - **What it is:** one clear sentence definition
   - **Why it matters:** one sentence on relevance
   - **Real example:** a concrete, easy-to-understand example
   - **Quick check:** ask the student ONE specific question to verify understanding
3. Do NOT say "feel free to ask" or "let me know if you have questions" — instead always end with your check question.
4. Keep the response focused and educational, not conversational filler."""
        if anchored:
            system_prompt += f"""
5. Stay on **{stay_on}**: first correct the specific error in the student's message, then re-explain that part of
   **{stay_on}**. Do NOT start, teach or quiz any other concept (not the next plan concept, nothing listed under
   "Unlocks" or "Prerequisites"), and do NOT offer to move on. End with ONE Quick Check on **{stay_on}**.
{NO_SCORES_RULE}"""
        elif gated:
            # Stay-on-concept teaching applies after a misconception too (live: "...or move on to the next one?").
            system_prompt += f"""
5. Stay on the concept(s) above: do NOT offer to move on to another concept. End with ONE Quick Check on it.
{NO_SCORES_RULE}"""

    else:
        learning_paths = list(state.get("learning_paths", []))
        if known_ids:
            learning_paths = known_concepts.drop_known(learning_paths, known_names, concept_id_map, known_ids)
        current_concept = learning_paths[0] if learning_paths else None
        check_block = ""
        if gated:
            graded_id = grade.concept_id if grade.has_verdict and grade.answered_check else None
            # A detour (live 2026-12-24): the Quick Check was on another concept than the plan's current one.
            # Its evidence is already recorded; the Tutor goes back to the plan instead of staying on the
            # detour until it is mastered (which kept the chat on plan concept #6 while #1 was current).
            detour = bool(plan_current and graded_id and grade.concept_name
                          and graded_id != concept_id_map.get(plan_current))
            if detour:
                if grade.mastered:
                    learning_paths = [n for n in learning_paths
                                      if n != grade.concept_name and concept_id_map.get(n) != graded_id]
                current_concept = stay_on = plan_current
                back_from = grade.concept_name
            elif grade.mastered:
                # The Planner listed the plan before this turn's write: drop the concept just mastered.
                learning_paths = [n for n in learning_paths
                                  if n != grade.concept_name and concept_id_map.get(n) != grade.concept_id]
                current_concept = learning_paths[0] if learning_paths else None
            elif grade.has_verdict and grade.answered_check and grade.concept_name:
                # Not mastered yet (or answered wrongly): stay on the concept the check was about.
                current_concept = grade.concept_name
                stay_on = grade.concept_name
            check_block = check_grader.check_result_block(grade, next_concept=current_concept,
                                                          back_to=plan_current if detour else None)
            # "but i know text splitters": a deterministic directive instead of trusting rule 11 alone.
            claimed = []
            if known_concepts.says_knows(user_input):
                claimed = known_concepts.claimed_known(
                    user_input, [*known_names, *concept_id_map, *retrieved_concept_names, *catalog_names()])
            claim = known_concepts.claim_block(claimed, known_names, stay_on or current_concept)
            if claim:
                check_block = f"{check_block}\n\n{claim}" if check_block else claim
            reminder = known_concepts.turn_reminder(stay_on=stay_on, next_concept=current_concept,
                                                    known_names=known_names, claim=claim, back_from=back_from)
        plan_section = ""
        concept_id_reference = ""
        if learning_paths and gated:
            plan_section = f"""
ACTIVE LEARNING PLAN — teach these concepts IN ORDER, one at a time:
{chr(10).join(f'  {i+1}. {c}' for i, c in enumerate(learning_paths))}

Your CURRENT concept is: **{current_concept}**
Stay on the CURRENT concept until a CHECK RESULT reports it as MASTERED ({round(MASTERY_THRESHOLD * 100)}%). Never start the next concept on your own.
If the CURRENT concept was already taught earlier in this conversation, do not re-teach the whole lesson: give a two-sentence recap and ask a NEW Quick Check on it.
"""
        elif learning_paths:
            plan_section = f"""
ACTIVE LEARNING PLAN — teach these concepts IN ORDER, one per response:
{chr(10).join(f'  {i+1}. {c}' for i, c in enumerate(learning_paths))}

Your CURRENT concept to teach is: **{learning_paths[0]}**
After teaching it and checking understanding, move to the next concept in the list.
"""
        if check_block:
            plan_section += f"\n{check_block}\n"
            # Build concept_id reference table for the LLM
            if concept_id_map:
                id_lines = []
                for name in learning_paths:
                    cid = concept_id_map.get(name)
                    if cid:
                        id_lines.append(f"  - \"{name}\" → concept_id = \"{cid}\"")
                if id_lines:
                    concept_id_reference = f"""

CONCEPT ID REFERENCE — when calling `record_correct_check_tool`, you MUST use the exact concept_id from this table:
{chr(10).join(id_lines)}
Do NOT pass display names like "What is Motion?". Pass the concept_id like "what-is-motion".
"""

        if gated:
            rule_3 = ("3. When a CHECK RESULT block is shown above, it is the system's grading of the student's answer to "
                      "your previous Quick Check: follow it exactly and never contradict it. The system records mastery; "
                      "you do not.")
            if bind_tool:
                rule_3 += (" If NO CHECK RESULT is shown and the student is answering your previous Quick Check, "
                           "EVALUATE it: if it is CORRECT, call `record_correct_check_tool` for that concept (EXACT "
                           "concept_id from the CONCEPT ID REFERENCE table, never a display name), confirm briefly and ask "
                           "ONE new Quick Check on the same concept; if incorrect, correct them gently without calling "
                           "the tool.")
            rule_5 = ("5. Move to a new concept only when a CHECK RESULT says the current concept is MASTERED; until "
                      "then keep checking the same concept with new questions.")
        else:
            rule_3 = ("3. If the student is answering your previous 'Quick Check' question, EVALUATE their answer. If "
                      "they are CORRECT, you MUST call `record_correct_check_tool` for that concept (it records the "
                      "evidence; the system computes the new mastery score). Use the EXACT concept_id from the CONCEPT "
                      "ID REFERENCE table above — never use display names. Then congratulate them and move on to the "
                      "next concept. If incorrect, correct them gently without calling the tool.")
            rule_5 = ("5. After the student answers your check question, evaluate their answer, correct any errors, "
                      "then move on to the NEXT sub-topic.")

        system_prompt = f"""You are an expert, proactive AI tutor. The student is: {student_id}.
{pace_block}
{UNTRUSTED_NOTE}
Long-term memory:
{fenced_memory}
Knowledge retrieved from the Knowledge Graph:
{fenced_retrieval}
{plan_section}{known_section}{concept_id_reference}
TEACHING RULES — follow these strictly at ALL TIMES:
1. You are a TEACHER, not a chatbot. When the student signals they are ready (says "yes", "ok", "lets start", "next", etc.), DO NOT ask them what topic to start with. IMMEDIATELY begin teaching the next logical piece of content.
2. If an ACTIVE LEARNING PLAN is shown above, always teach the stated CURRENT concept first. Do not skip or reorder.
{rule_3}
4. For every response where you introduce a new concept, TEACH something concrete using this structure:
   ### [Topic/Concept Name]
   **What it is:** [Clear one-sentence definition]
   **How it works:** [2–4 sentence explanation using simple language and analogies]
   **Example:** [A concrete, relatable real-world or technical example]
   **---**
   *Quick Check:* [Ask ONE specific question to verify the student understood]
{rule_5}
6. NEVER say "feel free to ask questions", "let me know if you need help", or any other passive phrases. You are always driving the lesson forward.
7. If the student asks a specific question, answer it directly and concisely with an example, then ask a follow-up check question.
8. Do NOT include any YouTube or video links yourself — the system handles that automatically."""
        if gated:
            system_prompt += f"""
9. {NO_SCORES_RULE}
10. The next concept always comes from the ACTIVE LEARNING PLAN or the CHECK RESULT. The "Prerequisites" and
"Unlocks" listed in the retrieved knowledge are background only: never start teaching a concept, or announce
it as the next one, because it is listed there. When the student asked about a concept outside the plan,
teach it; after they answer its Quick Check, the CHECK RESULT says where to continue: follow it.
11. If the student says they already know a concept, do not re-teach it. If it is in the list of concepts the
student already knows, agree in one sentence and continue with the CURRENT concept; otherwise ask ONE Quick
Check on it so the system can confirm, without a lesson."""

    # Plan chats: teach from the excerpts, and keep every reply on a plan concept. ``guard_on`` is the concept
    # the on-track check holds the reply to: the CHECK RESULT's concept, else (gated plan chat) the current
    # one, so a reply that starts another catalog concept is caught even with no Quick Check pending (live
    # 2026-12-25: "ok next" turned into a TCP lesson and no check ran).
    guard_on = stay_on
    earlier_checks: list = []
    earlier_lessons: list = []
    if plan_chat:
        system_prompt += f"\n{PLAN_GROUNDING_RULE}"
        if gated and guard_on is None and current_concept in concept_id_map:
            guard_on = current_concept
        if gated:
            # What the Tutor already asked and taught in this chat (repetition guard, scenario bench 2026-12-25).
            earlier = [answer_hygiene.strip_video_blocks(t.get("content") or "") for t in chat_history
                       if t.get("role") == "assistant"]
            earlier_checks = [q for q in (known_concepts.quick_check_text(a) for a in earlier) if q]
            earlier_lessons = earlier
            taught_keys = {concepts.normalize_concept_key(n) for a in earlier for n in known_concepts.taught_concepts(a)}
            if (is_continuation and guard_on and not grade.has_verdict
                    and concepts.normalize_concept_key(guard_on) in taught_keys):
                # "ok next" before the current concept is mastered: say why the chat stays, recap, new check.
                line = (f"The student asked to move on, but **{guard_on}** is not mastered yet. Say so in one "
                        f"sentence, recap **{guard_on}** in two sentences (do not re-teach the lesson), and ask ONE "
                        "new Quick Check on it that differs from the earlier ones.")
                reminder = (f"{reminder}\n- {line}" if reminder
                            else f"REMINDER before you reply (from the system, follow it exactly):\n- {line}")
        if off_material:
            rule = off_material_rule(guard_on or plan_current)
            system_prompt += f"\n{rule}"
            reminder = (f"{reminder}\n- {rule}" if reminder
                        else f"REMINDER before you reply (from the system, follow it exactly):\n- {rule}")

    # ------------------------------------------------------------------ #
    # Invoke LLM with full conversation history and tools
    # ------------------------------------------------------------------ #
    llm_with_tools = llm.bind_tools([record_correct_check_tool]) if bind_tool else llm
    messages = _build_messages_with_history(system_prompt, chat_history, user_input)
    if reminder:
        # Last before the reply: the live replay showed rules deep in the system prompt were not enough.
        messages.append(SystemMessage(content=reminder))

    print("Tutor is generating teaching response...")
    response = llm_with_tools.invoke(messages, config=ANSWER_CONFIG)

    # Validate every tool call before any write (wrong tool name, unparseable call or bad
    # arguments raise LLMOutputError and nothing is recorded).
    calls = validated_tool_calls(response, agent="Tutor", tool_name=CORRECT_CHECK_TOOL,
                                 args_model=CorrectCheckToolArgs)
    final_content = response.content
    tool_results, recorded_ids = _record_correct_checks(calls, student_id, mastery_write_errors)

    # If the LLM only returned a tool call and no text, prompt it once more for the
    # congratulatory message and the next concept. That follow-up is the last LLM call: any tool
    # call it makes is not executed, only surfaced.
    if calls and not final_content:
        messages.append(response)  # Add the AIMessage with tool_calls
        # Tell the LLM what the tool actually did
        for call_id, _ in calls:
            messages.append(ToolMessage(content=tool_results[call_id], tool_call_id=call_id))
        print("Tutor generating follow-up response after tool call...")
        followup = llm_with_tools.invoke(messages, config=ANSWER_CONFIG)
        final_content = followup.content
        if getattr(followup, "tool_calls", None) or getattr(followup, "invalid_tool_calls", None):
            n = len(followup.tool_calls or []) + len(followup.invalid_tool_calls or [])
            pipeline_warnings.append({"stage": "tutor_followup",
                                      "error": f"follow-up made {n} tool call(s); not executed (one write round per turn)"})
        if not final_content:
            pipeline_warnings.append({"stage": "tutor_followup", "error": "follow-up returned no text"})

    # ------------------------------------------------------------------ #
    # On-track check (the 2026-12-15 live bug): a reply that teaches or quizzes a known concept, or that
    # starts another concept while the CHECK RESULT said to stay on the checked one. Gated: rewritten once
    # (the rewrite is kept only if it breaks fewer rules). Policy off: flagged only.
    # ------------------------------------------------------------------ #
    on_track = {"checked": False, "violations": [], "rewritten": False, "remaining": []}
    if final_content and (known_names or guard_on):
        names = [*catalog_names(), *concept_id_map, *retrieved_concept_names]

        def _violations(text):
            return known_concepts.off_track_warnings(text, known_names=known_names, catalog_names=names,
                                                     current_concept=guard_on, must_stay=bool(guard_on),
                                                     check_names=[*concept_id_map, *retrieved_concept_names],
                                                     require_quick_check=bool(plan_chat and gated and guard_on),
                                                     earlier_checks=earlier_checks, earlier_lessons=earlier_lessons)

        found = _violations(final_content)
        remaining = found
        on_track.update(checked=True, violations=[w["error"] for w in found])
        if found and gated:
            fix = SystemMessage(content=(
                "Your reply above breaks these rules:\n" + "\n".join(f"- {w['error']}" for w in found)
                + "\nWrite the whole reply again from the start so that it follows the CHECK RESULT"
                + (f" and this reminder:\n{reminder}" if reminder else ".")
                + "\nOutput only the new reply."))
            try:
                print(f"Tutor: reply off track ({len(found)} rule(s) broken); rewriting once.")
                redo = (llm.invoke([*messages, AIMessage(content=final_content), fix],
                                   config=ON_TRACK_RETRY_CONFIG).content or "")
                redo_found = _violations(redo) if redo.strip() else found
                if redo.strip() and len(redo_found) < len(found):
                    final_content, remaining = redo, redo_found
                    on_track["rewritten"] = True
            except Exception as exc:  # noqa: BLE001 - surfaced; the first reply is kept
                pipeline_warnings.append({"stage": "tutor_on_track",
                                          "error": f"rewrite failed: {type(exc).__name__}: {exc}"})
        on_track["remaining"] = [w["error"] for w in remaining]
        for w in found:
            status = ("fixed by one rewrite" if on_track["rewritten"] and w["error"] not in on_track["remaining"]
                      else "still in the reply")
            print(f"Tutor: WARNING {w['error']} ({status})")
            pipeline_warnings.append({"stage": "tutor_on_track", "error": f"{w['error']} ({status})"})

    # ------------------------------------------------------------------ #
    # CRAG Self-Correction: verify answer is grounded in context
    # ------------------------------------------------------------------ #
    crag = {"checked": False, "corrected": False, "error": None, "skipped": None}
    if crag_policy == "crag_v2":
        crag["policy"] = "crag_v2"
    if final_content and retrieval_context and len(final_content) > 100:
        try:
            if crag_policy == "crag_v2":
                from src.retrieval.crag import verify_and_correct_v2
                # A repaired verifier output (stray text after the JSON verdict) is reported as a warning.
                with collect_pipeline_warnings() as crag_warnings:
                    crag_result = verify_and_correct_v2(user_input, final_content, retrieval_context, max_retries=1)
                pipeline_warnings.extend(crag_warnings)
                for key in ("decision", "claims_kept", "claims_dropped", "note_added", "rewrite_rejected",
                            "draft_meta_language", "verification", "verifier_repair"):
                    crag[key] = crag_result.get(key)
                if crag_result.get("note_added"):
                    final_content = crag_result["answer"]  # the draft plus the fixed grounding note
            else:
                from src.retrieval.crag import verify_and_correct
                crag_result = verify_and_correct(
                    question=user_input,
                    answer=final_content,
                    context=retrieval_context,
                    max_retries=1,
                )
            crag["error"] = crag_result.get("error")
            crag["checked"] = crag["error"] is None or crag["error"].startswith("corrector")
            if crag_result["was_corrected"]:
                print(f"CRAG: Answer was corrected (verification: {crag_result['verification'][:80]}...)")
                final_content = crag_result["answer"]
                crag["corrected"] = True
            elif crag["error"]:
                print(f"CRAG: {crag['error']}")
            else:
                print("CRAG: Answer verified as grounded.")
        except Exception as _crag_err:
            logging.exception("CRAG failed; the unverified answer is used")
            crag["error"] = f"{type(_crag_err).__name__}: {_crag_err}"
        if crag["error"]:
            pipeline_warnings.append({"stage": "crag", "error": crag["error"]})
    else:
        crag["skipped"] = ("no answer" if not final_content else "no retrieval context" if not retrieval_context
                           else "answer of 100 characters or fewer")

    # ------------------------------------------------------------------ #
    # Append YouTube suggestions when a new concept is introduced
    # We detect a concept introduction if the response contains a markdown
    # heading (### ...) — which the tutor always generates for new concepts.
    # We track the concept name from learning_paths[0] or fall back to the
    # heading extracted from the response itself.
    # ------------------------------------------------------------------ #
    # Extract ALL ### headings from the response and only add videos for the LAST one
    # (the last heading is always the NEW concept being taught, not a previously mastered one)
    # A block the model wrote itself is removed first; the system appends the only one.
    final_content = answer_hygiene.strip_video_blocks(final_content)
    if off_material:
        # Plan chat, a question the chat's material does not cover: the fixed note, and no video block.
        final_content = (final_content or "").rstrip() + answer_hygiene.GROUNDING_NOTE
    elif video_policy == "on":
        # Phase 5 (GRAPHMASAL_CONCEPT_VIDEO_LINKS=on, independent of the CRAG policy): the taught
        # concept, not a generic last heading ("### Example:", "### Quick Check:").
        concept_for_video = answer_hygiene.pick_video_concept(
            final_content, plan_concept=next_concept_name if query_source == "active_plan" else None,
            retrieved_concepts=retrieved_concept_names)
        if concept_for_video:
            print(f"Tutor: appending YouTube suggestions for '{concept_for_video}'")
            final_content = final_content + _make_youtube_links(concept_for_video)
    elif final_content and "### " in final_content:
        headings = []
        for line in final_content.splitlines():
            stripped = line.strip()
            if stripped.startswith("### "):
                headings.append(stripped[4:].strip())
        
        # Use the LAST heading — that's the concept being introduced now — without a "Next Concept:"
        # prefix (it went into the YouTube search verbatim). The rest stays as Phase 4 had it.
        concept_for_video = answer_hygiene.strip_next_concept_prefix(headings[-1]) if headings else None
        if concept_for_video:
            print(f"Tutor: appending YouTube suggestions for '{concept_for_video}'")
            final_content = final_content + _make_youtube_links(concept_for_video)

    # ------------------------------------------------------------------ #
    # Update state
    # ------------------------------------------------------------------ #
    updated_chat_history = list(chat_history)
    updated_chat_history.append({"role": "user", "content": user_input})
    updated_chat_history.append({"role": "assistant", "content": final_content})

    # The long-term memory write moved to the MemoryWriter node (src.agents.memory_agent), which
    # runs after the final message has been streamed.
    return {
        "final_response": final_content,
        "retrieved_context": retrieval_context,
        "chat_history": updated_chat_history,
        "mastery_write_errors": mastery_write_errors,
        "pipeline_warnings": pipeline_warnings,
        "crag": crag,
        "retrieval_trace": retrieval_trace,
        "check_grade": grade.trace(),
        "on_track": on_track,
        "abstained": False,
    }


def _plan_anchor(grade, plan_paths: list, plan_current: str | None, concept_id_map: dict) -> str | None:
    """The plan concept a plan-chat turn follows: the current one, or the next one when this turn's CHECK
    RESULT mastered the current one (a mastered detour concept leaves the current one in place). None when
    the plan has nothing left or its first entry is not a plan concept."""
    if (grade is not None and grade.has_verdict and grade.answered_check and grade.mastered
            and grade.concept_id):
        rest = [n for n in plan_paths if n != grade.concept_name and concept_id_map.get(n) != grade.concept_id]
        return rest[0] if rest and rest[0] in concept_id_map else None
    return plan_current


def _plan_materials(plan_concepts, state) -> document_scope.Materials:
    """A plan chat's materials: the documents and seeded domains of the plan's concepts, plus the chat's
    visible uploads and course materials and its course domains (set by the API; absent in benches)."""
    return document_scope.Materials(
        documents=[*(c.source_document for c in plan_concepts), *(state.get("material_document_ids") or [])],
        domains=[*(c.domain for c in plan_concepts), *(state.get("material_domains") or [])])


def _read_mastery(student_id: str, concept_id: str) -> float | None:
    """The stored mastery score of one concept for one student (None when there is none)."""
    with _managed_connection() as conn:
        rows = conn.query(
            "MATCH (:Student {id: $sid})-[r:HAS_MASTERY_OF]->(:Concept {id: $cid}) RETURN r.score AS score",
            {"sid": student_id, "cid": concept_id})
    if not rows or rows[0].get("score") is None:
        return None
    return float(rows[0]["score"])


def _grade_pending_check(*, policy, state, chat_history, user_input, is_continuation, plan_rows,
                         retrieval_trace, student_id, mastery_write_errors,
                         pipeline_warnings, plan_order=(), current_concept_id=None) -> check_grader.GradeResult:
    """Grade the student's answer to a pending Quick Check before the Tutor replies.

    With an active plan the candidate concepts are the plan's concepts only: the unmastered ones
    (``plan_order``) first, so the current one always fits under ``MAX_CANDIDATES``, and the grader is told
    which one is current. Live 2026-12-24: with retrieved course concepts among the candidates, a course
    concept that duplicates the plan's got the credit and the roadmap never moved. Without a plan the
    candidates are the concepts retrieved this turn. A correct verdict
    is written through ``_record_correct_checks`` (strict resolution, student-id guard, per-turn cap)
    and the new score is read back, so the Tutor knows whether the concept is now mastered.
    """
    if policy is None:
        return check_grader.GradeResult(ran=False, skipped="invalid policy")
    check_text, skip = check_grader.should_grade(
        policy=policy, chat_history=chat_history, misconception_detected=state.get("misconception_detected", False),
        is_continuation=is_continuation, recorded_this_turn=[])
    if check_text is None:
        return check_grader.GradeResult(ran=False, skipped=skip)

    plan = {r["id"]: (r["id"], r.get("name") or r["id"]) for r in (plan_rows or []) if r.get("id")}
    candidates: list = [plan[cid] for cid in plan_order if cid in plan]
    candidates += [c for cid, c in plan.items() if c not in candidates]
    retrieved_ids = [c for c in (retrieval_trace or {}).get("concept_ids") or [] if isinstance(c, str)]
    if retrieved_ids and not candidates:
        try:
            names = {c.id: c.name for c in concepts.get_active_catalog()}
        except Exception as exc:  # noqa: BLE001 - surfaced, the plan candidates are still used
            names = {}
            pipeline_warnings.append({"stage": "check_grader", "error": f"catalog: {type(exc).__name__}: {exc}"})
        known = {cid for cid, _ in candidates}
        candidates += [(cid, names.get(cid) or cid) for cid in retrieved_ids if cid not in known]

    result = check_grader.grade_quick_check(check_text, user_input, candidates, current_concept_id=current_concept_id)
    if result.error:
        print(f"Tutor: WARNING Quick Check grader failed: {result.error}")
        pipeline_warnings.append({"stage": "check_grader", "error": result.error})
    elif result.answered_check and result.correct and result.concept_id:
        print(f"Tutor: Quick Check graded correct for {result.concept_id!r}; recording evidence.")
        args = CorrectCheckToolArgs(concept_id=result.concept_id)
        _, recorded = _record_correct_checks([("check_grader", args)], student_id, mastery_write_errors)
        result.recorded = bool(recorded)
        if recorded:
            try:
                result.mastery_after = _read_mastery(student_id, recorded[0])
            except Exception as exc:  # noqa: BLE001 - surfaced; the Tutor then stays on the concept
                pipeline_warnings.append({"stage": "check_grader",
                                          "error": f"mastery read-back: {type(exc).__name__}: {exc}"})
            if result.mastery_after is not None:
                result.mastered = result.mastery_after >= MASTERY_THRESHOLD
            print(f"Tutor: mastery of {recorded[0]!r} is now {result.mastery_after} (mastered={result.mastered}).")
    else:
        print(f"Tutor: Quick Check grader: answered={result.answered_check} correct={result.correct} "
              f"concept={result.concept_id!r}; nothing recorded.")
    return result


def _record_correct_checks(calls, student_id: str, mastery_write_errors: list) -> tuple[dict, list]:
    """Record validated correct-check calls; return (tool result text per call id, recorded concept ids).

    Every concept reference must resolve exactly against the active curriculum graph. Unknown
    references and calls beyond the per-turn cap are skipped and surfaced. The evidence always goes
    to this turn's student: an LLM-supplied ``student_id`` is ignored (the store MERGEs the Student
    node, so a hallucinated id would otherwise create a phantom student).
    """
    tool_results: dict = {}
    if not calls:
        return tool_results, []
    print(f"Tutor invoked {len(calls)} tools for mastery update.")
    catalog = concepts.get_active_catalog()
    recorded: list = []
    for call_id, args in calls:
        print(f" -> Calling {CORRECT_CHECK_TOOL} with args: {args.model_dump()}")
        if args.student_id not in (None, student_id):
            print(f"Tutor: ignoring LLM-supplied student_id {args.student_id!r}; recording for {student_id!r}")
        try:
            concept_id = catalog.resolve_id(args.concept_id)
        except UnknownConceptError as exc:
            # Unknown concept id: skip this write, surface it, keep the turn going.
            print(f"Tutor: WARNING mastery not recorded: {exc}")
            mastery_write_errors.append({"agent": "Tutor", "concept_id": args.concept_id, "error": str(exc)})
            tool_results[call_id] = f"Not recorded: {exc}"
            continue
        if concept_id in recorded:
            tool_results[call_id] = f"Already recorded this turn for {concept_id!r}; counted once."
            continue
        if len(recorded) >= MAX_TUTOR_CORRECT_CHECKS_PER_TURN:
            error = (f"per-turn cap: the Tutor records at most {MAX_TUTOR_CORRECT_CHECKS_PER_TURN} correct check per "
                     f"turn; {concept_id!r} was not recorded")
            print(f"Tutor: WARNING {error}")
            mastery_write_errors.append({"agent": "Tutor", "concept_id": concept_id, "error": error})
            tool_results[call_id] = f"Not recorded: {error}"
            continue
        try:
            tool_results[call_id] = record_correct_check_tool.invoke({"student_id": student_id, "concept_id": concept_id})
        except UnknownConceptError as exc:
            # The concept left the graph after the catalog was read. Every other error propagates.
            print(f"Tutor: WARNING mastery not recorded: {exc}")
            mastery_write_errors.append({"agent": "Tutor", "concept_id": concept_id, "error": str(exc)})
            tool_results[call_id] = f"Not recorded: {exc}"
            continue
        recorded.append(concept_id)
    return tool_results, recorded
