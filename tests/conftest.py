"""
Pytest configuration.

The legacy ``test_*.py`` files below are runnable evaluation scripts, not pytest tests:
they define no ``test_`` functions, and importing them pulls in Neo4j/LLM-bound modules.
They are excluded from collection and still run directly with ``python tests/<file>``.

Tests marked ``live`` hit the real Neo4j/OpenAI services configured in ``.env``. They
are skipped unless ``GRAPHMASAL_LIVE=1``.
"""
import os

import pytest

# A TestClient used as a context manager runs the app's start-up; never let it write to the real
# MongoDB (the interrupted-ingestion recovery in src.api.server). Tests that want it turn it on.
os.environ.setdefault("GRAPHMASAL_STARTUP_RECOVERY", "off")

collect_ignore = [
    "test_pathsim.py",
    "test_scenario.py",
    "test_router_metrics.py",
    "test_ragas_eval.py",
]


def pytest_collection_modifyitems(config, items):
    if os.getenv("GRAPHMASAL_LIVE") == "1":
        return
    skip_live = pytest.mark.skip(reason="live test: set GRAPHMASAL_LIVE=1 to run against real services")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip_live)


@pytest.fixture(autouse=True)
def _plan_chat_retrieval_follows_the_tests_retrieval_fake(monkeypatch):
    """Plan chats (GRAPHMASAL_PLAN_CHAT_POLICY=v2) retrieve through ``retrieve_for_plan_chat_live``, which
    would run the real ``HybridRetriever`` (MiniLM, Neo4j). Unit tests never do: by default it is served by
    the test's own ``tutor_agent.hybrid_retrieval_tool`` fake (its context text and the concept and chunk
    ids it records), so the existing Tutor tests keep their retrieval on the v2 path. Tests of the plan-chat
    retrieval itself call ``retrieve_for_plan_chat`` with injected fakes, or patch this function again."""
    import src.agents.tutor_agent as tutor_mod
    from src.retrieval import tutor_retrieval

    def adapter(conn, query, student_id, *, plan, anchor, enforce_gate):
        with tutor_retrieval.collect_retrieval_trace() as trace:
            context = tutor_mod.hybrid_retrieval_tool.invoke({"query": query, "student_id": student_id})
        return tutor_retrieval.PlanTutorRetrieval(
            context=context or "", passed=True, gate_score=None, tau_gate=None, domain=None,
            concept_ids=list(trace["concept_ids"]), chunk_ids=list(trace["chunk_ids"]),
            anchor_concept_id=anchor.id if anchor is not None else None)

    monkeypatch.setattr(tutor_retrieval, "retrieve_for_plan_chat_live", adapter)
    yield


@pytest.fixture(autouse=True, scope="session")
def _no_langsmith_tracing():
    """Never upload traces from tests. ``src.agents.workflow`` loads ``.env`` with override=True, so
    the LANGCHAIN_TRACING_V2 env var cannot be relied on; LangSmith's process-wide switch wins."""
    from langsmith.run_trees import configure

    configure(enabled=False)
    yield
