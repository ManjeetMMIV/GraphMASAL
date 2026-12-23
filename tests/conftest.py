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


@pytest.fixture(autouse=True, scope="session")
def _no_langsmith_tracing():
    """Never upload traces from tests. ``src.agents.workflow`` loads ``.env`` with override=True, so
    the LANGCHAIN_TRACING_V2 env var cannot be relied on; LangSmith's process-wide switch wins."""
    from langsmith.run_trees import configure

    configure(enabled=False)
    yield
