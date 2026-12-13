"""Offline tests for src/pathing/graph_adapter.py: a failed Neo4j query (``Neo4jConnection.query``
returns None) must raise and must not be cached; empty results are a valid graph. No Neo4j."""
from __future__ import annotations

import pytest

from src.pathing.graph_adapter import GraphAdapter, GraphQueryError

NODES = [{"id": "a", "name": "A", "desc": ""}, {"id": "b", "name": "B", "desc": ""}]
EDGES = [{"source_id": "a", "target_id": "b"}]


class FakeConn:
    """``query`` answers the node query, then the edge query, from the given results (None = failure)."""

    def __init__(self, nodes, edges):
        self.nodes, self.edges, self.calls = nodes, edges, 0

    def query(self, query, parameters=None, db=None):
        self.calls += 1
        return self.edges if "IS_PREREQUISITE_FOR" in query else self.nodes


@pytest.fixture(autouse=True)
def empty_cache():
    GraphAdapter.invalidate_cache()
    yield
    GraphAdapter.invalidate_cache()


@pytest.mark.parametrize("nodes,edges,what", [(None, EDGES, "node query"), (NODES, None, "edge query")])
@pytest.mark.parametrize("student_id", [None, "student_1"])
def test_failed_query_raises_and_is_not_cached(nodes, edges, what, student_id):
    with pytest.raises(GraphQueryError, match=what):
        GraphAdapter(FakeConn(nodes, edges)).get_networkx_graph(student_id)
    assert student_id not in GraphAdapter._graph_cache
    # the next call (Neo4j back up) queries again instead of serving a cached empty graph
    conn = FakeConn(NODES, EDGES)
    G = GraphAdapter(conn).get_networkx_graph(student_id)
    assert conn.calls == 2 and list(G.edges) == [("a", "b")]


def test_successful_graph_is_built_and_cached():
    conn = FakeConn(NODES, EDGES)
    G = GraphAdapter(conn).get_networkx_graph()
    assert sorted(G.nodes) == ["a", "b"] and list(G.edges) == [("a", "b")] and G.nodes["a"]["name"] == "A"
    again = GraphAdapter(conn).get_networkx_graph()
    assert conn.calls == 2 and list(again.edges) == [("a", "b")]      # second call served from cache


def test_empty_results_are_a_valid_graph_not_an_error():
    G = GraphAdapter(FakeConn([], [])).get_networkx_graph("new_student")
    assert G.number_of_nodes() == 0 and G.number_of_edges() == 0
