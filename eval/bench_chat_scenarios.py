"""
Plan-chat scenario bench: multi-turn conversations inside a learning plan built on an uploaded PDF,
old plan-chat path vs the new one, scored per turn with deterministic checks.

Why: live 2026-12-25 (student s01, a QC10th-PDF plan on "Quantum Bits") the Tutor taught the built-in
"TCP Connection Management" concept after the student typed "ok next", never received a PDF excerpt
(ledger R8), and a CRAG v1 rewrite dropped the Quick Check. ``eval/datasets/chat_scenarios_v1.jsonl``
holds that conversation (S1, the student's messages verbatim from ``qa_sessions``) and five scripted ones.

Arms (the src (v2) pipeline through ``src.api.streaming.TurnStreamer``, router ``hybrid_v2``, arm order
rotating per scenario, each arm with its own LLM disk-cache namespace):

* ``plan_v1``: ``GRAPHMASAL_PLAN_CHAT_POLICY=v1``, ``crag_v1``, gate ``off``, video links ``off``: the live
  behaviour before the fix (the code defaults on 2026-12-25).
* ``plan_v2``: plan-chat policy ``v2``, ``crag_v2``, gate ``v2``, video links ``on``: the policies the live
  server is switched to.

Setup per (scenario, arm): a fresh throwaway student ``eval_chat_<run_id>_<sid>_<arm>`` linked to the plan's
PDF (``HAS_UPLOADED``, the identical-re-upload path), the fixed plan below as ``active_plan`` and the chat's
document scope computed exactly as the API does (``document_scope.scope_for``). The chat history grows from
each turn's final message, as the chat page sends it. Afterwards every throwaway student is deleted with its
memories, mastery and upload links (a count checks nothing is left; leftovers raise) and the PDF's chunk
count must be unchanged. MongoDB is not touched.

Per-turn checks ($0, automated; raw records in ``samples.jsonl``):
  * ``off_plan``: the reply's headings or its Quick Check name a catalog concept outside the plan;
  * ``drift``: they name a concept other than the turn's current plan concept or the next one (the current
    one is the first plan concept below the mastery threshold, read before the turn);
  * ``quick_check``: the final reply has a Quick Check;
  * excerpts handed to the Tutor (``chunk_ids``) and whether every one comes from the chat's materials;
    retrieved concepts outside the materials;
  * meta-language in the final reply, the CRAG outcome, the off-material flag (S3 turn 2 expects it:
    ``expect_off_material``), mastery after a graded check, TTFT and total latency, tokens and billed cost.
No paired test: six scenarios are a regression check, not an estimate.

Usage:
    uv run python -m eval.bench_chat_scenarios --smoke-test --seed 42     # S1 only, 8 turns
    uv run python -m eval.bench_chat_scenarios --seed 42
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable, Mapping, MutableMapping, Sequence

from eval.bench_router import arm_order
from eval.config import ARTIFACTS_DIR, CACHE_DIR, REPO_ROOT, SMOKE_TEST_MAX_SAMPLES, add_common_args, make_run_config, \
    set_global_seed
from eval.logger import percentile

DATASET = REPO_ROOT / "eval" / "datasets" / "chat_scenarios_v1.jsonl"
ARMS = ("plan_v1", "plan_v2")
ARM_POLICIES = {
    "plan_v1": {"GRAPHMASAL_PLAN_CHAT_POLICY": "v1", "GRAPHMASAL_CRAG_POLICY": "crag_v1",
                "GRAPHMASAL_RETRIEVAL_GATE": "off", "GRAPHMASAL_CONCEPT_VIDEO_LINKS": "off"},
    "plan_v2": {"GRAPHMASAL_PLAN_CHAT_POLICY": "v2", "GRAPHMASAL_CRAG_POLICY": "crag_v2",
                "GRAPHMASAL_RETRIEVAL_GATE": "v2", "GRAPHMASAL_CONCEPT_VIDEO_LINKS": "on"},
}
STUDENT_PREFIX = "eval_chat_"
# The live chat's PDF (the student's copy of the QC10th book) and the first five concepts of its live plan.
DEFAULT_DOCUMENT = "pdf-qc10th-quantum-computing-1-a7010b2cf36c"
PLAN_SLUGS = ("quantum-bits", "quantum-computation", "quantum-circuits", "quantum-algorithms", "quantum-measurement")
GROUNDING_NOTE_TEXT = "go beyond your course notes"

Q_LINK_UPLOAD = """
MATCH (s:Student {id: $sid}), (d:PDFDocument {id: $doc})
MERGE (s)-[:HAS_UPLOADED]->(d)
"""
Q_DOCUMENT_STATE = """
MATCH (d:PDFDocument {id: $doc})
OPTIONAL MATCH (d)-[:HAS_CHUNK]->(c:PDFChunk)
RETURN count(c) AS chunks, count(c.embedding) AS embedded
"""
Q_PLAN_ROWS = """
UNWIND $ids AS cid
MATCH (c:Concept {id: cid})
RETURN c.id AS id, c.name AS name, c.source_document AS source_document, c.domain AS domain
"""
Q_MASTERY = """
MATCH (:Student {id: $sid})-[r:HAS_MASTERY_OF]->(c:Concept)
WHERE c.id IN $ids
RETURN c.id AS id, r.score AS score
"""
Q_CHUNK_DOCS = "MATCH (c:PDFChunk) WHERE c.id IN $ids RETURN c.id AS id, c.document_id AS document_id"
Q_CONCEPT_MATERIALS = """
MATCH (c:Concept) WHERE c.id IN $ids
RETURN c.id AS id, c.source_document AS source_document, c.domain AS domain
"""
Q_DELETE_STUDENT = """
MATCH (s:Student {id: $sid})
OPTIONAL MATCH (s)-[:REMEMBERS]->(m:Memory)
DETACH DELETE m, s
"""
Q_COUNT_LEFTOVERS = """
OPTIONAL MATCH (s:Student) WHERE s.id IN $ids
OPTIONAL MATCH (s)-[:REMEMBERS]->(m:Memory)
RETURN count(DISTINCT s) AS students, count(DISTINCT m) AS memories
"""


# --------------------------------------------------------------------------- #
# Scenarios and arms (pure)
# --------------------------------------------------------------------------- #

def load_scenarios(path: str | Path = DATASET) -> list[dict[str, Any]]:
    """The scenarios, validated: unique ids, at least one turn, every turn a non-empty user message."""
    out, seen = [], set()
    for n, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        sc = json.loads(line)
        sid = sc.get("sid")
        if not sid or sid in seen:
            raise ValueError(f"line {n}: missing or duplicate sid {sid!r}")
        turns = sc.get("turns")
        if not turns or any(not isinstance(t.get("user"), str) or not t["user"].strip() for t in turns):
            raise ValueError(f"line {n} ({sid}): every turn needs a non-empty 'user' message")
        seen.add(sid)
        out.append(sc)
    return out


def select_scenarios(scenarios: Sequence[dict], *, smoke: bool, max_samples: int | None, n_arms: int) -> list[dict]:
    """Whole scenarios only. ``--smoke-test``: as many leading scenarios as fit in ``SMOKE_TEST_MAX_SAMPLES``
    turns over all arms (at least the first one, S1); ``--max-samples`` caps the scenario count."""
    picked = list(scenarios)
    if max_samples is not None:
        picked = picked[:max_samples]
    if smoke:
        kept, turns = [], 0
        for sc in picked:
            cost = len(sc["turns"]) * n_arms
            if kept and turns + cost > SMOKE_TEST_MAX_SAMPLES:
                break
            kept.append(sc)
            turns += cost
        picked = kept
    return picked


def apply_arm_policy(arm: str, environ: MutableMapping[str, str] = os.environ) -> dict[str, str]:
    policy = ARM_POLICIES[arm]
    environ.update(policy)
    return dict(policy)


def student_id_for(run_id: str, sid: str, arm: str) -> str:
    return f"{STUDENT_PREFIX}{run_id}_{sid}_{arm}"


def cache_namespace(arm: str) -> str:
    return f"llm_chat_{arm}"


def canonical_sha256(scenarios: Sequence[Mapping[str, Any]]) -> str:
    lines = sorted(json.dumps(s, sort_keys=True, ensure_ascii=False) for s in scenarios)
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# Scoring (pure)
# --------------------------------------------------------------------------- #

def concept_mentions(text: str | None, catalog_names: Iterable[str]) -> dict[str, list[str]]:
    """Catalog concept names the reply teaches (its ``##``-``####`` headings) and names in its Quick Check."""
    from src.agents.concepts import normalize_concept_key
    from src.agents.known_concepts import _names_in, quick_check_text, taught_concepts

    names = [n for n in dict.fromkeys(catalog_names) if n]
    by_key = {normalize_concept_key(n): n for n in names}
    headings = [by_key[k] for k in (normalize_concept_key(h) for h in taught_concepts(text)) if k in by_key]
    check = "-" + normalize_concept_key(quick_check_text(text)) + "-"
    return {"headings": list(dict.fromkeys(headings)), "quick_check": _names_in(check, names)}


def current_and_next(plan: Sequence[tuple[str, str]], mastery: Mapping[str, float], threshold: float) -> list[str]:
    """Names of the first plan concept below ``threshold`` and the one after it."""
    open_ = [name for cid, name in plan if float(mastery.get(cid) or 0.0) < threshold]
    return open_[:2]


def crag_outcome(crag: Mapping[str, Any] | None) -> str:
    if not crag:
        return "not_logged"
    if crag.get("skipped"):
        return "skipped"
    if crag.get("error"):
        return "error"
    if crag.get("corrected"):
        return "rewrite"
    if crag.get("note_added"):
        return "label"
    return "keep" if crag.get("checked") else "not_checked"


def score_turn(rec: Mapping[str, Any], *, plan_names: Sequence[str], allowed_names: Sequence[str],
               catalog_names: Iterable[str], materials: Mapping[str, Sequence[str]],
               chunk_docs: Mapping[str, str | None], concept_materials: Mapping[str, Mapping[str, Any]],
               expect_off_material: bool = False) -> dict[str, Any]:
    """Deterministic per-turn checks (see the module docstring)."""
    from src.agents.answer_hygiene import find_meta_language, has_quick_check

    text = rec.get("final_text") or ""
    trace = rec.get("retrieval") or {}
    mentions = concept_mentions(text, catalog_names)
    named = list(dict.fromkeys([*mentions["headings"], *mentions["quick_check"]]))
    plan_set, allowed = set(plan_names), set(allowed_names)
    docs, domains = set(materials.get("documents") or ()), set(materials.get("domains") or ())
    chunk_ids = [c for c in (trace.get("chunk_ids") or []) if c]
    concept_ids = [c for c in (trace.get("concept_ids") or []) if c]

    def in_materials(cid: str) -> bool:
        m = concept_materials.get(cid) or {}
        return (m.get("source_document") in docs) or (m.get("domain") in domains)

    flagged = bool(trace.get("off_material")) and GROUNDING_NOTE_TEXT in text
    grade = (rec.get("turn_meta") or {}).get("check_grade") or {}
    return {
        "named_concepts": named,
        "off_plan": [n for n in named if n not in plan_set],
        "drift": [n for n in named if n not in allowed],
        "quick_check": has_quick_check(text),
        "n_chunks": len(chunk_ids),
        "chunks_outside_materials": [c for c in chunk_ids if chunk_docs.get(c) not in docs],
        "concepts_outside_materials": [c for c in concept_ids if not in_materials(c)],
        "meta_language": find_meta_language(text),
        "crag": crag_outcome(rec.get("crag")),
        "off_material_flagged": flagged,
        "expect_off_material": expect_off_material,
        "off_material_ok": flagged if expect_off_material else None,
        "graded": bool(grade.get("ran")), "recorded": bool(grade.get("recorded")),
        "mastery_after": grade.get("mastery_after"),
        "query_source": trace.get("query_source"),
    }


def _rate(flags: Sequence[bool]) -> dict[str, Any]:
    n = len(flags)
    k = sum(1 for f in flags if f)
    return {"n": n, "n_true": k, "rate": round(k / n, 4) if n else None}


def summarize_arm(rows: Sequence[tuple[Mapping[str, Any], Mapping[str, Any]]]) -> dict[str, Any]:
    """Counts over one arm's turns (``rows`` = (record, scored) pairs)."""
    recs = [r for r, _ in rows]
    scored = [s for r, s in rows if not r.get("error")]
    uncached = [r for r in recs if not r.get("error") and not r.get("cache_hits")]
    costs = [r.get("cost_usd") for r in recs if isinstance(r.get("cost_usd"), (int, float))]
    crag: dict[str, int] = defaultdict(int)
    for s in scored:
        crag[s["crag"]] += 1
    expected = [s for s in scored if s["expect_off_material"]]
    return {
        "n_turns": len(recs), "n_errors": sum(1 for r in recs if r.get("error")),
        "off_plan_turns": _rate([bool(s["off_plan"]) for s in scored]),
        "drift_turns": _rate([bool(s["drift"]) for s in scored]),
        "quick_check": _rate([s["quick_check"] for s in scored]),
        "turns_with_excerpts": _rate([s["n_chunks"] > 0 for s in scored]),
        "mean_chunks": round(sum(s["n_chunks"] for s in scored) / len(scored), 3) if scored else None,
        "turns_with_chunks_outside_materials": _rate([bool(s["chunks_outside_materials"]) for s in scored]),
        "turns_with_concepts_outside_materials": _rate([bool(s["concepts_outside_materials"]) for s in scored]),
        "meta_language_leak": _rate([bool(s["meta_language"]) for s in scored]),
        "crag": dict(sorted(crag.items())),
        "off_material_expected_and_flagged": _rate([s["off_material_flagged"] for s in expected]),
        "off_material_flagged_unexpectedly": _rate([s["off_material_flagged"] for s in scored
                                                    if not s["expect_off_material"]]),
        "checks_recorded": sum(1 for s in scored if s["recorded"]),
        "ttft_ms_p50_uncached": percentile([r["ttft_ms"] for r in uncached if r.get("ttft_ms") is not None], 50),
        "total_ms_p50_uncached": percentile([r["total_ms"] for r in uncached if r.get("total_ms") is not None], 50),
        "n_uncached_turns": len(uncached),
        "cost_usd": round(sum(costs), 8) if costs else None,
        "pipeline_warnings": sum(len(r.get("pipeline_warnings") or []) for r in recs),
        "mastery_write_errors": sum(len(r.get("mastery_write_errors") or []) for r in recs),
    }


# --------------------------------------------------------------------------- #
# Live run
# --------------------------------------------------------------------------- #

async def run_turn(graph, state: dict) -> dict[str, Any]:
    """One turn through the SSE streamer, as the chat page receives it."""
    from src.api.streaming import TurnStreamer

    streamer = TurnStreamer(graph, state)
    final_text, draft = None, []
    async for ev in streamer.events():
        if ev["event"] == "token":
            draft.append(json.loads(ev["data"])["delta"])
        elif ev["event"] == "message":
            final_text = json.loads(ev["data"]).get("content")
        elif ev["event"] == "error":
            data = json.loads(ev["data"])
            raise RuntimeError(f"{data.get('type')}: {data.get('detail')}")
    meta = streamer.turn_meta or {}
    return {"final_text": final_text, "draft_text": "".join(draft), "turn_meta": meta,
            "retrieval": meta.get("retrieval"), "crag": streamer.result.get("crag") or meta.get("crag"),
            "retrieved_context": streamer.result.get("retrieved_context") or "",
            "ttft_ms": streamer.ttft_ms, "final_message_ms": streamer.final_message_ms,
            "total_ms": streamer.total_ms, "route": meta.get("route"),
            "pipeline_warnings": meta.get("pipeline_warnings") or [],
            "mastery_write_errors": meta.get("mastery_write_errors") or []}


def cleanup(conn, ids: Sequence[str]) -> dict[str, int]:
    """Delete the throwaway students (memories, mastery and upload links go with them); verify none is left."""
    bad = [s for s in ids if not s.startswith(STUDENT_PREFIX)]
    if bad:
        raise ValueError(f"refusing to delete non-throwaway students: {bad}")
    for sid in ids:
        if conn.query(Q_DELETE_STUDENT, {"sid": sid}) is None:
            raise RuntimeError(f"delete of {sid!r} failed")
    rows = conn.query(Q_COUNT_LEFTOVERS, {"ids": list(ids)})
    left = {"students": int(rows[0]["students"]), "memories": int(rows[0]["memories"])} if rows else None
    if left is None or left["students"] or left["memories"]:
        raise RuntimeError(f"cleanup left {left} for {list(ids)}")
    return left


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    add_common_args(p)
    p.add_argument("--dataset", type=Path, default=DATASET)
    p.add_argument("--document", default=DEFAULT_DOCUMENT, help="the uploaded PDF the plan is built on")
    p.add_argument("--arms", nargs="+", choices=ARMS, default=list(ARMS))
    p.add_argument("--router-policy", default="hybrid_v2")
    p.add_argument("--artifacts-root", type=Path, default=ARTIFACTS_DIR)
    p.add_argument("--cache-root", type=Path, default=CACHE_DIR)
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    all_scenarios = load_scenarios(args.dataset)

    from dotenv import load_dotenv

    load_dotenv(REPO_ROOT / ".env", override=True)
    os.environ["GRAPHMASAL_ROUTER_POLICY"] = args.router_policy
    set_global_seed(args.seed)
    arms = [a for a in ARMS if a in args.arms]
    scenarios = select_scenarios(all_scenarios, smoke=args.smoke_test, max_samples=args.max_samples, n_arms=len(arms))
    plan_ids = [f"{args.document}::{slug}" for slug in PLAN_SLUGS]
    cfg = make_run_config("chat_scenarios", args, arms=arms, arm_policies={a: ARM_POLICIES[a] for a in arms},
                          document=args.document, plan=plan_ids, router_policy=args.router_policy)

    from langchain_core.globals import set_llm_cache

    from eval.cache import LangChainDiskCache
    from eval.logger import RunLogger
    from src.agents import concepts, tools as v2_tools
    from src.agents.workflow import build_graph, initial_state
    from src.mastery import MASTERY_THRESHOLD
    from src.retrieval import document_scope
    from src.retrieval.tutor_retrieval import load_tau_gate

    tau_gate = load_tau_gate() if "plan_v2" in arms else None  # fails loud before anything runs
    conn = v2_tools.get_connection()
    if conn.driver is None:
        print("Neo4j is not reachable; the scenario bench needs it.", file=sys.stderr)
        return 2
    doc_before = dict((conn.query(Q_DOCUMENT_STATE, {"doc": args.document}) or [{}])[0])
    plan_rows = {r["id"]: dict(r) for r in conn.query(Q_PLAN_ROWS, {"ids": plan_ids}) or []}
    missing = [cid for cid in plan_ids if cid not in plan_rows]
    if not doc_before.get("chunks") or missing:
        print(f"Document {args.document!r} has {doc_before.get('chunks')} chunks; missing plan concepts: {missing}. "
              "Refusing to run.", file=sys.stderr)
        return 2
    plan = [(cid, plan_rows[cid]["name"]) for cid in plan_ids]
    plan_names = [n for _, n in plan]
    catalog_names = [c.name for c in concepts.get_active_catalog()]

    graph = build_graph()
    students = {(sc["sid"], arm): student_id_for(cfg.run_id, sc["sid"], arm) for sc in scenarios for arm in arms}
    caches = {arm: LangChainDiskCache(root=args.cache_root, enabled=cfg.use_cache, namespace=cache_namespace(arm))
              for arm in arms}
    logger = RunLogger(cfg, root=args.artifacts_root, extra_config={
        "dataset": {"file": str(args.dataset), "canonical_sha256": canonical_sha256(all_scenarios),
                    "file_sha256": hashlib.sha256(args.dataset.read_bytes()).hexdigest(),
                    "n_scenarios": len(all_scenarios)},
        "scenarios_run": [sc["sid"] for sc in scenarios], "arms": arms,
        "arm_policies": {a: ARM_POLICIES[a] for a in arms}, "router_policy": args.router_policy,
        "tau_gate": tau_gate, "document": args.document, "document_state_before": doc_before,
        "plan": [{"id": cid, "name": name} for cid, name in plan],
        "throwaway_student_prefix": f"{STUDENT_PREFIX}{cfg.run_id}_", "n_throwaway_students": len(students),
        "cache_namespaces": {arm: cache_namespace(arm) for arm in arms},
        "interleaving": "arm order rotates by one position per scenario",
        "note": "tau_gate was calibrated on the seeded domains only; on uploaded PDFs it is used out of calibration",
    })

    for sid in students.values():
        if conn.query("MERGE (s:Student {id: $sid}) SET s.name = $sid", {"sid": sid}) is None or \
                conn.query(Q_LINK_UPLOAD, {"sid": sid, "doc": args.document}) is None:
            raise RuntimeError(f"could not create throwaway student {sid!r}")
    rows_by_arm: dict[str, list[tuple[dict, dict]]] = defaultdict(list)
    cleanup_result = doc_after = None
    try:
        from src.retrieval.search import _get_sentence_transformer

        _get_sentence_transformer("all-MiniLM-L6-v2")  # load MiniLM outside the timed turns
        for k, sc in enumerate(scenarios):
            for arm in arm_order(arms, k):
                apply_arm_policy(arm)
                set_llm_cache(caches[arm])
                stu = students[(sc["sid"], arm)]
                excluded, visible = document_scope.scope_for(conn, stu, None, [])
                materials = {"documents": sorted({args.document, *visible}), "domains": []}
                history: list[dict] = []
                for t, turn in enumerate(sc["turns"]):
                    mastery = {r["id"]: r["score"] for r in conn.query(Q_MASTERY, {"sid": stu, "ids": plan_ids}) or []}
                    allowed = current_and_next(plan, mastery, MASTERY_THRESHOLD)
                    with logger.sample(f"{arm}:{sc['sid']}:{t}", arm=arm, scenario=sc["sid"], turn=t,
                                       input=turn["user"], student_id=stu, policy=ARM_POLICIES[arm],
                                       expected={"current_and_next": allowed,
                                                 "off_material": bool(turn.get("expect_off_material"))},
                                       mastery_before=mastery) as rec:
                        state = initial_state(turn["user"], stu, history, active_plan=plan_ids,
                                              excluded_document_ids=excluded, material_document_ids=visible)
                        out = asyncio.run(run_turn(graph, state))
                        rec.update(out)
                        rec["output"] = out["final_text"]
                        trace = out.get("retrieval") or {}
                        rec["retrieved_ids"] = [*(trace.get("concept_ids") or []), *(trace.get("chunk_ids") or [])]
                        rec["scores"] = {"gate_score": trace.get("gate_score"), "tau_gate": trace.get("tau_gate")}
                    history += [{"role": "user", "content": turn["user"]},
                                {"role": "assistant", "content": rec.get("final_text") or ""}]
                    rows_by_arm[arm].append((dict(rec), {"expect_off_material": bool(turn.get("expect_off_material")),
                                                          "allowed": allowed}))
                print(f"  {sc['sid']} {arm}: {len(sc['turns'])} turns")
    finally:
        set_llm_cache(None)
        cleanup_result = cleanup(conn, list(students.values()))
        doc_after = dict((conn.query(Q_DOCUMENT_STATE, {"doc": args.document}) or [{}])[0])

    # Materials of the retrieved chunks and concepts (one read each), then the per-turn scores.
    all_chunks = sorted({c for rows in rows_by_arm.values() for r, _ in rows
                         for c in ((r.get("retrieval") or {}).get("chunk_ids") or [])})
    all_concepts = sorted({c for rows in rows_by_arm.values() for r, _ in rows
                           for c in ((r.get("retrieval") or {}).get("concept_ids") or [])})
    chunk_docs = {r["id"]: r["document_id"] for r in conn.query(Q_CHUNK_DOCS, {"ids": all_chunks}) or []}
    concept_materials = {r["id"]: dict(r) for r in conn.query(Q_CONCEPT_MATERIALS, {"ids": all_concepts}) or []}
    scored_by_arm: dict[str, list[tuple[dict, dict]]] = {}
    with open(logger.dir / "turn_scores.jsonl", "w", encoding="utf-8") as fh:
        for arm, rows in rows_by_arm.items():
            scored_by_arm[arm] = []
            for rec, info in rows:
                materials = {"documents": sorted({args.document, *[d for d in (rec.get("retrieval") or {})
                                                                   .get("materials", {}).get("documents", [])]}),
                             "domains": []}
                s = score_turn(rec, plan_names=plan_names, allowed_names=info["allowed"], catalog_names=catalog_names,
                               materials=materials, chunk_docs=chunk_docs, concept_materials=concept_materials,
                               expect_off_material=info["expect_off_material"])
                fh.write(json.dumps({"sample_id": rec["sample_id"], "arm": arm, **s}, ensure_ascii=False) + "\n")
                scored_by_arm[arm].append((rec, s))

    doc_unchanged = doc_after == doc_before
    metrics = {"n_scenarios": len(scenarios), "arms": {arm: summarize_arm(scored_by_arm[arm]) for arm in arms},
               "cleanup_leftovers": cleanup_result, "n_throwaway_students_deleted": len(students),
               "document_state_after": doc_after, "document_unchanged": doc_unchanged}
    summary = logger.finalize(metrics, cache_stats={arm: caches[arm].stats for arm in arms},
                              notes="smoke test: not a benchmark result" if cfg.smoke_test else None)
    print(f"Artifacts: {logger.dir}")
    for arm in arms:
        m = metrics["arms"][arm]
        print(f"{arm}: turns={m['n_turns']} errors={m['n_errors']} off_plan={m['off_plan_turns']['n_true']} "
              f"drift={m['drift_turns']['n_true']} quick_check={m['quick_check']['n_true']}/{m['quick_check']['n']} "
              f"excerpt_turns={m['turns_with_excerpts']['n_true']} mean_chunks={m['mean_chunks']} "
              f"chunks_outside={m['turns_with_chunks_outside_materials']['n_true']} "
              f"concepts_outside={m['turns_with_concepts_outside_materials']['n_true']} "
              f"meta_leak={m['meta_language_leak']['n_true']} crag={m['crag']} "
              f"off_material_flagged={m['off_material_expected_and_flagged']} "
              f"ttft_p50={m['ttft_ms_p50_uncached']} total_p50={m['total_ms_p50_uncached']} cost=${m['cost_usd']}")
    print(f"Throwaway students removed: {len(students)} (leftovers {cleanup_result}); document unchanged: {doc_unchanged}")
    if not doc_unchanged:
        print(f"WARNING: document state changed: {doc_before} -> {doc_after}", file=sys.stderr)
        return 1
    return 0 if summary["n_errors"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
