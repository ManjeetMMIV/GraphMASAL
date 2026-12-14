"""
End-to-end turn latency (Phase 4): the frozen v1 pipeline vs the src (v2) pipeline.

Arms (interleaved per item, rotating order):

* ``pipeline_v1``: ``baseline_v1.api.build_graph()``, iterated with ``stream(stream_mode="updates")``
  as v1's chat controller does. v1 streams no tokens, so its time to first text is the moment the
  Tutor's update arrives.
* ``pipeline_v2``: the src graph through ``src.api.streaming.TurnStreamer``: the SSE path the API
  uses (``astream``, token streaming, parallel memory recall, pooled Neo4j driver, Tier-1 routing).
  Its router policy is ``--router-policy`` (default ``hybrid_v2``, which needs the calibrated
  artifact).

The difference between the arms is the total effect of Phase 4 (routing plus pipeline). The
per-node completion times logged for every turn show where the time goes.

Inputs: router split items as single-turn messages at the normal pace with no active plan.
``--split val`` (default) is for development: val is also where the Tier-1 threshold tau is
calibrated, so on val the share of messages Tier 1 handles alone (and hence the v2 latency) is
in-sample and optimistic (KNOWN_DATA_ISSUES R5). ``--split test`` gives the reportable number: it
must be complete (no ``--smoke-test``/``--max-samples``, both arms), from a clean git tree
(``--allow-dirty`` to override, recorded), and takes its own one-shot lock
``eval/locks/test_split_<sha16>_turn_latency.json`` (``--allow-retest`` to override, recorded), so
it neither consumes nor is blocked by the router-accuracy lock. ``--smoke-test`` runs <= 10 val
items.

Side effects (Neo4j): each arm uses its own throwaway student ``eval_latency_<run_id>_<arm>``,
created up front. The turns write its mastery and memories, exactly as a real chat would. In a
``finally`` block every throwaway student is deleted with its memories (``DETACH DELETE``), and a
count then checks nothing is left; leftovers raise. MongoDB is not touched.

LLM caching: each arm has its own disk-cache namespace (``llm_turn_<arm>``). Latency statistics use
only turns with zero cache hits; a fully cached rerun reports that it has no uncached turns
instead of reporting latencies.

Per-turn JSONL: input, route, tier, ttft_ms, final_message_ms, total_ms, node completion times,
streamed token count, mastery write errors, pipeline warnings, llm_calls, tokens, cost; for v2 also
crag_corrected, replaces_draft, swap_kind (see ``classify_swap``), draft_text and final_text (v1:
final_text only, as it streams no draft).
Phase 5 adds, for v2: ``--crag-policy`` / ``--retrieval-gate`` / ``--concept-video-links`` (recorded in
the config), the
retrieval trace (``retrieved_ids`` = concept then chunk ids, gate score and decision), the retrieved
context and its sha256, ``abstained``, and the CRAG v2 detail (decision, kept/dropped claims, grounding
note). ``--split dev`` = router train+val. Phase 5 policies are refused on ``--split test``: the
Phase 4 test items were read during the Phase 5 audit and are not reused (KNOWN_DATA_ISSUES C1).
Summary: mean/p50/p95 per arm; Wilcoxon signed-rank and paired-bootstrap 95% CIs (B = 10,000,
seed 42) of v2 - v1 for time to first text and total time.

Usage:
    uv run python -m eval.bench_turn_latency --smoke-test --seed 42
    uv run python -m eval.bench_turn_latency --seed 42
    uv run python -m eval.bench_turn_latency --split test --seed 42
    uv run python -m eval.bench_turn_latency --split dev --arms pipeline_v2 --crag-policy crag_v2 --seed 42
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, Sequence

from dotenv import load_dotenv

from eval.bench_rag import LOCKS_DIR, acquire_test_lock
from eval.bench_router import arm_order, select_items
from eval.cache import LangChainDiskCache
from eval.config import ARTIFACTS_DIR, CACHE_DIR, REPO_ROOT, add_common_args, make_run_config, set_global_seed
from eval.logger import RunLogger, percentile
from eval.router_metrics import paired_latency_bootstrap, wilcoxon_paired
from eval.router_splits import load_router_split, router_items

ARMS = ("pipeline_v1", "pipeline_v2")
STUDENT_PREFIX = "eval_latency_"
TIMING_FIELDS = ("ttft_ms", "final_message_ms", "total_ms")
LOCK_SCOPE = "turn_latency"

# How the final message relates to the streamed draft (v2 only; v1 streams no draft):
#   none          no draft was shown, or the final message equals it (no visible swap)
#   crag_rewrite  CRAG corrected the answer, so the final text was regenerated
#   video_suffix  the draft is an exact prefix and the rest is exactly the Tutor's YouTube block
#   grounding_note  (Phase 5, crag_v2) the draft is kept and the fixed GROUNDING_NOTE follows it,
#                 optionally followed by the YouTube block
#   other         any other change (a body rewrite not flagged by CRAG, or another suffix)
SWAP_KINDS = ("none", "video_suffix", "grounding_note", "crag_rewrite", "other")
# The block src.agents.tutor_agent._make_youtube_links appends (a test pins this to the real helper).
_YT_SEARCH = "](https://www.youtube.com/results?search_query="
VIDEO_SUFFIX_RE = re.compile(
    re.escape("\n\n---\n**\U0001F4FA Suggested Videos** *(click to search on YouTube)*\n- [\U0001F3A5 ")
    + r"[^\n]*" + re.escape(" \u2014 Tutorial" + _YT_SEARCH) + r"[^\s)]*"
    + re.escape(")\n- [\U0001F3AC ")
    + r"[^\n]*" + re.escape(" \u2014 Visual Explanation" + _YT_SEARCH) + r"[^\s)]*"
    + re.escape(")")
)


def classify_swap(draft: str | None, final: str | None, crag_corrected: bool | None) -> str | None:
    """Classify the draft-to-final swap of one v2 turn (None when the arm streams no draft)."""
    if draft is None:
        return None
    if not draft or final is None or final == draft:
        return "none"
    if crag_corrected:
        return "crag_rewrite"
    if final.startswith(draft) and VIDEO_SUFFIX_RE.fullmatch(final[len(draft):]):
        return "video_suffix"
    from src.agents.answer_hygiene import GROUNDING_NOTE

    rest = final[len(draft):] if final.startswith(draft) else None
    if rest is not None and rest.startswith(GROUNDING_NOTE):
        tail = rest[len(GROUNDING_NOTE):]
        if not tail or VIDEO_SUFFIX_RE.fullmatch(tail):
            return "grounding_note"
    return "other"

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


def student_id_for(run_id: str, arm: str) -> str:
    return f"{STUDENT_PREFIX}{run_id}_{arm}"


def cache_namespace(arm: str) -> str:
    return f"llm_turn_{arm}"


# --------------------------------------------------------------------------- #
# Throwaway students (errors propagate: the frozen Neo4jConnection.query would swallow them)
# --------------------------------------------------------------------------- #

def create_students(driver, ids: Sequence[str]) -> None:
    def _tx(tx):
        for sid in ids:
            tx.run("MERGE (s:Student {id: $sid}) SET s.name = $sid", sid=sid).consume()
    with driver.session() as session:
        session.execute_write(_tx)


def delete_students(driver, ids: Sequence[str]) -> None:
    def _tx(tx):
        for sid in ids:
            tx.run(Q_DELETE_STUDENT, sid=sid).consume()
    with driver.session() as session:
        session.execute_write(_tx)


def count_leftovers(driver, ids: Sequence[str]) -> dict[str, int]:
    def _tx(tx):
        rec = tx.run(Q_COUNT_LEFTOVERS, ids=list(ids)).single()
        return {"students": int(rec["students"]), "memories": int(rec["memories"])}
    with driver.session() as session:
        return session.execute_read(_tx)


def cleanup(driver, ids: Sequence[str]) -> dict[str, int]:
    """Delete the throwaway students and verify nothing is left (raises otherwise)."""
    if any(not sid.startswith(STUDENT_PREFIX) for sid in ids):
        raise ValueError(f"refusing to delete non-throwaway students: {[s for s in ids if not s.startswith(STUDENT_PREFIX)]}")
    delete_students(driver, ids)
    left = count_leftovers(driver, ids)
    if left["students"] or left["memories"]:
        raise RuntimeError(f"cleanup left {left} for {list(ids)}")
    return left


# --------------------------------------------------------------------------- #
# One turn per arm
# --------------------------------------------------------------------------- #

def run_v1_turn(graph, state: dict, clock=time.perf_counter) -> dict[str, Any]:
    t0 = clock()
    node_done: dict[str, float] = {}
    final_ms = None
    result: dict[str, Any] = {}
    for event in graph.stream(state, stream_mode="updates"):
        for node, payload in (event or {}).items():
            node_done[node] = (clock() - t0) * 1000.0
            payload = payload if isinstance(payload, dict) else {}
            result.update(payload)
            if payload.get("final_response") and final_ms is None:
                final_ms = node_done[node]
    total = (clock() - t0) * 1000.0
    return {"ttft_ms": final_ms, "final_message_ms": final_ms, "total_ms": total, "node_done_ms": node_done,
            "route": result.get("route"), "tier": None, "streamed_tokens": 0,
            "final_chars": len(result.get("final_response") or ""),
            "crag_corrected": None, "replaces_draft": None,  # the frozen v1 graph does not expose its CRAG state
            "swap_kind": None, "draft_text": None, "final_text": result.get("final_response"),
            "mastery_write_errors": [], "pipeline_warnings": []}


async def run_v2_turn(graph, state: dict, clock=time.perf_counter) -> dict[str, Any]:
    from src.api.streaming import TurnStreamer

    streamer = TurnStreamer(graph, state, clock=clock)
    node_done: dict[str, float] = {}
    crag_corrected = replaces_draft = final_text = None
    draft: list[str] = []
    async for ev in streamer.events():
        if ev["event"] == "token":
            draft.append(json.loads(ev["data"])["delta"])
        elif ev["event"] == "node_update":
            node_done[json.loads(ev["data"])["node"]] = (clock() - streamer.t_start) * 1000.0
        elif ev["event"] == "message":
            data = json.loads(ev["data"])
            crag_corrected, replaces_draft = bool(data.get("crag_corrected")), bool(data.get("replaces_draft"))
            final_text = data.get("content")
        elif ev["event"] == "error":
            data = json.loads(ev["data"])
            raise RuntimeError(f"{data.get('type')}: {data.get('detail')}")
    meta = streamer.turn_meta or {}
    return {**phase5_fields(streamer.result, meta, final_text, "".join(draft)),
            "ttft_ms": streamer.ttft_ms, "final_message_ms": streamer.final_message_ms,
            "total_ms": streamer.total_ms, "node_done_ms": node_done,
            "route": meta.get("route"), "tier": (meta.get("route_meta") or {}).get("tier"),
            "decided_by": (meta.get("route_meta") or {}).get("decided_by"),
            "streamed_tokens": streamer.streamed_tokens,
            "final_chars": len(streamer.result.get("final_response") or ""),
            "crag_corrected": crag_corrected, "replaces_draft": replaces_draft,
            "swap_kind": classify_swap("".join(draft), final_text, crag_corrected),
            "draft_text": "".join(draft), "final_text": final_text,
            "mastery_write_errors": meta.get("mastery_write_errors") or [],
            "pipeline_warnings": meta.get("pipeline_warnings") or []}


def phase5_fields(result: dict, meta: dict, final_text: str | None, draft: str) -> dict[str, Any]:
    """Phase 5 per-turn logging (CLAUDE.md rule 2): what was retrieved and what CRAG decided."""
    from src.agents.answer_hygiene import find_meta_language, has_quick_check

    trace = meta.get("retrieval") or {}
    # The full CRAG trace (verifier output, quoted claims) comes from the server-side state; the
    # client's turn_meta.crag is a structured summary (src.api.streaming.client_crag_view).
    crag_meta = result.get("crag") or meta.get("crag") or {}
    context = result.get("retrieved_context") or ""
    return {
        "retrieved_ids": [*(trace.get("concept_ids") or []), *(trace.get("chunk_ids") or [])],
        "retrieval": trace or None,
        "scores": {"gate_score": trace.get("gate_score"), "tau_gate": trace.get("tau_gate"),
                   **(trace.get("scores") or {})} if trace else {},
        "retrieved_context": context,
        "retrieved_context_sha256": hashlib.sha256(context.encode("utf-8")).hexdigest() if context else None,
        "abstained": meta.get("abstained"),
        "crag": crag_meta or None,
        "final_meta_language": find_meta_language(final_text),
        "draft_quick_check": has_quick_check(draft) if draft else None,
        "final_quick_check": has_quick_check(final_text),
    }


# --------------------------------------------------------------------------- #
# Aggregation (pure)
# --------------------------------------------------------------------------- #

def _dist(values: Sequence[float]) -> dict[str, Any]:
    vals = [float(v) for v in values if isinstance(v, (int, float))]
    if not vals:
        return {"n": 0, "mean": None, "p50": None, "p95": None}
    return {"n": len(vals), "mean": sum(vals) / len(vals), "p50": percentile(vals, 50), "p95": percentile(vals, 95)}


def uncached(records: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    return [r for r in records if not r.get("error") and not r.get("cache_hits")]


def summarize(records_by_arm: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for arm, recs in records_by_arm.items():
        ok = [r for r in recs if not r.get("error")]
        unc = uncached(recs)
        nodes: dict[str, list[float]] = defaultdict(list)
        for r in unc:
            for node, ms in (r.get("node_done_ms") or {}).items():
                nodes[node].append(ms)
        out[arm] = {
            "n": len(recs), "n_errors": len(recs) - len(ok), "n_uncached": len(unc),
            "n_cached_excluded": len(ok) - len(unc),
            **{f: _dist([r.get(f) for r in unc]) for f in TIMING_FIELDS},
            "node_done_ms_p50": {n: percentile(v, 50) for n, v in sorted(nodes.items())},
            "routes": dict(sorted(_count(r.get("route") for r in ok).items())),
            "tiers": dict(sorted(_count(r.get("tier") for r in ok).items())),
            "llm_calls_mean": (sum(int(r.get("llm_calls") or 0) for r in ok) / len(ok)) if ok else None,
            "equivalent_cost_usd_total": _sum_or_none(r.get("equivalent_cost_usd") for r in ok),
            "mastery_write_errors": sum(len(r.get("mastery_write_errors") or []) for r in ok),
            "pipeline_warnings": sum(len(r.get("pipeline_warnings") or []) for r in ok),
            "pipeline_warning_stages": dict(sorted(_count(w.get("stage") for r in ok
                                                          for w in r.get("pipeline_warnings") or []).items())),
            **{f"{f}_rate": _flag_rate(ok, f) for f in ("crag_corrected", "replaces_draft")},
            "swap_kind_counts": {k: sum(r.get("swap_kind") == k for r in ok) for k in SWAP_KINDS}
            if any(r.get("swap_kind") is not None for r in ok) else {},
            **phase5_summary(ok),
        }
        if not unc:
            out[arm]["note"] = "no uncached turns: latency not reported (every turn hit the LLM cache)"
    return out


def phase5_summary(records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Judge-free Phase 5 counts (only for turns that log them)."""
    p5 = [r for r in records if "final_meta_language" in r]
    if not p5:
        return {}
    with_qc = [r for r in p5 if r.get("draft_quick_check")]
    return {
        "abstained": sum(bool(r.get("abstained")) for r in p5),
        "final_meta_language": sum(bool(r.get("final_meta_language")) for r in p5),
        "quick_check_retained": {"n_drafts_with_check": len(with_qc),
                                 "n_retained": sum(bool(r.get("final_quick_check")) for r in with_qc)},
        "crag_decisions": dict(sorted(_count((r.get("crag") or {}).get("decision") for r in p5
                                             if (r.get("crag") or {}).get("policy") == "crag_v2").items())),
    }


