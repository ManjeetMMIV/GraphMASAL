"""
Stable, hand-written interface over the frozen v1 snapshot.

Every function delegates to unmodified v1 code in ``baseline_v1.*``; nothing here
changes v1 behaviour, prompts or parameters. A future v2 can expose the same
functions so eval scripts can swap implementations for ablations.

Heavy imports (LangGraph, sentence-transformers, Neo4j) are deferred to call time,
so ``import baseline_v1.api`` is cheap.

Side effects are the same as in v1 and are listed per function: some v1 nodes write
to Neo4j (mastery, memories) and all LLM-backed functions call OpenAI unless the eval
disk cache (``eval.cache.enable_llm_disk_cache``) has the response.
"""
from __future__ import annotations

from typing import Any, Sequence

# --------------------------------------------------------------------------- #
# Connection / graph
# --------------------------------------------------------------------------- #

def connect():
    """Open a v1 ``Neo4jConnection`` from NEO4J_* env vars (same as v1 ``tools.get_connection``)."""
    from baseline_v1.agents.tools import get_connection

    return get_connection()


def build_graph():
    """Compile the v1 LangGraph: Router -> (Diagnoser) -> Planner -> Tutor."""
    from baseline_v1.agents.workflow import build_graph as _build_graph

    return _build_graph()


def initial_state(
    user_input: str,
    student_id: str,
    chat_history: Sequence[dict] | None = None,
    *,
    active_plan: Sequence[str] | None = None,
    topic: str = "",
    learning_pace: str = "normal",
) -> dict[str, Any]:
    """The initial ``AgentState`` exactly as v1's FastAPI chat controller builds it."""
    return {
        "student_id": student_id,
        "user_input": user_input,
        "chat_history": [dict(m) for m in (chat_history or [])],
        "route": "retrieve",
        "route_reason": "",
        "misconception_detected": False,
        "affected_concepts": [],
        "learning_paths": [],
        "retrieved_context": "",
        "long_term_memory": "",
        "final_response": "",
        "active_plan": list(active_plan or []),
        "topic": topic,
        "learning_pace": learning_pace,
    }


def run_turn(user_input: str, student_id: str, chat_history: Sequence[dict] | None = None, **state_kwargs) -> dict:
    """Run one full v1 turn through the compiled graph (all four agents, all v1 side effects)."""
    return build_graph().invoke(initial_state(user_input, student_id, chat_history, **state_kwargs))


# --------------------------------------------------------------------------- #
# Agents (single nodes)
# --------------------------------------------------------------------------- #

def route(user_input: str, student_id: str, chat_history: Sequence[dict] | None = None) -> dict:
    """v1 Router node. Reads long-term memory from Neo4j; calls the LLM unless the short-definition shortcut fires.

    Returns ``{"route", "route_reason", "long_term_memory"}``.
    """
    from baseline_v1.agents.router_agent import router_node

    return router_node(initial_state(user_input, student_id, chat_history))


def diagnose(user_input: str, student_id: str, chat_history: Sequence[dict] | None = None) -> dict:
    """v1 Diagnoser node. SIDE EFFECT (as in v1): on detection it writes mastery=0.0 to Neo4j.

    Returns ``{"misconception_detected", "affected_concepts"}``.
    """
    from baseline_v1.agents.diagnoser_agent import diagnoser_node

    return diagnoser_node(initial_state(user_input, student_id, chat_history))


def plan(state: dict) -> dict:
    """v1 Planner node (MSMS remediation or active-plan progression). Returns ``{"learning_paths"}``."""
    from baseline_v1.agents.planner_agent import planner_node

    return planner_node(state)


def tutor(state: dict) -> dict:
    """v1 Tutor node. SIDE EFFECTS (as in v1): may update mastery and always stores a memory in Neo4j."""
    from baseline_v1.agents.tutor_agent import tutor_node

    return tutor_node(state)


# --------------------------------------------------------------------------- #
# Retrieval (CH-RAG as implemented in v1)
# --------------------------------------------------------------------------- #

def hybrid_retriever(conn, use_cross_encoder: bool = False):
    """A v1 ``HybridRetriever`` (vector search + structure-aware rerank + 2-hop graph score)."""
    from baseline_v1.retrieval.hybrid import HybridRetriever

    return HybridRetriever(conn, use_cross_encoder=use_cross_encoder)


def retrieve_hybrid(conn, query: str, student_id: str, top_k: int = 3) -> list[dict]:
    """Raw v1 hybrid results (dicts with ``concept_id``, scores, ``graph_neighborhood``)."""
    return hybrid_retriever(conn).retrieve(query, student_id, top_k=top_k)


