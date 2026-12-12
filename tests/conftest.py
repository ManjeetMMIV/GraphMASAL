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