def compare(records_by_arm: dict[str, list[dict[str, Any]]], *, seed: int, B: int = 10_000) -> dict[str, Any] | None:
    if not {"pipeline_v1", "pipeline_v2"} <= set(records_by_arm):
        return None
    a = {r["qid"]: r for r in uncached(records_by_arm["pipeline_v1"])}
    b = {r["qid"]: r for r in uncached(records_by_arm["pipeline_v2"])}
    out: dict[str, Any] = {"direction": "pipeline_v2 - pipeline_v1"}
    for f in ("ttft_ms", "total_ms"):
        qids = sorted(q for q in set(a) & set(b) if isinstance(a[q].get(f), (int, float)) and isinstance(b[q].get(f), (int, float)))
        if not qids:
            out[f] = {"n_pairs": 0}
            continue
        la, lb = [a[q][f] for q in qids], [b[q][f] for q in qids]
        out[f] = {"n_pairs": len(qids), "wilcoxon": wilcoxon_paired(lb, la),
                  "bootstrap": paired_latency_bootstrap(la, lb, B=B, seed=seed)}
    return out


def _count(values) -> dict[str, int]:
    out: dict[str, int] = defaultdict(int)
    for v in values:
        out[str(v)] += 1
    return dict(out)


def _flag_rate(records: Sequence[dict[str, Any]], field: str) -> dict[str, Any]:
    """Share of turns with ``field`` true, over the turns that report it (None = not exposed by the arm)."""
    known = [bool(r[field]) for r in records if r.get(field) is not None]
    return {"n": len(known), "n_true": sum(known), "rate": (sum(known) / len(known)) if known else None}


