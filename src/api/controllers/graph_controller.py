from typing import List, Optional

from fastapi import HTTPException
from pydantic import BaseModel

from src.api.dependencies import get_neo4j_connection

class SelectPlanRequest(BaseModel):
    student_id: str
    session_id: str
    plan_id: str
    concept_sequence: list[str]
    # The concepts the student marked "I already know this" (ids). The Tutor never teaches them as a next
    # concept; they are not mastery evidence. None (older clients) leaves the chat's stored marks unchanged.
    known_concept_ids: Optional[list[str]] = None

class ComputePathRequest(BaseModel):
    student_id: Optional[str] = None
    source_ids: list
    sink_ids: list
    # The uploads the chat uses (None = all): concepts from other uploads are left out of the plan.
    document_ids: Optional[List[str]] = None


def restrict_to_documents(nx_graph, document_ids, *, keep=()):
    """The student's concept graph without concepts extracted from uploads outside ``document_ids``.

    ``None`` leaves the graph unchanged. Concepts with no source document and the ids in ``keep``
    (an active plan the student already chose) always stay. Mutates and returns ``nx_graph``
    (``GraphAdapter`` hands out copies)."""
    if document_ids is None:
        return nx_graph
    allowed, keep = set(document_ids), set(keep)
    drop = [n for n, d in nx_graph.nodes(data=True)
            if n not in keep and d.get("source_document") is not None and d["source_document"] not in allowed]
    nx_graph.remove_nodes_from(drop)
    return nx_graph

def _concept_display_name(nodes: list, concept_id: str) -> str:
    """Display name of ``concept_id`` from the roadmap nodes, else the id itself.

    The previous expression gated the lookup on a non-empty mastery map, so a student with no mastery
    yet saw "Now focusing on: 'N/A'" instead of the first concept of the plan.
    """
    return next((n["name"] for n in nodes if n.get("id") == concept_id and n.get("name")), concept_id)


def get_roadmap_logic(student_id: str, session_id: str = ""):
    if not session_id:
        return {"paths": []}
        
    try:
        from src.storage.qa_store import get_db as _qa_get_db
        session_doc = _qa_get_db()["sessions"].find_one({"session_id": session_id})
        if not session_doc:
            return {"paths": []}
            
        active_plan = session_doc.get("active_plan", [])
        if not active_plan:
            return {"paths": []}
            
        conn = get_neo4j_connection()
        if not conn:
            return {"paths": [{"index": 1, "node_ids": active_plan, "names": active_plan}]}
            
        try:
            from src.pathing.graph_adapter import GraphAdapter
            adapter = GraphAdapter(conn)
            nx_graph = adapter.get_networkx_graph(student_id=student_id)
            names = [nx_graph.nodes[n].get("name", n) if n in nx_graph else n for n in active_plan]
            return {"paths": [{"index": 1, "node_ids": active_plan, "names": names}]}
        finally:
            conn.close()
            
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

def list_concepts_logic(student_id: str, document_ids: Optional[List[str]] = None):
    conn = get_neo4j_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Neo4j credentials are missing.")
    try:
        rows = conn.query(
            """
            MATCH (s:Student {id: $student_id})-[:HAS_EXTRACTED]->(c:Concept)
            WHERE $document_ids IS NULL OR c.source_document IS NULL OR c.source_document IN $document_ids
            RETURN c.id AS id, c.name AS name, c.description AS desc 
            ORDER BY c.name
            """,
            {"student_id": student_id, "document_ids": document_ids}
        )
        concepts = [{"id": r["id"], "name": r["name"], "desc": r.get("desc", "")}
                    for r in (rows or [])]
        return {"concepts": concepts}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()