def retrieve_hybrid_contexts(conn, query: str) -> list[str]:
    """Context strings exactly as the v1 RAGAS ablation built them for the 'hybrid' arm
    (fixed student ``eval_ragas_student``, ``compress_contexts`` with min length 50)."""
    from baseline_v1.legacy_eval import retrieve_hybrid as _legacy_retrieve_hybrid

    return _legacy_retrieve_hybrid(query, hybrid_retriever(conn))


def retrieve_vector_only(conn, query: str) -> list[str]:
    """Context strings from the v1 RAGAS ablation 'vector-only' arm (top-3 concept vector search)."""
    from baseline_v1.legacy_eval import retrieve_vector_only as _legacy_vector_only
    from baseline_v1.retrieval.search import SemanticSearch

    return _legacy_vector_only(query, SemanticSearch(conn))


def generate_answer(question: str, contexts: list[str], llm=None, *, use_crag: bool = False) -> str:
    """The v1 RAGAS-ablation answer generator (same prompt; optional CRAG pass)."""
    from baseline_v1.legacy_eval import generate_answer as _legacy_generate_answer

    if llm is None:
        from baseline_v1.agents.llm import get_chat_model

        llm = get_chat_model(temperature=0)
    return _legacy_generate_answer(question, contexts, llm, use_crag=use_crag)


def app_retrieval_context(query: str, student_id: str) -> str:
    """The retrieval context string the v1 Tutor actually receives (``hybrid_retrieval_tool``:
    hybrid retrieval + LLM compression + top PDF chunk). Opens its own Neo4j connection."""
    from baseline_v1.agents.tools import hybrid_retrieval_tool

    return hybrid_retrieval_tool.invoke({"query": query, "student_id": student_id})


def crag(question: str, answer: str, context: str, *, max_retries: int = 1) -> dict:
    """v1 CRAG verify-then-correct. Returns ``{"answer", "was_corrected", "verification"}``."""
    from baseline_v1.retrieval.crag import verify_and_correct

    return verify_and_correct(question=question, answer=answer, context=context, max_retries=max_retries)


# --------------------------------------------------------------------------- #
# Mastery
# --------------------------------------------------------------------------- #

def ensure_student(conn, student_id: str, name: str | None = None) -> None:
    from baseline_v1.graph.student import StudentManager

    StudentManager(conn).ensure_student(student_id, name)


def update_mastery(conn, student_id: str, concept_id: str, score: float) -> None:
    """v1 mastery write: overwrite ``HAS_MASTERY_OF.score`` (matches concept by id or lower(name))."""
    from baseline_v1.graph.student import StudentManager

    StudentManager(conn).update_mastery(student_id, concept_id, score)


def get_mastery(conn, student_id: str) -> dict[str, float]:
    from baseline_v1.graph.student import StudentManager

    return StudentManager(conn).get_student_mastery(student_id)


# --------------------------------------------------------------------------- #
# Path planning
# --------------------------------------------------------------------------- #

def concept_graph(conn, student_id: str | None = None):
    """v1 Neo4j -> networkx prerequisite DAG (global, or only concepts the student extracted)."""
    from baseline_v1.pathing.graph_adapter import GraphAdapter

    return GraphAdapter(conn).get_networkx_graph(student_id)


def sources_and_sinks(conn, student_id: str, all_concepts: Sequence[str]) -> tuple[list[str], list[str]]:
    """v1 StateModeler split (known >= 0.8, unknown <= 0.5)."""
    from baseline_v1.graph.student import StudentManager
    from baseline_v1.pathing.state import StateModeler

    return StateModeler(StudentManager(conn)).get_sources_and_sinks(student_id, list(all_concepts))


def plan_msms(graph, sources: Sequence[str], sinks: Sequence[str], mastery: dict[str, float],
              lam1: float = 0.5, lam2: float = 0.3, lam3: float = 0.2) -> list[list[str]]:
    """v1 MSMS-CPO: Dijkstra under the v1 cost function + greedy set cover over sinks."""
    from baseline_v1.pathing.msms import MSMSOptimizer

    return MSMSOptimizer(graph, list(sources), list(sinks), mastery, lam1=lam1, lam2=lam2, lam3=lam3).greedy_set_cover()


def plan_bfs(graph, sources: Sequence[str], sinks: Sequence[str]) -> list[list[str]]:
    """v1 BFS baseline from the multi-domain PathSim eval."""
    from baseline_v1.legacy_eval import bfs_shortest_paths

    return bfs_shortest_paths(graph, list(sources), list(sinks))


def student_roadmap(conn, student_id: str) -> dict:
    """v1 ``compute_student_roadmap`` (what the Planner's remediation mode uses)."""
    from baseline_v1.pathing.roadmap import compute_student_roadmap

    return compute_student_roadmap(conn, student_id)
