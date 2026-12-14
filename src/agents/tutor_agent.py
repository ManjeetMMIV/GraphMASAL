import urllib.parse

from langchain_core.messages import SystemMessage, HumanMessage, AIMessage

from src.agents.llm import get_chat_model
from src.agents.state import AgentState
from src.agents.tools import hybrid_retrieval_tool, store_memory_tool
from src.mastery.store import UnknownConceptError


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
    """Build a LangChain messages list: system + prior turns + current user message."""
    messages = [SystemMessage(content=system_prompt)]
    for turn in chat_history:
        role = turn.get("role", "")
        content = turn.get("content", "")
        if role == "user":
            messages.append(HumanMessage(content=content))
        elif role == "assistant":
            messages.append(AIMessage(content=content))
    messages.append(HumanMessage(content=current_input))
    return messages


def tutor_node(state: AgentState):
    """
    The Tutor Agent.
    Proactively teaches the student, structured as a real lesson.
    """
    print("\n--- [Tutor Agent] Executing ---")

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

    # Determine if this is a "start/continue" signal or an actual question
    START_SIGNALS = {"lets start", "let's start", "yes", "ok", "okay", "sure",
                     "go ahead", "start", "begin", "continue", "next", "proceed",
                     "ready", "i'm ready", "yep", "yeah", "alright", "got it"}
    is_continuation = user_input.strip().lower() in START_SIGNALS

    # ------------------------------------------------------------------ #
    # Build retrieval query + concept ID mapping for the LLM
    # ------------------------------------------------------------------ #
    active_plan = state.get("active_plan", [])
    next_concept_name = None
    concept_id_map = {}  # name → id mapping so LLM can pass correct IDs to tools
    rows = []  # Bug 5 fix: initialize before try block to prevent NameError

    # Pre-fetch concept ID → name mapping for the entire active plan
    if active_plan:
        try:
            import os as _os
            from src.graph.db import Neo4jConnection as _Neo4jConn
            _conn = _Neo4jConn(
                _os.getenv("NEO4J_URI", ""),
                _os.getenv("NEO4J_USERNAME", ""),
                _os.getenv("NEO4J_PASSWORD", ""),
            )
            rows = _conn.query(
                "UNWIND $ids AS cid MATCH (c:Concept {id: cid}) RETURN c.id AS id, c.name AS name, c.description AS desc",
                {"ids": active_plan}
            )
            _conn.close()
            for r in (rows or []):
                concept_id_map[r["name"]] = r["id"]
        except Exception as _e:
            import logging as _logging
            _logging.warning(f"Tutor: could not load concept ID map: {_e}")

    if state.get("misconception_detected", False):
        affected = state.get("affected_concepts", [])
        query = ", ".join(affected) or user_input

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

    elif is_continuation and chat_history:
        # Pick up where we left off using the last AI response as context
        last_ai = next(
            (t["content"] for t in reversed(chat_history) if t.get("role") == "assistant"),
            user_input,
        )
        query = last_ai[:200]

    else:
        query = user_input

    print(f"Tutor invoking hybrid retrieval with query: '{query[:80]}...'")
    retrieval_context = hybrid_retrieval_tool.invoke({
        "query": query,
        "student_id": student_id,
    })

    # ------------------------------------------------------------------ #
    # Build the system prompt
    # ------------------------------------------------------------------ #
    if state.get("misconception_detected", False):
        affected = state.get("affected_concepts", [])
        paths = "\n".join(state.get("learning_paths", []))
        system_prompt = f"""You are an expert, structured AI tutor. The student is: {student_id}.
{pace_block}
Long-term memory: {memory_context}

The student has a misconception about: {affected}.
Their mastery estimate for these concepts has been lowered.
Knowledge context: {retrieval_context}
Recommended learning path: {paths}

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

    else:
        learning_paths = state.get("learning_paths", [])
        plan_section = ""
        concept_id_reference = ""
        if learning_paths:
            plan_section = f"""
ACTIVE LEARNING PLAN — teach these concepts IN ORDER, one per response:
{chr(10).join(f'  {i+1}. {c}' for i, c in enumerate(learning_paths))}

Your CURRENT concept to teach is: **{learning_paths[0]}**
After teaching it and checking understanding, move to the next concept in the list.
"""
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

        system_prompt = f"""You are an expert, proactive AI tutor. The student is: {student_id}.
{pace_block}
Long-term memory: {memory_context}
Knowledge retrieved from the Knowledge Graph: {retrieval_context}
{plan_section}{concept_id_reference}
TEACHING RULES — follow these strictly at ALL TIMES:
1. You are a TEACHER, not a chatbot. When the student signals they are ready (says "yes", "ok", "lets start", "next", etc.), DO NOT ask them what topic to start with. IMMEDIATELY begin teaching the next logical piece of content.
2. If an ACTIVE LEARNING PLAN is shown above, always teach the stated CURRENT concept first. Do not skip or reorder.
3. If the student is answering your previous 'Quick Check' question, EVALUATE their answer. If they are CORRECT, you MUST call `record_correct_check_tool` for that concept (it records the evidence; the system computes the new mastery score). Use the EXACT concept_id from the CONCEPT ID REFERENCE table above — never use display names. Then congratulate them and move on to the next concept. If incorrect, correct them gently without calling the tool.
4. For every response where you introduce a new concept, TEACH something concrete using this structure:
   ### [Topic/Concept Name]
   **What it is:** [Clear one-sentence definition]
   **How it works:** [2–4 sentence explanation using simple language and analogies]
   **Example:** [A concrete, relatable real-world or technical example]
   **---**
   *Quick Check:* [Ask ONE specific question to verify the student understood]
