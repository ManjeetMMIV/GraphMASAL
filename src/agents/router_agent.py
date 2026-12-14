"""Router agent: decides between the diagnose-and-plan path and direct retrieval tutoring.

Phase 4 keeps v1's routing procedure here, byte-for-byte in its prompt, cues and few-shots
(``build_v1_messages``, ``parse_v1_lenient``, ``apply_confidence_gating``), and adds the policy
switch. ``GRAPHMASAL_ROUTER_POLICY`` selects:

* ``hybrid_v2`` (default): ``src.agents.router_v2``. Local Tier-1 rules plus a MiniLM logistic
  classifier; the v1 LLM prompt only runs when Tier 1 is not confident enough.
* ``llm_v1``: v1's LLM-only routing with the same decisions, except that parse failures are
  recorded in ``route_meta.error`` instead of disappearing into the ``retrieve`` default.

The router no longer writes ``long_term_memory``: the ``MemoryRecall`` node fetches it in
parallel with routing (``src.agents.workflow``). The router recalls memory only for its own LLM
prompt, so memory recall is skipped whenever no LLM call is made.
"""
import json as _json
import math
import time

from langchain_core.messages import HumanMessage, SystemMessage, AIMessage

from src.agents.llm import get_chat_model
from src.agents.state import AgentState
from src.agents.tools import recall_memory_tool


# ── Keyword heuristics (expanded) ──────────────────────────────────────────
DIAGNOSIS_CUES = (
    "wrong",
    "mistake",
    "confused",
    "confusing",
    "failed",
    "don't understand",
    "dont understand",
    "do not understand",
    "stuck",
    "misunderstood",
    "help me learn",
    "what should i learn",
    "plan for",
    "struggling",
    "struggle",
    "can't figure out",
    "having trouble",
    "keep getting",
    "keep failing",
    "messed up",
    "lost on",
    "no idea how",
    "bombed",
    "need help with",
    "going wrong",
    "not working for me",
    "got it wrong",
    "my answer was wrong",
    "i thought it was",
    "isn't it supposed to",
    "why did i get",
    "what am i doing wrong",
    "i failed",
    "i bombed",
    "remediation",
    "remediate",
    "fix my understanding",
    "learn from scratch",
)

RETRIEVE_CUES = (
    "what is",
    "what are",
    "explain",
    "define",
    "describe",
    "how does",
    "how do",
    "tell me about",
    "give me an example",
    "show me",
    "difference between",
    "compare",
    "list the",
    "what does",
    "why is",
    "why do",
    "when is",
    "advantages of",
    "disadvantages of",
)