def compute_path_logic(req: ComputePathRequest):
    conn = get_neo4j_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Neo4j credentials are missing.")
    try:
        from src.pathing.graph_adapter import GraphAdapter
        from src.pathing.msms import MSMSOptimizer

        adapter = GraphAdapter(conn)
        nx_graph = restrict_to_documents(adapter.get_networkx_graph(student_id=req.student_id), req.document_ids)

        if nx_graph.number_of_nodes() == 0:
            return {"path": [], "path_names": [], "message": f"No concept graph found for student {req.student_id}. Please upload and extract concepts first."}

        all_nodes = list(nx_graph.nodes())

        valid_sources = [nid for nid in req.source_ids if nid in all_nodes]
        valid_sinks   = [nid for nid in req.sink_ids   if nid in all_nodes]
        explicit_sources = set(valid_sources)

        implicit_sources = [n for n in all_nodes if nx_graph.in_degree(n) == 0]
        for n in implicit_sources:
            if n not in valid_sources:
                valid_sources.append(n)

        if not valid_sinks:
            valid_sinks = [n for n in all_nodes if nx_graph.out_degree(n) == 0]

        valid_sinks = [s for s in valid_sinks if s not in explicit_sources]

        if not valid_sinks:
            return {"path": [], "path_names": [], "message": "Nothing left to learn — all target concepts are already marked as known."}

        mastery = {nid: 1.0 for nid in explicit_sources}

        optimizer = MSMSOptimizer(nx_graph, valid_sources, valid_sinks, mastery)
        paths = optimizer.greedy_set_cover()

        flat_path: list[str] = []
        seen: set[str] = set()
        for path in paths:
            for node in path:
                if node not in seen and node not in explicit_sources:
                    flat_path.append(node)
                    seen.add(node)

        path_names = [nx_graph.nodes[nid].get("name", nid) for nid in flat_path]

        return {
            "path": flat_path,
            "path_names": path_names,
            "total_concepts": len(flat_path),
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()

def select_plan_logic(req: SelectPlanRequest):
    from src.storage.qa_store import get_db
    from src.agents.known_concepts import clean_known_ids
    db = get_db()
    update = {"active_plan": req.concept_sequence, "plan_id": req.plan_id}
    if req.known_concept_ids is not None:
        update["known_concepts"] = clean_known_ids(req.known_concept_ids)
    db["sessions"].update_one({"session_id": req.session_id}, {"$set": update})
    return {"status": "ok", "plan_id": req.plan_id, "concept_count": len(req.concept_sequence),
            "known_count": len(update.get("known_concepts", []))}

def _progress_note(score) -> str:
    """`` (69% so far, mastered at 80%)`` for a started concept; empty before the first correct check."""
    if not score:
        return ""
    return f" ({round(score * 100)}% so far, mastered at 80%)"


def get_knowledge_graph_logic(student_id: str, session_id: str = ""):
    conn = get_neo4j_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Neo4j credentials are missing.")
    try:
        from src.pathing.graph_adapter import GraphAdapter
        adapter = GraphAdapter(conn)
        nx_graph = adapter.get_networkx_graph(student_id=student_id)

        mastery_rows = conn.query(
            """
            MATCH (s:Student {id: $sid})-[r:HAS_MASTERY_OF]->(c:Concept)
            RETURN c.id AS id, coalesce(r.score, 0.0) AS score
            """,
            {"sid": student_id}
        )
        mastery_map = {row["id"]: row["score"] for row in (mastery_rows or [])}

        session_doc = None
        if session_id:
            try:
                from src.storage.qa_store import get_db as _qa_get_db
                session_doc = _qa_get_db()["sessions"].find_one({"session_id": session_id})
            except Exception:
                pass
        # Only the uploads this chat uses (its active plan always stays visible).
        restrict_to_documents(nx_graph, (session_doc or {}).get("document_ids"),
                              keep=(session_doc or {}).get("active_plan") or [])

        nodes = [
            {
                "id": n,
                "name": nx_graph.nodes[n].get("name", n),
                "desc": nx_graph.nodes[n].get("description", ""),
                "mastery": mastery_map.get(n, 0.0),
            }
            for n in nx_graph.nodes()
        ]
        edges = [
            {"source": u, "target": v}
            for u, v in nx_graph.edges()
        ]

        active_plan = (session_doc or {}).get("active_plan", [])

        current_concept = None
        mastered_in_plan = []
        upcoming_in_plan = []
        for cid in active_plan:
            score = mastery_map.get(cid, 0.0)
            if score >= 0.8:
                mastered_in_plan.append(cid)
            elif current_concept is None:
                current_concept = cid
            else:
                upcoming_in_plan.append(cid)

        current_mastery = mastery_map.get(current_concept, 0.0) if current_concept else None
        justification = {
            "mastered_count": len(mastered_in_plan),
            "mastered_concepts": mastered_in_plan,
            "current_concept": current_concept,
            "current_mastery": current_mastery,
            "upcoming_count": len(upcoming_in_plan),
            "reason": (
                f"{len(mastered_in_plan)} concept(s) already mastered and skipped. "
                f"Now focusing on: '{_concept_display_name(nodes, current_concept)}'"
                f"{_progress_note(current_mastery)}."
                if current_concept else
                "All concepts in the learning plan have been mastered! 🎉"
            )
        }

        return {
            "nodes": nodes,
            "edges": edges,
            "active_plan": active_plan,
            "current_concept": current_concept,
            "justification": justification,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()


def get_videos_logic(student_id: str, session_id: str = ""):
    """Build the video library: one entry per concept in the active plan,
    enriched with mastery status and YouTube search links."""
    import urllib.parse

    conn = get_neo4j_connection()
    if not conn:
        raise HTTPException(status_code=500, detail="Neo4j credentials are missing.")
    try:
        from src.pathing.graph_adapter import GraphAdapter
        from src.storage.qa_store import get_db as _qa_get_db

        # 1. Load active plan
        active_plan: list[str] = []
        if session_id:
            session_doc = _qa_get_db()["sessions"].find_one({"session_id": session_id})
            if session_doc:
                active_plan = session_doc.get("active_plan", [])

        # 2. Load concept graph to get names/descriptions
        adapter = GraphAdapter(conn)
        nx_graph = adapter.get_networkx_graph(student_id=student_id)

        # 3. Load mastery scores
        mastery_rows = conn.query(
            """
            MATCH (s:Student {id: $sid})-[r:HAS_MASTERY_OF]->(c:Concept)
            RETURN c.id AS id, coalesce(r.score, 0.0) AS score
            """,
            {"sid": student_id},
        )
        mastery_map = {row["id"]: row["score"] for row in (mastery_rows or [])}

        # 4. Build topic list
        # If no active plan, fall back to all nodes in topological order
        if not active_plan:
            try:
                import networkx as nx
                ordered = list(nx.topological_sort(nx_graph))
            except Exception:
                ordered = list(nx_graph.nodes())
            active_plan = ordered

        current_found = False
        topics = []
        for idx, concept_id in enumerate(active_plan):
            if concept_id in nx_graph:
                node_data = nx_graph.nodes[concept_id]
                name = node_data.get("name", concept_id)
                desc = node_data.get("description", "")
            else:
                name = concept_id
                desc = ""

            score = mastery_map.get(concept_id, 0.0)
            mastery_pct = int(round(score * 100))

            if score >= 0.8:
                status = "mastered"
            elif not current_found:
                status = "current"
                current_found = True
            else:
                status = "upcoming"

            # Generate YouTube search links
            search_query = urllib.parse.quote_plus(name)
            videos = [
                {
                    "label": f"{name} – Explained",
                    "url": f"https://www.youtube.com/results?search_query={search_query}+explained",
                },
                {
                    "label": f"{name} – Tutorial",
                    "url": f"https://www.youtube.com/results?search_query={search_query}+tutorial",
                },
                {
                    "label": f"{name} – Lecture",
                    "url": f"https://www.youtube.com/results?search_query={search_query}+lecture",
                },
            ]

            topics.append({
                "id": concept_id,
                "step": idx + 1,
                "name": name,
                "desc": desc,
                "status": status,
                "mastery_pct": mastery_pct,
                "videos": videos,
            })

        return {"topics": topics}

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        conn.close()
