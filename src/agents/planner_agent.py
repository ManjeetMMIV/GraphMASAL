import logging

from src.agents.state import AgentState
from src.agents.tools import _managed_connection, generate_paths_tool


def _warning(error: str) -> dict:
    return {"stage": "planner", "error": error}


def planner_node(state: AgentState):
    """
    The Planner Agent — two modes:
    1. Misconception remediation: recalculate MSMS path when a misconception is detected.
    2. Active plan progression: when the student has a selected plan, return the
       next concept(s) to teach as learning_paths so the Tutor follows the plan.
    """
    print("\n--- [Planner Agent] Executing ---")

    active_plan = state.get("active_plan", [])
    misconception = state.get("misconception_detected", False)
    pace = state.get("learning_pace", "normal")

    # Mode 1: Misconception remediation (original behavior)
    if misconception:
        affected = state.get("affected_concepts", [])
        print(f"Misconception detected on {affected}. Re-calculating MSMS paths...")
        warnings = []
        try:
            path_result = generate_paths_tool.invoke({"student_id": state["student_id"]})
            paths_list = [p for p in path_result.split("\n") if p.strip()]
        except Exception as e:
            logging.warning(f"Planner: generate_paths_tool failed: {e}")
            paths_list = []
            # Phase 4: the turn still continues without a remediation path, but the failure is
            # surfaced to the client and the turn log instead of only the server log.
            warnings.append(_warning(f"generate_paths_tool failed: {type(e).__name__}: {e}"))
        # Slow pace: teach all remediation concepts; Fast: only the directly failing one
        if pace == "slow" and paths_list:
            pass  # use all paths
        elif pace == "fast" and affected:
            paths_list = [affected[0]] if affected else paths_list[:1]
        print(f"Planner generated {len(paths_list)} remediation paths.")
        return {"learning_paths": paths_list, "pipeline_warnings": warnings}

    # Mode 2: Active plan — resolve concept IDs -> names for the Tutor
    if active_plan:
        warnings = []
        try:
            # Phase 4: the shared pooled connection instead of a new driver per turn.
            with _managed_connection() as _conn:
                # Fetch names and mastery scores for all concepts in the plan
                rows = _conn.query(
                    """
                UNWIND $ids AS cid 
                MATCH (c:Concept {id: cid}) 
                OPTIONAL MATCH (s:Student {id: $sid})-[r:HAS_MASTERY_OF]->(c)
                RETURN c.id AS id, c.name AS name, coalesce(r.score, 0.0) AS score
                """,
                    {"ids": active_plan, "sid": state["student_id"]},
                )
            if rows is None:
                # Neo4jConnection.query returns None when the query raised (the frozen db layer
                # only prints the error). The plan is then treated as fully unmastered, as in v1.
                warnings.append(_warning("active-plan mastery lookup failed (query returned None); "
                                         "plan treated as unmastered"))
            
            # Filter out concepts that are already mastered (score >= 0.8)
            unmastered_ids = []
            id_to_name = {}
            for r in (rows or []):
                id_to_name[r["id"]] = r["name"]
                
            for cid in active_plan:
                # Find the row for this concept to check its score (default 0.0 if not found)
                row = next((r for r in (rows or []) if r["id"] == cid), None)
                score = row["score"] if row else 0.0
                if score < 0.8:
                    unmastered_ids.append(cid)
            
            if not unmastered_ids:
                print("Planner: All concepts in the active plan are mastered!")
                return {"learning_paths": ["The student has mastered the entire active plan! Congratulations!"],
                        "pipeline_warnings": warnings}

            # Pace controls how many concepts are queued at once:
            # Slow  -> 3 concepts (smaller chunks, less overwhelming)
            # Normal -> 10 concepts (default)
            # Fast  -> 5 concepts but starts from the most advanced unmastered
            if pace == "slow":
                next_ids = unmastered_ids[:3]
            elif pace == "fast":
                # Give 5 concepts starting from the very next one (don't skip ahead!)
                next_ids = unmastered_ids[:5]
            else:
                next_ids = unmastered_ids[:10]

            plan_names = [id_to_name.get(cid, cid) for cid in next_ids]
            print(f"Planner ({pace} pace) active_plan -> next unmastered: {plan_names}")
            return {"learning_paths": plan_names, "pipeline_warnings": warnings}
        except Exception as e:
            logging.warning(f"Planner: failed to resolve and filter concept names: {e}")
            return {"learning_paths": active_plan[:10],
                    "pipeline_warnings": warnings + [_warning(
                        f"active-plan lookup failed: {type(e).__name__}: {e}; raw plan ids used")]}

    print("Planner: no misconception and no active plan — nothing to do.")
    return {"learning_paths": []}