# ── Few-shot examples for the LLM router ───────────────────────────────────
_FEW_SHOT_EXAMPLES = """
Example 1:
Student says: "What is virtual memory?"
Your answer: {"route": "retrieve", "reason": "Student asks a direct factual question about a concept definition."}

Example 2:
Student says: "I keep getting segmentation faults when I try to implement paging. I don't know what I'm doing wrong."
Your answer: {"route": "diagnose", "reason": "Student signals repeated failure and confusion about paging, indicating a misconception."}

Example 3:
Student says: "Can you explain the difference between threads and processes?"
Your answer: {"route": "retrieve", "reason": "Student requests a comparative explanation — factual retrieval."}

Example 4:
Student says: "I thought mutex and semaphore were the same thing but my exam answer was marked wrong."
Your answer: {"route": "diagnose", "reason": "Student reveals a confirmed misconception (mutex vs semaphore) that led to a wrong answer."}

Example 5:
Student says: "How are page tables implemented in x86 architecture?"
Your answer: {"route": "retrieve", "reason": "Student asks a specific technical question — factual retrieval."}

Example 6:
Student says: "I'm totally lost on file systems, can you create a learning plan for me?"
Your answer: {"route": "diagnose", "reason": "Student explicitly requests remediation and a learning plan, indicating they are stuck."}

Example 7:
Student says: "What should I study to prepare for deadlocks?"
Your answer: {"route": "diagnose", "reason": "Student asks for a learning plan / study preparation, which needs diagnostic path planning."}

Example 8:
Student says: "Give me some examples of REST API status codes."
Your answer: {"route": "retrieve", "reason": "Student asks for examples of a concept — straightforward factual retrieval."}

Example 9:
Student says: "Explain why my specific code snippet `int *p; *p = 5;` causes a crash."
Your answer: {"route": "diagnose", "reason": "Student asks to diagnose an error in their specific code/implementation."}

Example 10:
Student says: "Can you explain how a multi-level feedback queue works? I'm having a hard time grasping the concept."
Your answer: {"route": "retrieve", "reason": "Student is asking for an explanation of a general concept despite expressing difficulty."}

Example 11:
Student says: "I understand TLBs, but in my simulation the hit rate is 10%. Is my matrix loop causing thrashing?"
Your answer: {"route": "diagnose", "reason": "Student reports an unexpected result in their simulation and asks to diagnose the cause."}

Example 12:
Student says: "I am so lost. Please just tell me what DMA (Direct Memory Access) stands for and what it does."
Your answer: {"route": "retrieve", "reason": "Student is asking for a direct definition and summary of what a concept does."}

Example 13:
Student says: "L1 regularization prevents overfitting by shrinking all weights proportionally by a constant fraction."
Your answer: {"route": "diagnose", "reason": "Student asserts a declarative factual claim containing a misconception, requiring diagnostic verification and remediation."}

Example 14:
Student says: "Relational foreign keys enforce physical disk ordering of child rows on secondary storage."
Your answer: {"route": "diagnose", "reason": "Student makes an assertion about database architecture that expresses a misconception, requiring diagnosis."}
"""


DEFINITION_SHORTCUT_REASON = "User asked a direct, short factual definition."
DEFAULT_REASON = "Defaulted to retrieval-oriented tutoring."
GATING_CONFIDENCE = 0.6
ROUTES = ("diagnose", "retrieve")


def is_pure_definition(user_text: str) -> bool:
    """v1's definition shortcut, verbatim. ``user_text`` must already be ``strip().lower()``-ed."""
    return user_text.startswith(("what is ", "what are ", "define ")) and len(user_text.split()) <= 7 and not any(k in user_text for k in ("my", "i ", "me", "code", "fail", "crash", "bug", "wrong", "error"))


def has_diagnosis_cue(user_text: str) -> bool:
    """v1's diagnosis-cue test (substring match on the lower-cased message)."""
    return any(cue in user_text for cue in DIAGNOSIS_CUES)


def build_v1_messages(user_input: str, student_id: str, chat_history, memory_context: str) -> list:
    """The exact message list v1's router sends to the LLM (prompt parity is tested against baseline_v1)."""
    system_prompt = f"""You are a routing classifier for an adaptive tutoring system.
The current student's ID is {student_id}.

Your task: classify the student's message into exactly ONE route.

## Routes
- **diagnose**:
  * The student reports an error, bug, crash, or unexpected behavior in their own code, simulation, or lab.
  * The student reveals a confirmed misconception ("I thought X was Y", "my exam answer was marked wrong").
  * The student makes an assertion or declarative claim that embodies a potential misconception or factual error (e.g. "Softmax outputs represent true Bayesian probabilities...", "L1 regularization shrinks weights by a constant fraction...").
  * The student asks for remediation, a learning plan, or what they should study to fix their understanding.
  * The student asks "what did I do wrong" or "what did I miss in my design".

- **retrieve**:
  * The student asks for a factual definition, explanation, overview, or comparison of a standard concept ("What is X", "How does Y work", "Compare A and B").
  * The student asks for examples or documentation of a topic.
  * Even if the student says "I'm having a hard time" or "I am so lost", if their actual request is "explain X" or "tell me what X does", route to **retrieve**.

## Decision Rules
1. Troubleshooting own code/simulation/lab/exam mistake -> **diagnose**.
2. Asking for a study plan / roadmap / remediation -> **diagnose**.
3. Concept definition, explanation, or standard comparison -> **retrieve**.
4. When in doubt, prioritize whether the user needs debugging/diagnosis of their work (diagnose) vs learning a concept (retrieve).

## Relevant long-term memory
{memory_context}

## Few-Shot Examples
{_FEW_SHOT_EXAMPLES}

## Output Format
Return ONLY a JSON object (no markdown fencing):
{{"route": "diagnose" or "retrieve", "reason": "short reason", "confidence": 0.0 to 1.0}}
"""

    # Build messages with full conversation history so routing is context-aware
    messages = [SystemMessage(content=system_prompt)]
    for turn in chat_history or []:
        if turn.get("role") == "user":
            messages.append(HumanMessage(content=turn["content"]))
        elif turn.get("role") == "assistant":
            messages.append(AIMessage(content=turn["content"]))
    messages.append(HumanMessage(content=user_input))
    return messages


