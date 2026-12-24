from __future__ import annotations

from langchain_core.messages import SystemMessage, HumanMessage, AIMessage

from src.agents import concepts
from src.agents.concepts import CONCEPT_ALIASES, normalize_concept_key
from src.agents.guardrails import (MAX_DIAGNOSER_CONCEPTS_PER_TURN, MISCONCEPTION_TOOL, MisconceptionToolArgs,
                                   validated_tool_calls)
from src.agents.llm import get_chat_model
from src.agents.state import AgentState
from src.agents.tools import record_misconception_tool
from src.mastery.store import UnknownConceptError
from src.mastery.tracker import SEVERITIES

# Kept for tests/eval_diagnoser.py and older imports; the table itself lives in src.agents.concepts.
_CONCEPT_ALIASES = CONCEPT_ALIASES


def _normalize_concept_id(raw_id: str) -> str:
    """Strict normalization (Phase 4, S1): an exact alias maps to its canonical id; anything else is
    returned as its normalized key. There is no substring fallback (v1 mapped any fragment of any
    alias to some concept). Resolution against the live graph is ``concepts.ConceptCatalog.resolve``."""
    key = normalize_concept_key(raw_id) if isinstance(raw_id, str) else ""
    return CONCEPT_ALIASES.get(key, key)


