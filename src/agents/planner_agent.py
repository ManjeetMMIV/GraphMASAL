import logging

from src.agents.state import AgentState
from src.agents.tools import _managed_connection, generate_paths_tool


def _warning(error: str) -> dict:
    return {"stage": "planner", "error": error}


def _plan_progress(student_id: str, active_plan: list, extra_ids, warnings: list) -> tuple[list, dict]:
    """(unmastered plan ids in plan order, id -> name for the plan and ``extra_ids``).

    A concept is unmastered below 0.8. When the query fails the plan is treated as fully unmastered
    (as in v1) and a warning is appended; any other exception propagates to the caller.
    """
    ids = list(dict.fromkeys([*active_plan, *extra_ids]))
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
            {"ids": ids if extra_ids else active_plan, "sid": student_id},
        )
    if rows is None:
        # Neo4jConnection.query returns None when the query raised (the frozen db layer
        # only prints the error). The plan is then treated as fully unmastered, as in v1.
        warnings.append(_warning("active-plan mastery lookup failed (query returned None); "
                                 "plan treated as unmastered"))
    id_to_name = {r["id"]: r["name"] for r in (rows or [])}
    unmastered_ids = []
    for cid in active_plan:
        # Find the row for this concept to check its score (default 0.0 if not found)
        row = next((r for r in (rows or []) if r["id"] == cid), None)
        score = row["score"] if row else 0.0
        if score < 0.8:
            unmastered_ids.append(cid)
    return unmastered_ids, id_to_name


def _pace_slice(unmastered_ids: list, pace: str) -> list:
    """Pace controls how many concepts are queued at once:
    Slow -> 3 (smaller chunks, less overwhelming), Normal -> 10 (default),
    Fast -> 5, starting from the very next one (don't skip ahead!)."""
    if pace == "slow":
        return unmastered_ids[:3]
    if pace == "fast":
        return unmastered_ids[:5]
    return unmastered_ids[:10]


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

    # Mode 1a: misconception inside an active plan (live bug 2026-12-24): the whole-graph MSMS roadmap
    # below spans every subject ("The Central Dogma...", "Relational Model...") and pulled the Tutor off the
    # plan. With a plan, remediation is the affected concept(s) first, then the plan's next unmastered ones.
    if misconception and active_plan:
        affected = [c for c in state.get("affected_concepts", []) if isinstance(c, str)]
        warnings = []
        try:
            unmastered_ids, id_to_name = _plan_progress(state["student_id"], active_plan, affected, warnings)
        except Exception as e:
            logging.warning(f"Planner: failed to resolve the plan for remediation: {e}")
            warnings.append(_warning(f"active-plan lookup failed: {type(e).__name__}: {e}; raw ids used"))
            unmastered_ids, id_to_name = list(active_plan), {}
        next_ids = _pace_slice(unmastered_ids, pace)
        ordered = list(dict.fromkeys([*affected, *next_ids]))
        paths_list = [id_to_name.get(cid, cid) for cid in ordered]
        print(f"Planner: misconception on {affected} inside the active plan -> {paths_list}")
        return {"learning_paths": paths_list, "pipeline_warnings": warnings}

    # Mode 1: Misconception remediation (original behavior; no active plan)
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
            unmastered_ids, id_to_name = _plan_progress(state["student_id"], active_plan, (), warnings)

            if not unmastered_ids:
                print("Planner: All concepts in the active plan are mastered!")
                return {"learning_paths": ["The student has mastered the entire active plan! Congratulations!"],
                        "pipeline_warnings": warnings}

            next_ids = _pace_slice(unmastered_ids, pace)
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