def _sum_or_none(values) -> float | None:
    vals = list(values)
    if not vals or any(not isinstance(v, (int, float)) for v in vals):
        return None
    return float(sum(vals))


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_common_args(p)
    p.add_argument("--arms", nargs="+", choices=ARMS, default=list(ARMS))
    p.add_argument("--split", choices=("train", "val", "dev", "test"), default="val",
                   help="val: development (in-sample for tau); dev: train+val (Phase 5 development); "
                        "test: the one locked, reportable Phase 4 measurement")
    p.add_argument("--crag-policy", choices=("crag_v1", "crag_v2"), default="crag_v1",
                   help="GRAPHMASAL_CRAG_POLICY for pipeline_v2 (crag_v1 = Phase 4 behaviour)")
    p.add_argument("--concept-video-links", choices=("off", "on"), default="off",
                   help="GRAPHMASAL_CONCEPT_VIDEO_LINKS for pipeline_v2 (off = Phase 4 last-heading video topic)")
    p.add_argument("--retrieval-gate", choices=("off", "v2"), default="off",
                   help="GRAPHMASAL_RETRIEVAL_GATE for pipeline_v2 (off = Phase 4 behaviour; v2 needs a tuned tau_gate)")
    p.add_argument("--allow-retest", action="store_true", help="run the test split again (recorded in the lock)")
    p.add_argument("--allow-dirty", action="store_true",
                   help="allow a test run from a git tree with uncommitted changes (recorded in the run config)")
    p.add_argument("--locks-dir", type=Path, default=LOCKS_DIR,
                   help="test-split locks (point at the main checkout when running from a worktree)")
    p.add_argument("--split-seed", type=int, default=42)
    p.add_argument("--router-policy", choices=("hybrid_v2", "llm_v1"), default="hybrid_v2",
                   help="router policy of the pipeline_v2 arm")
    p.add_argument("--artifacts-root", type=Path, default=ARTIFACTS_DIR)
    p.add_argument("--cache-root", type=Path, default=CACHE_DIR)
    p.add_argument("--bootstrap-b", type=int, default=10_000)
    return p.parse_args(argv)