def strip_code_fence(response: str) -> str:
    """v1's markdown-fence stripping."""
    cleaned = response.strip()
    if cleaned.startswith("```"):
        cleaned = "\n".join(cleaned.split("\n")[1:])
    if cleaned.endswith("```"):
        cleaned = "\n".join(cleaned.split("\n")[:-1])
    return cleaned.strip()


def parse_v1_lenient(response: str) -> tuple[str, str, float, str | None]:
    """v1's parse, with the same decisions, plus a record of what was wrong with the output.

    Returns ``(route, reason, confidence, error)``. ``route``/``reason``/``confidence`` are exactly
    what v1 would use. ``error`` is None for a well-formed answer, otherwise a description of
    every problem v1 silently papered over (unparseable JSON, an invalid or missing route, a
    missing, non-numeric, non-finite or out-of-range confidence).

    One deliberate difference: a non-numeric ``confidence`` such as ``null`` or a list raises an
    uncaught ``TypeError`` in v1 and crashes the turn; here it takes v1's text-fallback branch
    and is recorded.
    """
    route = "retrieve"
    reason = DEFAULT_REASON
    confidence = 0.5
    problems: list[str] = []

    try:
        parsed = _json.loads(strip_code_fence(response))
        raw_route = parsed.get("route", "")
        candidate = raw_route.strip().lower()
        if candidate in {"diagnose", "retrieve"}:
            route = candidate
        else:
            problems.append(f"invalid route {raw_route!r} (v1 default 'retrieve' kept)")
        reason = parsed.get("reason", reason)
        if "confidence" not in parsed:
            problems.append("missing confidence (v1 default 0.5 used)")
        elif isinstance(parsed["confidence"], bool) or not isinstance(parsed["confidence"], (int, float)):
            problems.append(f"confidence {parsed['confidence']!r} is not a JSON number (v1 coerces it)")
        confidence = float(parsed.get("confidence", 0.5))
        if not math.isfinite(confidence):
            problems.append(f"non-finite confidence {confidence!r}")
        elif not 0.0 <= confidence <= 1.0:
            problems.append(f"confidence {confidence!r} outside [0, 1]")
    except (_json.JSONDecodeError, ValueError, AttributeError, TypeError) as exc:
        problems.append(f"unparseable router output ({type(exc).__name__}: {exc}); v1 text fallback used")
        # Fall back to line-based parsing for robustness
        for line in response.splitlines():
            normalized = line.strip()
            if normalized.upper().startswith("ROUTE:"):
                candidate = normalized.split(":", 1)[1].strip().lower()
                if candidate in {"diagnose", "retrieve"}:
                    route = candidate
            elif normalized.upper().startswith("REASON:"):
                reason = normalized.split(":", 1)[1].strip() or reason

    return route, reason, confidence, ("; ".join(problems) or None)


