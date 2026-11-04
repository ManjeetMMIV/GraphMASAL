from fastapi import HTTPException
from pydantic import BaseModel
from src.api.dependencies import get_neo4j_connection

class AddStudentRequest(BaseModel):
    student_id: str

def list_teacher_students_logic(teacher_id: str):
    from src.storage.qa_store import get_teacher_students
    students = get_teacher_students(teacher_id)
    return {"students": students}

def add_student_to_teacher_logic(teacher_id: str, req: AddStudentRequest):
    from src.storage.qa_store import add_teacher_student
    add_teacher_student(teacher_id, req.student_id)
    return {"status": "ok", "student_id": req.student_id}

def remove_student_from_teacher_logic(teacher_id: str, student_id: str):
    from src.storage.qa_store import remove_teacher_student
    remove_teacher_student(teacher_id, student_id)
    return {"status": "ok", "student_id": student_id}

def get_student_progress_logic(student_id: str):
    try:
        from src.storage.qa_store import get_db as _qa_get_db
        db = _qa_get_db()
        
        sessions = list(db.sessions.find({"student_id": student_id}, {"_id": 0}).sort("updated_at", -1))
        recent_turns = list(db.qa_sessions.find({"student_id": student_id}, {"_id": 0}).sort("timestamp", -1).limit(10))
        doubt_turns = list(db.qa_sessions.find({"student_id": student_id, "misconception": 1}, {"_id": 0}).sort("timestamp", -1))
        
        conn = get_neo4j_connection()
        strong_topics = []
        weak_topics = []
        unstarted_topics = []
        concept_names = {}
        
        if conn:
            try:
                all_concepts_records = conn.query("MATCH (c:Concept) RETURN c.id AS id, c.name AS name")
                for r in (all_concepts_records or []):
                    concept_names[r["id"]] = r["name"]

                rows = conn.query(
                    """
                    OPTIONAL MATCH (s:Student {id: $sid})
                    OPTIONAL MATCH (s)-[r:HAS_MASTERY_OF]->(c:Concept)
                    OPTIONAL MATCH (s)-[:HAS_EXTRACTED]->(c2:Concept)
                    WITH s, [x IN (collect(DISTINCT c) + collect(DISTINCT c2)) WHERE x IS NOT NULL] AS extracted_or_mastered
                    MATCH (all_c:Concept)
                    WITH s, extracted_or_mastered, collect(DISTINCT all_c) AS global_concepts
                    WITH s, CASE WHEN size(extracted_or_mastered) > 0 THEN extracted_or_mastered ELSE global_concepts END AS target_concepts
                    UNWIND target_concepts AS concept
                    OPTIONAL MATCH (s)-[r:HAS_MASTERY_OF]->(concept)
                    RETURN concept.id AS id, concept.name AS name, concept.description AS desc,
                           coalesce(r.score, 0.0) AS mastery
                    ORDER BY concept.name
                    """,
                    {"sid": student_id}
                )
                
                for row in (rows or []):
                    concept_data = {
                        "id": row["id"],
                        "name": row["name"],
                        "desc": row.get("desc", ""),
                        "mastery": row["mastery"],
                        "mastery_pct": round(row["mastery"] * 100)
                    }
                    if row["mastery"] >= 0.8:
                        strong_topics.append(concept_data)
                    elif row["mastery"] > 0.0:
                        weak_topics.append(concept_data)
                    else:
                        unstarted_topics.append(concept_data)
            finally:
                conn.close()

        for s in sessions:
            s["active_plan_names"] = [concept_names.get(cid, cid) for cid in s.get("active_plan", [])]
            
        return {
            "student_id": student_id,
            "sessions": sessions,
            "recent_activity": recent_turns,
            "doubts": doubt_turns,
            "mastery_profile": {
                "strong_topics": strong_topics,
                "weak_topics": weak_topics,
                "unstarted_topics": unstarted_topics
            }
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def get_class_analytics_logic(teacher_id: str):
    try:
        from src.storage.qa_store import get_teacher_students
        from src.storage.qa_store import get_db as _qa_get_db

        student_ids = get_teacher_students(teacher_id)
        if not student_ids:
            return {
                "teacher_id": teacher_id,
                "total_students": 0,
                "class_avg_mastery": 0,
                "total_doubts": 0,
                "at_risk_count": 0,
                "students": [],
                "concept_analytics": [],
                "recent_class_doubts": []
            }

        db = _qa_get_db()
        conn = get_neo4j_connection()
        
        concepts_map = {}
        student_mastery = {sid: {} for sid in student_ids}

        if conn:
            try:
                all_concepts_records = conn.query("MATCH (c:Concept) RETURN c.id AS id, c.name AS name, c.domain AS domain")
                for r in (all_concepts_records or []):
                    concepts_map[r["id"]] = {
                        "name": r["name"],
                        "domain": r.get("domain", "General")
                    }

                rows = conn.query(
                    """
                    MATCH (s:Student)
                    WHERE s.id IN $sids
                    OPTIONAL MATCH (s)-[r:HAS_MASTERY_OF]->(c:Concept)
                    RETURN s.id AS sid, c.id AS cid, coalesce(r.score, 0.0) AS score
                    """,
                    {"sids": student_ids}
                )
                for row in (rows or []):
                    sid = row["sid"]
                    cid = row["cid"]
                    score = row["score"]
                    if sid in student_mastery and cid:
                        student_mastery[sid][cid] = score
            finally:
                conn.close()

        doubt_counts = {}
        for d in db.qa_sessions.find({"student_id": {"$in": student_ids}, "misconception": 1}, {"student_id": 1}):
            sid = d.get("student_id")
            doubt_counts[sid] = doubt_counts.get(sid, 0) + 1

        session_counts = {}
        for s in db.sessions.find({"student_id": {"$in": student_ids}}, {"student_id": 1}):
            sid = s.get("student_id")
            session_counts[sid] = session_counts.get(sid, 0) + 1

        recent_class_doubts = list(db.qa_sessions.find(
            {"student_id": {"$in": student_ids}, "misconception": 1},
            {"_id": 0}
        ).sort("timestamp", -1).limit(10))

        total_class_concepts = len(concepts_map)
        students_summary = []
        class_mastery_sum = 0.0
        at_risk_count = 0

        for sid in student_ids:
            m_dict = student_mastery.get(sid, {})
            strong_cnt = sum(1 for s in m_dict.values() if s >= 0.8)
            weak_cnt = sum(1 for s in m_dict.values() if 0.0 < s < 0.8)
            unstarted_cnt = total_class_concepts - (strong_cnt + weak_cnt) if total_class_concepts > 0 else 0
            
            if total_class_concepts > 0:
                student_avg = sum(m_dict.values()) / total_class_concepts
            elif m_dict:
                student_avg = sum(m_dict.values()) / len(m_dict)
            else:
                student_avg = 0.0
                
            student_avg_pct = round(student_avg * 100)
            class_mastery_sum += student_avg_pct
            
            d_cnt = doubt_counts.get(sid, 0)
            s_cnt = session_counts.get(sid, 0)

            if student_avg_pct < 40 or d_cnt >= 3:
                status = "Needs Attention"
                status_color = "red"
                at_risk_count += 1
            elif student_avg_pct >= 75:
                status = "Excelling"
                status_color = "emerald"
            else:
                status = "On Track"
                status_color = "amber"

            students_summary.append({
                "student_id": sid,
                "mastery_rate": student_avg_pct,
                "strong_count": strong_cnt,
                "weak_count": weak_cnt,
                "unstarted_count": unstarted_cnt,
                "doubts_count": d_cnt,
                "sessions_count": s_cnt,
                "status": status,
                "status_color": status_color
            })

        students_summary.sort(key=lambda s: s["mastery_rate"])

        concept_analytics = []
        for cid, cinfo in concepts_map.items():
            scores = [student_mastery.get(sid, {}).get(cid, 0.0) for sid in student_ids]
            avg_score = sum(scores) / len(scores) if scores else 0.0
            struggling = sum(1 for sc in scores if sc < 0.5)
            mastered = sum(1 for sc in scores if sc >= 0.8)

            concept_analytics.append({
                "concept_id": cid,
                "name": cinfo["name"],
                "domain": cinfo["domain"],
                "avg_mastery": round(avg_score * 100),
                "struggling_students": struggling,
                "mastered_students": mastered
            })

        concept_analytics.sort(key=lambda c: c["avg_mastery"])

        class_avg_mastery = round(class_mastery_sum / len(student_ids)) if student_ids else 0
        total_doubts = sum(doubt_counts.values())

        return {
            "teacher_id": teacher_id,
            "total_students": len(student_ids),
            "class_avg_mastery": class_avg_mastery,
            "total_doubts": total_doubts,
            "at_risk_count": at_risk_count,
            "students": students_summary,
            "concept_analytics": concept_analytics[:20],
            "recent_class_doubts": recent_class_doubts
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
