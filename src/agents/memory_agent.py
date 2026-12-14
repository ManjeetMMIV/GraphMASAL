"""Long-term memory nodes (Phase 4).

v1 read long-term memory at the start of the Router, so every turn waited for that Neo4j round
trip before routing began, and wrote memory at the end of the Tutor, so the answer waited for the
write. Both now run as their own graph nodes:

* ``MemoryRecall`` runs in parallel with the Router (and the Diagnoser/Planner), and the Tutor
  waits for both branches.
* ``MemoryWriter`` runs after the Tutor, once the final answer has been streamed. The memory
  content is exactly what v1's Tutor stored.

Errors are not swallowed here. A failure raises and the API reports it as an ``error`` event; note
that the frozen db layer (``StudentManager``) still swallows some Neo4j errors itself
(KNOWN_DATA_ISSUES S4).
"""
from __future__ import annotations

from src.agents.state import AgentState
from src.agents.tools import recall_memory_tool, store_memory_tool


def memory_recall_node(state: AgentState):
    """Recall the student's relevant long-term memories (the call v1's Router made)."""
    print("\n--- [Memory Recall] Executing ---")
    memory_context = recall_memory_tool.invoke({
        "query": state["user_input"],
        "student_id": state["student_id"],
    })
    return {"long_term_memory": memory_context}


def memory_record(state: AgentState) -> dict:
    """The ``store_memory_tool`` arguments v1's Tutor used for this turn."""
    route = state.get("route", "retrieve")
    memory_topics = state.get("affected_concepts", []) or [route]
    return {
        "student_id": state["student_id"],
        "memory_type": route,
        "content": (
            f"User said: {state['user_input']} | "
            f"Route: {route} | "
            f"Tutor taught: {state.get('final_response', '')[:300]}"
        ),
        "topics": ", ".join(memory_topics),
        "importance": 0.8 if state.get("misconception_detected", False) else 0.5,
    }


def memory_writer_node(state: AgentState):
    """Store this turn as a long-term memory, after the answer is complete."""
    print("\n--- [Memory Writer] Executing ---")
    store_memory_tool.invoke(memory_record(state))
    return {}