def apply_confidence_gating(route: str, reason, confidence: float, user_text: str) -> tuple[str, object]:
    """v1's Tier-3 gating: a low-confidence LLM answer plus a diagnosis cue routes to diagnose."""
    # If LLM confidence is low and diagnosis cues are present, defer to diagnose (safety first)
    if confidence < GATING_CONFIDENCE and has_diagnosis_cue(user_text):
        route = "diagnose"
        reason = f"Low-confidence LLM ({confidence:.2f}) overridden by diagnose cue."
    return route, reason


def recall_for_prompt(user_input: str, student_id: str) -> str:
    """Long-term memory for the router prompt (the same tool call v1 makes)."""
    return recall_memory_tool.invoke({"query": user_input, "student_id": student_id})


def new_route_meta(policy: str) -> dict:
    """Every ``route_meta`` key, so the SSE/log contract is stable whatever path was taken."""
    return {
        "policy": policy,
        "tier": None,            # 1 = local rules/classifier decided, 2 = an LLM call was made
        "decided_by": None,      # "rule" | "tier1" | "tier2" | "tier1_fallback"
        "rule": None,            # "continuation" | "definition_shortcut"
        "confidence": None,      # confidence of the component that decided (None for rules)
        "p_diagnose": None,      # Tier-1 classifier P(diagnose), when it ran
        "llm_confidence": None,  # Tier-2 confidence, when valid and finite
        "tau": None,             # Tier-1 acceptance threshold in force
        "fallback_reason": None, # why Tier 2 was consulted
        "error": None,           # malformed LLM output, recorded rather than hidden
        "tier1_ms": None,
        "recall_ms": None,
        "tier2_ms": None,
        "llm_calls": 0,
    }


def _finite_or_none(x) -> float | None:
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def llm_v1_route(user_input: str, student_id: str, chat_history=None) -> dict:
    """v1's routing decision procedure (definition shortcut, then the LLM, then gating)."""
    meta = new_route_meta("llm_v1")
    user_text = user_input.strip().lower()

    # ── Heuristics: Only shortcut trivial/pure textbook definitions ──
    t0 = time.perf_counter()
    if is_pure_definition(user_text):
        meta.update(tier=1, decided_by="rule", rule="definition_shortcut",
                    tier1_ms=(time.perf_counter() - t0) * 1000.0)
        print("Router selected retrieve path via simple definition shortcut.")
        return {"route": "retrieve", "route_reason": DEFINITION_SHORTCUT_REASON, "route_meta": meta}

    t1 = time.perf_counter()
    memory_context = recall_for_prompt(user_input, student_id)
    meta["recall_ms"] = (time.perf_counter() - t1) * 1000.0

    # ── LLM classification with rich few-shot CoT examples ─────────────────
    llm = get_chat_model(temperature=0)
    t2 = time.perf_counter()
    response = llm.invoke(build_v1_messages(user_input, student_id, chat_history, memory_context)).content
    meta["tier2_ms"] = (time.perf_counter() - t2) * 1000.0
    meta["llm_calls"] = 1

    route, reason, confidence, error = parse_v1_lenient(response)
    route, reason = apply_confidence_gating(route, reason, confidence, user_text)
    meta.update(tier=2, decided_by="tier2", error=error,
                confidence=_finite_or_none(confidence), llm_confidence=_finite_or_none(confidence))
    print(f"Router selected {route} path (confidence={confidence:.2f}).")
    return {"route": route, "route_reason": reason, "route_meta": meta}


def router_node(state: AgentState):
    """
    Decide whether the request should go through the diagnosis-and-planning path
    or directly to tutoring with retrieval.
    """
    print("\n--- [Router Agent] Executing ---")
    from src.agents.router_v2 import route_message  # router_v2 imports this module

    return route_message(state["user_input"], state["student_id"], state.get("chat_history", []))
