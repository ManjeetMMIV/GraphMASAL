import time
import networkx as nx
from src.graph.db import Neo4jConnection


class GraphQueryError(RuntimeError):
    """A Neo4j query for the concept graph failed (``Neo4jConnection.query`` returned None)."""


class GraphAdapter:
    _graph_cache = {}  # Class-level cache: {student_id: (timestamp, nx.DiGraph)}
    CACHE_TTL = 300    # Cache valid for 5 minutes

    def __init__(self, conn: Neo4jConnection):
        self.conn = conn

    @classmethod
    def invalidate_cache(cls, student_id: str = None):
        """Invalidate the cached graph for a specific student, or all if None."""
        if student_id and student_id in cls._graph_cache:
            del cls._graph_cache[student_id]
        elif not student_id:
            cls._graph_cache.clear()

    def get_networkx_graph(self, student_id: str = None) -> nx.DiGraph:
        """
        Retrieves Concepts and IS_PREREQUISITE_FOR relationships
        from Neo4j. If student_id is provided, only retrieves concepts
        extracted by that student.

        Raises ``GraphQueryError`` if either query fails. ``Neo4jConnection.query`` reports a
        failure by returning None, which must not become an empty graph, and nothing is cached
        on failure. An empty result list (no concepts, or no edges) is a valid, cached graph.
        """
        # 1. Check cache first
        if student_id in self._graph_cache:
            cached_time, cached_graph = self._graph_cache[student_id]
            if time.time() - cached_time < self.CACHE_TTL:
                return cached_graph.copy()

        G = nx.DiGraph()

        # 2. Fetch concept nodes
        if student_id:
            query_nodes = """
            MATCH (s:Student {id: $student_id})-[:HAS_EXTRACTED]->(c:Concept)
            RETURN c.id AS id, c.name AS name, c.description AS desc, c.source_document AS doc
            """
            params = {"student_id": student_id}
        else:
            query_nodes = ("MATCH (c:Concept) RETURN c.id AS id, c.name AS name, c.description AS desc, "
                           "c.source_document AS doc")
            params = {}
            
        nodes = self.conn.query(query_nodes, params)
        if nodes is None:
            raise GraphQueryError(f"Concept node query failed for student {student_id!r} "
                                  f"(Neo4jConnection.query returned None); not building an empty graph")

        # Track valid IDs for this student to filter edges later
        valid_ids = set()
        for record in nodes:
            # source_document: the upload the concept was extracted from (per-chat document scope).
            G.add_node(record["id"], name=record["name"], description=record["desc"],
                       source_document=record.get("doc"))
            valid_ids.add(record["id"])

        # 2. Fetch all prerequisite edges
        query_edges = """
        MATCH (source:Concept)-[:IS_PREREQUISITE_FOR]->(target:Concept)
        RETURN source.id AS source_id, target.id AS target_id
        """
        edges = self.conn.query(query_edges)
        if edges is None:
            raise GraphQueryError(f"IS_PREREQUISITE_FOR edge query failed for student {student_id!r} "
                                  f"(Neo4jConnection.query returned None); not building a 0-edge graph")

        for record in edges:
            # Only add edges where both endpoints are in our subset (if filtering)
            if not student_id or (record["source_id"] in valid_ids and record["target_id"] in valid_ids):
                G.add_edge(record["source_id"], record["target_id"])

        print(f"Built NetworkX graph for student {student_id} with {G.number_of_nodes()} concepts and {G.number_of_edges()} prerequisites.")
        
        # Save to cache
        self._graph_cache[student_id] = (time.time(), G)
        return G.copy()

if __name__ == "__main__":
    import os
    from dotenv import load_dotenv
    
    load_dotenv()
    uri = os.getenv("NEO4J_URI")
    user = os.getenv("NEO4J_USERNAME")
    pwd = os.getenv("NEO4J_PASSWORD")

    if uri and user and pwd:
        conn = Neo4jConnection(uri, user, pwd)
        adapter = GraphAdapter(conn)
        
        G = adapter.get_networkx_graph()
        
        # Quick validation
        print("\nGraph Nodes:")
        print(list(G.nodes()))
        print("\nGraph Edges:")
        print(list(G.edges()))
        
        conn.close()