5. After the student answers your check question, evaluate their answer, correct any errors, then move on to the NEXT sub-topic.
6. NEVER say "feel free to ask questions", "let me know if you need help", or any other passive phrases. You are always driving the lesson forward.
7. If the student asks a specific question, answer it directly and concisely with an example, then ask a follow-up check question.
8. Do NOT include any YouTube or video links yourself — the system handles that automatically."""

    # ------------------------------------------------------------------ #
    # Invoke LLM with full conversation history and tools
    # ------------------------------------------------------------------ #
    from src.agents.tools import record_correct_check_tool
    llm_with_tools = llm.bind_tools([record_correct_check_tool])
    messages = _build_messages_with_history(system_prompt, chat_history, user_input)

    print("Tutor is generating teaching response...")
    response = llm_with_tools.invoke(messages)

    # Process tool calls if the tutor recorded a correct Quick Check
    final_content = response.content
    mastery_write_errors = []
    tool_results = {}
    if response.tool_calls:
        print(f"Tutor invoked {len(response.tool_calls)} tools for mastery update.")
        for tool_call in response.tool_calls:
            print(f" -> Calling {tool_call['name']} with args: {tool_call['args']}")
            # The evidence always goes to this turn's student, as in the Diagnoser. An LLM-supplied
            # student_id is ignored: the store MERGEs the Student node, so a hallucinated id would
            # otherwise create a phantom student and record the check there.
            llm_student_id = tool_call["args"].get("student_id")
            if llm_student_id not in (None, student_id):
                print(f"Tutor: ignoring LLM-supplied student_id {llm_student_id!r}; recording for {student_id!r}")
            tool_args = {"student_id": student_id, "concept_id": tool_call["args"].get("concept_id")}
            try:
                tool_results[tool_call["id"]] = record_correct_check_tool.invoke(tool_args)
            except UnknownConceptError as exc:
                # Unknown concept id: skip this write, surface it, keep the turn going.
                print(f"Tutor: WARNING mastery not recorded: {exc}")
                mastery_write_errors.append({"agent": "Tutor", "concept_id": str(tool_args["concept_id"]),
                                             "error": str(exc)})
                tool_results[tool_call["id"]] = f"Not recorded: {exc}"

        # If the LLM only returned a tool call and no text, we need to prompt it again
        # to generate the congratulatory message and the next concept.
        if not final_content:
            messages.append(response) # Add the AIMessage with tool_calls
            # Tell the LLM what the tool actually did
            from langchain_core.messages import ToolMessage
            for tc in response.tool_calls:
                messages.append(ToolMessage(content=tool_results[tc["id"]], tool_call_id=tc["id"]))
            print("Tutor generating follow-up response after tool call...")
            followup = llm_with_tools.invoke(messages)
            final_content = followup.content

    # ------------------------------------------------------------------ #
    # CRAG Self-Correction: verify answer is grounded in context
    # ------------------------------------------------------------------ #
    if final_content and retrieval_context and len(final_content) > 100:
        try:
            from src.retrieval.crag import verify_and_correct
            crag_result = verify_and_correct(
                question=user_input,
                answer=final_content,
                context=retrieval_context,
                max_retries=1,
            )
            if crag_result["was_corrected"]:
                print(f"CRAG: Answer was corrected (verification: {crag_result['verification'][:80]}...)")
                final_content = crag_result["answer"]
            else:
                print("CRAG: Answer verified as grounded.")
        except Exception as _crag_err:
            print(f"CRAG: Verification skipped ({_crag_err})")

    # ------------------------------------------------------------------ #
    # Append YouTube suggestions when a new concept is introduced
    # We detect a concept introduction if the response contains a markdown
    # heading (### ...) — which the tutor always generates for new concepts.
    # We track the concept name from learning_paths[0] or fall back to the
    # heading extracted from the response itself.
    # ------------------------------------------------------------------ #
    # Extract ALL ### headings from the response and only add videos for the LAST one
    # (the last heading is always the NEW concept being taught, not a previously mastered one)
    if final_content and "### " in final_content:
        headings = []
        for line in final_content.splitlines():
            stripped = line.strip()
            if stripped.startswith("### "):
                headings.append(stripped[4:].strip())
        
        # Use the LAST heading — that's the concept being introduced now
        concept_for_video = headings[-1] if headings else None
        if concept_for_video:
            print(f"Tutor: appending YouTube suggestions for '{concept_for_video}'")
            final_content = final_content + _make_youtube_links(concept_for_video)

    # ------------------------------------------------------------------ #
    # Update state
    # ------------------------------------------------------------------ #
    updated_chat_history = list(chat_history)
    updated_chat_history.append({"role": "user", "content": user_input})
    updated_chat_history.append({"role": "assistant", "content": final_content})

    memory_topics = state.get("affected_concepts", []) or [state.get("route", "retrieve")]
    store_memory_tool.invoke({
        "student_id": student_id,
        "memory_type": state.get("route", "retrieve"),
        "content": (
            f"User said: {user_input} | "
            f"Route: {state.get('route', 'retrieve')} | "
            f"Tutor taught: {final_content[:300]}"
        ),
        "topics": ", ".join(memory_topics),
        "importance": 0.8 if state.get("misconception_detected", False) else 0.5,
    })

    return {
        "final_response": final_content,
        "retrieved_context": retrieval_context,
        "chat_history": updated_chat_history,
        "mastery_write_errors": mastery_write_errors,
    }