def diagnoser_node(state: AgentState):
    """
    The Diagnoser Agent.
    Analyzes the user's input to determine if they are struggling with a concept
    or asserting a fundamental misconception.

    Every tool call is validated before anything is written (a schema violation raises
    ``LLMOutputError``), and every concept reference must resolve exactly against the active
    curriculum graph (``src.agents.concepts``). A reference that does not resolve is skipped and
    surfaced in ``mastery_write_errors``; it never falls through to another concept.
    """
    print("\n--- [Diagnoser Agent] Executing ---")

    llm = get_chat_model(temperature=0)
    llm_with_tools = llm.bind_tools([record_misconception_tool])

    catalog = concepts.get_active_catalog()
    # With an active plan, misconceptions are recorded only on plan concepts (live 2026-12-24: a course
    # concept that duplicates the plan's "Quantum Bits" was lowered instead, so the roadmap never showed it).
    # Without a plan (every eval run), the full catalog is listed exactly as before.
    plan_ids = {cid for cid in state.get("active_plan") or [] if cid in catalog}
    listed = [c for c in catalog if c.id in plan_ids] if plan_ids else list(catalog)
    concept_list_text = "\n".join(f"  - `{c.id}`: {c.name} ({c.description})" for c in listed)

    system_prompt = f"""You are the Diagnostic Engine of an AI Tutor.
The student's ID is: {state['student_id']}.

Your sole job is to detect whether the student is expressing a fundamental misconception or severe misunderstanding about a computer science concept.

## Known Knowledge Graph Concepts (USE THESE EXACT IDs):
{concept_list_text}

## Classification Rules:
1. **Misconception (Invoke `record_misconception_tool`)**:
   - The student states a factual falsehood, anti-pattern, or false assumption as if it were true.
   - Examples of misconceptions:
     * "I want to update just one field so I should use PUT" -> `http-methods`
     * "To get active orders I should create GET /getOrders" -> `resource-naming`
     * "If validation fails I return 200 OK with error in body" -> `status-codes-and-errors`
     * "Store price as float in JSON body" -> `request-response-design`
     * "CPU executes programs directly from hard drive" -> `computer-architecture`
     * "Child process shares same memory space as parent after fork" -> `processes`
     * "Round robin guarantees shortest jobs finish first" -> `scheduling`
     * "Paging suffers from external fragmentation" -> `paging`
     * "On multi-core, no need to worry about race conditions" -> `concurrency-and-threads`

2. **NOT a Misconception (DO NOT invoke any tool)**:
   - The student asks a question ("How should I...", "What is the difference between...", "Why does...").
   - The student expresses uncertainty or asks for advice without asserting an error ("Should I use cursor pagination?").
   - The student states a factually correct statement ("PUT replaces the entire resource", "GET is idempotent", "Virtual memory translates virtual addresses").

## Severity (required whenever you record a misconception):
- `minor`: a careless slip or a local inaccuracy in an otherwise sound statement (e.g. right idea, one wrong detail or number).
- `moderate`: a clear misconception about one aspect of the concept (e.g. "use PUT to update just one field").
- `severe`: a claim that contradicts the concept's core definition or a fundamental principle (e.g. "the CPU executes programs directly from the hard drive").

## Action:
- If and ONLY IF a misconception is asserted, invoke `record_misconception_tool(student_id='{state['student_id']}', concept_id='<EXACT_ID_FROM_LIST>', severity='<minor|moderate|severe>')`.
- If NO misconception is present, output a brief explanation without calling any tools."""

    messages = [SystemMessage(content=system_prompt)]
    for turn in state.get("chat_history", []):
        if turn.get("role") == "user":
            messages.append(HumanMessage(content=turn["content"]))
        elif turn.get("role") == "assistant":
            messages.append(AIMessage(content=turn["content"]))
    messages.append(HumanMessage(content=state["user_input"]))

    response = llm_with_tools.invoke(messages)

    # Validate every tool call before any write: an unparseable call, an unbound tool name, a missing
    # or non-string concept_id or an invalid severity raises here and nothing is recorded.
    calls = validated_tool_calls(response, agent="Diagnoser", tool_name=MISCONCEPTION_TOOL,
                                 args_model=MisconceptionToolArgs)

    student_id = state["student_id"]
    affected_concepts: list[str] = []
    flagged_concepts: list[str] = []
    severity_by_concept: dict = {}
    mastery_write_errors: list[dict] = []

    if not calls:
        print("Diagnoser: No misconceptions detected.")
    else:
        print(f"Diagnoser invoked {len(calls)} tools.")
    for _, args in calls:
        if args.student_id not in (None, student_id):
            print(f"Diagnoser: ignoring LLM-supplied student_id {args.student_id!r}; recording for {student_id!r}")
        try:
            concept_id = catalog.resolve_id(args.concept_id)
        except UnknownConceptError as exc:
            # Empty, fragmentary or hallucinated ids never map to another concept: skip and surface.
            print(f"Diagnoser: WARNING mastery not recorded: {exc}")
            mastery_write_errors.append({"agent": "Diagnoser", "concept_id": args.concept_id, "error": str(exc)})
            continue
        if plan_ids and concept_id not in plan_ids:
            error = f"{concept_id!r} is not in the active plan; mastery not recorded"
            print(f"Diagnoser: WARNING {error}")
            mastery_write_errors.append({"agent": "Diagnoser", "concept_id": args.concept_id, "error": error})
            continue
        if concept_id not in flagged_concepts:
            flagged_concepts.append(concept_id)
        # One observation per concept per message: the most severe flag wins, so a duplicated tool
        # call cannot count the same statement twice.
        previous = severity_by_concept.get(concept_id)
        if previous is None or SEVERITIES.index(args.severity) > SEVERITIES.index(previous):
            severity_by_concept[concept_id] = args.severity
        print(f"Diagnoser identified misconception on: {concept_id} ({args.severity.value})")

    # Per-turn cap: one message can lower at most MAX_DIAGNOSER_CONCEPTS_PER_TURN concepts.
    for concept_id in flagged_concepts[MAX_DIAGNOSER_CONCEPTS_PER_TURN:]:
        mastery_write_errors.append({
            "agent": "Diagnoser", "concept_id": concept_id,
            "error": (f"per-turn cap: the Diagnoser records at most {MAX_DIAGNOSER_CONCEPTS_PER_TURN} concepts per "
                      f"message; {concept_id!r} was not recorded"),
        })

    for concept_id in flagged_concepts[:MAX_DIAGNOSER_CONCEPTS_PER_TURN]:
        try:
            record_misconception_tool.invoke({
                "student_id": student_id,
                "concept_id": concept_id,
                "severity": severity_by_concept[concept_id].value,
            })
        except UnknownConceptError as exc:
            # The concept left the graph after the catalog was read: skip, surface, keep the turn going.
            # Every other error propagates.
            print(f"Diagnoser: WARNING mastery not recorded: {exc}")
            mastery_write_errors.append({"agent": "Diagnoser", "concept_id": concept_id, "error": str(exc)})
        else:
            # Only a recorded concept counts as affected, so the Planner and the Tutor (whose
            # prompt says the estimate "has been lowered") never act on a rejected id.
            affected_concepts.append(concept_id)

    return {
        "misconception_detected": bool(affected_concepts),
        "affected_concepts": affected_concepts,
        "mastery_write_errors": mastery_write_errors,
    }