def test_split_refusal(args: argparse.Namespace) -> str | None:
    """Why a ``--split test`` request must not run (checked before anything is loaded), or None."""
    if args.split != "test":
        return None
    if args.crag_policy != "crag_v1" or args.retrieval_gate != "off" or args.concept_video_links != "off":
        return ("Phase 5 policies are never run on the Phase 4 router test split: its outputs were read during "
                "the Phase 5 audit (KNOWN_DATA_ISSUES C1). Use --split dev, or the Phase 5 held-out set.")
    if args.smoke_test:
        return "--smoke-test runs on val only; the test split is measured once, in full."
    if args.max_samples:
        return "--max-samples is not allowed on the test split: it is measured once, on every item."
    if set(args.arms) != set(ARMS):
        return f"the test split is measured once with both arms {list(ARMS)}; got {list(args.arms)}."
    return None


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    refusal = test_split_refusal(args)
    if refusal:
        print(refusal, file=sys.stderr)
        return 2
    load_dotenv(REPO_ROOT / ".env", override=True)
    os.environ["GRAPHMASAL_ROUTER_POLICY"] = args.router_policy
    os.environ["GRAPHMASAL_CRAG_POLICY"] = args.crag_policy
    os.environ["GRAPHMASAL_RETRIEVAL_GATE"] = args.retrieval_gate
    os.environ["GRAPHMASAL_CONCEPT_VIDEO_LINKS"] = args.concept_video_links
    tau_gate = None
    if args.retrieval_gate == "v2":
        from src.retrieval.tutor_retrieval import load_tau_gate

        tau_gate = load_tau_gate()  # fails loud before anything runs if tau_gate is not tuned
    set_global_seed(args.seed)
    arms = [a for a in ARMS if a in args.arms]

    from langchain_core.globals import set_llm_cache

    split = load_router_split(args.split_seed)
    which = ("train", "val") if args.split == "dev" else args.split
    items = select_items(router_items(split, which), smoke=args.smoke_test, max_samples=args.max_samples,
                         seed=args.seed)
    cfg = make_run_config("turn_latency", args, split=args.split, arms=arms, router_policy=args.router_policy,
                          crag_policy=args.crag_policy, retrieval_gate=args.retrieval_gate, tau_gate=tau_gate,
                          concept_video_links=args.concept_video_links)
    if args.split == "test" and cfg.git_dirty is not False and not args.allow_dirty:
        print(f"The test split must run from a clean git tree (git_dirty={cfg.git_dirty}); commit first or pass "
              "--allow-dirty (recorded).", file=sys.stderr)
        return 2
    students = {arm: student_id_for(cfg.run_id, arm) for arm in arms}
    caches = {arm: LangChainDiskCache(root=args.cache_root, enabled=cfg.use_cache, namespace=cache_namespace(arm))
              for arm in arms}

    from src.agents import tools as v2_tools
    from src.agents.workflow import build_graph as build_v2, initial_state as v2_state
    from baseline_v1 import api as v1

    if args.router_policy == "hybrid_v2":
        from src.agents import router_v2 as r2

        r2.require_calibrated(r2.load_tier1_model())
    graphs = {"pipeline_v1": v1.build_graph() if "pipeline_v1" in arms else None,
              "pipeline_v2": build_v2() if "pipeline_v2" in arms else None}

    conn = v2_tools.get_connection()
    if conn.driver is None:
        print("Neo4j is not reachable; the turn bench needs it.", file=sys.stderr)
        return 2
    lock = None
    if args.split == "test":
        lock = acquire_test_lock(split["_sha256"], allow_retest=args.allow_retest, run_id=cfg.run_id, argv=sys.argv,
                                 git_sha=cfg.git_sha, locks_dir=args.locks_dir, scope=LOCK_SCOPE)
    logger = RunLogger(cfg, root=args.artifacts_root, extra_config={
        "split": {"name": args.split, "file": split["_path"], "sha256": split["_sha256"]},
        "test_lock": str(lock) if lock else None, "allow_dirty": bool(args.allow_dirty),
        "sample_qids": [it.qid for it in items], "arms": arms, "throwaway_students": students,
        "cache_namespaces": {arm: cache_namespace(arm) for arm in arms},
        "router_policy_v2": args.router_policy, "crag_policy_v2": args.crag_policy,
        "retrieval_gate_v2": args.retrieval_gate, "tau_gate": tau_gate,
        "concept_video_links_v2": args.concept_video_links, "interleaving": "arm order rotates by one position per item",
    })

    by_arm: dict[str, list[dict[str, Any]]] = defaultdict(list)
    cleanup_result = None
    create_students(conn.driver, list(students.values()))
    try:
        if "pipeline_v2" in arms:  # load MiniLM etc. outside the timed turns
            from src.retrieval.search import _get_sentence_transformer

            _get_sentence_transformer("all-MiniLM-L6-v2")
        for k, it in enumerate(items):
            for arm in arm_order(arms, k):
                set_llm_cache(caches[arm])
                sid = students[arm]
                with logger.sample(f"{arm}:{it.qid}", arm=arm, qid=it.qid, domain=it.domain, input=it.text,
                                   expected_route=it.label, student_id=sid) as rec:
                    if arm == "pipeline_v1":
                        out = run_v1_turn(graphs[arm], v1.initial_state(it.text, sid))
                    else:
                        out = asyncio.run(run_v2_turn(graphs[arm], v2_state(it.text, sid)))
                    rec.update(out)
                    rec["output"] = out.get("route")
                by_arm[arm].append(dict(rec))
            print(f"  {k + 1}/{len(items)} items")
    finally:
        set_llm_cache(None)
        cleanup_result = cleanup(conn.driver, list(students.values()))

    metrics = {"n_items": len(items), "arms": summarize(by_arm),
               "v2_vs_v1": compare(by_arm, seed=args.seed, B=args.bootstrap_b),
               "cleanup_leftovers": cleanup_result}
    summary = logger.finalize(metrics, cache_stats={arm: caches[arm].stats for arm in arms},
                              notes="smoke test: not a benchmark result" if cfg.smoke_test else None)
    print(f"Artifacts: {logger.dir}")
    for arm in arms:
        m = metrics["arms"][arm]
        print(f"{arm:<12} n={m['n']} uncached={m['n_uncached']} ttft p50={m['ttft_ms']['p50']} "
              f"total p50={m['total_ms']['p50']} errors={m['n_errors']} "
              f"crag_corrected={m['crag_corrected_rate']} swaps={m['swap_kind_counts']} warnings={m['pipeline_warnings']} "
              f"mastery_write_errors={m['mastery_write_errors']}")
    print(f"Throwaway students removed: {list(students.values())} (leftovers {cleanup_result})")
    return 0 if summary["n_errors"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
