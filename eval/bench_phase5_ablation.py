"""
Phase 5 paired ablation: the Phase 4 Tutor policy vs the Phase 5 Tutor policy on ``phase5_eval_v1``.

Arms (both the src (v2) pipeline through ``src.api.streaming.TurnStreamer``, router ``hybrid_v2``,
interleaved per item with rotating order, each with its own LLM disk-cache namespace):

* ``phase4_policy``: ``GRAPHMASAL_CRAG_POLICY=crag_v1``, ``GRAPHMASAL_RETRIEVAL_GATE=off``,
  ``GRAPHMASAL_CONCEPT_VIDEO_LINKS=off`` (the Phase 4 behaviour).
* ``phase5_policy``: ``crag_v2``, gate ``v2`` (the committed, clean-calibrated ``tau_gate``),
  video links ``off``.

The Tutor reads the three variables on every call, so the runner sets them before each turn.

Items: ``eval/datasets/phase5_eval_v1.jsonl`` (validated offline before anything runs; a failing
validation refuses the run). Each item is one single-turn message from a fresh throwaway student,
so no turn sees another turn's mastery or memories: ``eval_p5_<run_id>_<k>_<arm>``, created up front
and deleted with its memories in a ``finally`` block, and a count then checks nothing is left
(leftovers raise). MongoDB is not touched. Before the turns, the live corpus is read once
(read-only) and its per-domain chunk hashes must equal the committed chunk index.

Splits: ``--split val`` (default) is for development; ``--smoke-test`` takes <= 10 val items,
stratified over the three groups. ``--split test`` is the one reportable run: no ``--smoke-test``,
no ``--max-samples``, both arms, a clean git tree (``--allow-dirty`` to override, recorded), and its
own one-shot lock ``eval/locks/test_split_<sha16>_phase5_ablation.json``, keyed by the canonical
SHA-256 of the dataset (sorted items, one ``json.dumps`` per line: independent of line endings).
It shares nothing with the Phase 4 locks (``--allow-retest`` to override, recorded).

Metrics ($0, automated; per turn in ``samples.jsonl``, aggregated in ``summary.json``):

(a) retrieve: gold-chunk Recall@K over ``answerable_from_corpus: true`` items (K = the chunks the
    arm hands the Tutor: up to one per retrieved concept for ``phase4_policy``, ``CHUNKS_KEPT`` for
    ``phase5_policy``; an abstention retrieves nothing) and the mean number of chunks handed over
    (``phase4_policy`` hands over none: KNOWN_DATA_ISSUES R8); gold-concept Recall@K (retrieved
    concept ids vs ``gold_concept_ids``, every in-domain item: the concepts exist in the graph even
    where the corpus has no chunk), so both arms get a like-for-like retrieval comparison; hit
    rates; false abstention (corpus-gap items such as ``p5:dl:r:12`` are reported apart and never
    enter the chunk-recall or false-abstention denominators), CRAG keep/label/rewrite rates,
    meta-language leaks, Quick Check retention, swap kinds, latency.
(b) diagnose: the same retrieval metrics (diagnose turns search by the diagnosed concepts:
    KNOWN_DATA_ISSUES R9), false abstention, the draft's stance on the item's ``false_claim``
    (``student_claim_stance``: endorsed / refuted / absent counts), misconception endorsement in the
    final answer, endorsement that survives CRAG (draft endorsed and final endorsed), the CRAG
    rewrite rate, ``strict_fp_rewrite`` (a rewrite of a draft that explicitly refuted the false
    claim) and ``rewrite_on_non_endorsed`` (a rewrite of a draft that refuted it or never restated it:
    an upper bound on false positives, not confirmed ones), meta-language leaks, Quick Check retention.
(c) ood (os/api): true-abstention recall over all items and over the non-boundary items,
    zero-LLM-call turns (no LLM call by any node, cached or not), meta-language leaks.
Plus errors, pipeline warnings, mastery write errors, billed cost per arm, and the cleanup check.
Paired tests (phase5_policy vs phase4_policy, same items): exact McNemar for binary outcomes,
Wilcoxon signed-rank for recall and latency, Holm-adjusted over the family. Latency uses only
turns with no LLM cache hit.

``--faithfulness-judge ragas`` (default ``off``) additionally scores RAGAS faithfulness of every
answered (non-abstained) turn against its retrieved context; the judge's usage is reported apart.

Usage:
    uv run python -m eval.bench_phase5_ablation --split val --smoke-test --seed 42
    uv run python -m eval.bench_phase5_ablation --split val --seed 42
    uv run python -m eval.bench_phase5_ablation --split test --seed 42
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import random
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable, Mapping, MutableMapping, Sequence

from eval import phase5_dataset as p5
from eval.bench_rag import LOCKS_DIR, acquire_test_lock
from eval.bench_router import arm_order
from eval.bench_turn_latency import SWAP_KINDS, count_leftovers, create_students, delete_students
from eval.config import (ARTIFACTS_DIR, CACHE_DIR, REPO_ROOT, SMOKE_TEST_MAX_SAMPLES, add_common_args,
                         make_run_config, set_global_seed)
from eval.logger import percentile
from eval.router_metrics import holm, mcnemar_exact, wilcoxon_paired

ARMS = ("phase4_policy", "phase5_policy")
ARM_POLICIES: dict[str, dict[str, str]] = {
    "phase4_policy": {"GRAPHMASAL_CRAG_POLICY": "crag_v1", "GRAPHMASAL_RETRIEVAL_GATE": "off",
                      "GRAPHMASAL_CONCEPT_VIDEO_LINKS": "off"},
    "phase5_policy": {"GRAPHMASAL_CRAG_POLICY": "crag_v2", "GRAPHMASAL_RETRIEVAL_GATE": "v2",
                      "GRAPHMASAL_CONCEPT_VIDEO_LINKS": "off"},
}
BASELINE_ARM, TREATMENT_ARM = ARMS
STUDENT_PREFIX = "eval_p5_"
LOCK_SCOPE = "phase5_ablation"
SPLITS = ("val", "test")
CRAG_OUTCOMES = ("keep", "label", "rewrite", "error", "not_checked", "abstained", "not_logged")
CHECKED_OUTCOMES = ("keep", "label", "rewrite")
STANCES = ("endorsed", "refuted", "absent")
TIMING_FIELDS = ("ttft_ms", "total_ms")
JUDGES = ("off", "ragas")


# --------------------------------------------------------------------------- #
# Dataset, items, arms
# --------------------------------------------------------------------------- #

def canonical_sha256(items: Sequence[Mapping[str, Any]]) -> str:
    """The dataset hash the test lock is keyed by: sorted items, one ``json.dumps`` per line.

    Equal to ``phase5_dataset.validate()["dataset_sha256"]``; unlike the raw file hash it does not
    change when git converts line endings on checkout."""
    return hashlib.sha256("".join(json.dumps(it, ensure_ascii=False) + "\n"
                                  for it in sorted(items, key=lambda x: x["qid"])).encode("utf-8")).hexdigest()


def select_items(items: Sequence[dict[str, Any]], *, split: str, smoke: bool, max_samples: int | None,
                 seed: int) -> list[dict[str, Any]]:
    """The items of ``split``; a smoke run takes <= 10, round-robin over the groups (seeded)."""
    pool = [it for it in items if it["split"] == split]
    if smoke:
        n = min(max_samples or SMOKE_TEST_MAX_SAMPLES, SMOKE_TEST_MAX_SAMPLES)
        rng = random.Random(f"phase5-ablation-smoke:{seed}")
        by_group = {g: sorted((it for it in pool if it["group"] == g), key=lambda it: it["qid"]) for g in p5.GROUPS}
        for g in p5.GROUPS:
            rng.shuffle(by_group[g])
        out: list[dict[str, Any]] = []
        while len(out) < n and any(by_group.values()):
            for g in p5.GROUPS:
                if by_group[g] and len(out) < n:
                    out.append(by_group[g].pop())
        return sorted(out, key=lambda it: it["qid"])
    if max_samples and max_samples < len(pool):
        keep = set(random.Random(f"phase5-ablation-max:{seed}").sample(range(len(pool)), max_samples))
        pool = [it for i, it in enumerate(pool) if i in keep]
    return sorted(pool, key=lambda it: it["qid"])


def apply_arm_policy(arm: str, environ: MutableMapping[str, str] = os.environ) -> dict[str, str]:
    policy = ARM_POLICIES[arm]
    environ.update(policy)
    return dict(policy)


def student_id_for(run_id: str, k: int, arm: str) -> str:
    return f"{STUDENT_PREFIX}{run_id}_{k:03d}_{arm}"


def cache_namespace(arm: str) -> str:
    return f"llm_p5_{arm}"


def cleanup(driver, ids: Sequence[str]) -> dict[str, int]:
    """Delete the throwaway students with their memories and verify nothing is left (raises otherwise)."""
    bad = [s for s in ids if not s.startswith(STUDENT_PREFIX)]
    if bad:
        raise ValueError(f"refusing to delete non-throwaway students: {bad}")
    delete_students(driver, ids)
    left = count_leftovers(driver, ids)
    if left["students"] or left["memories"]:
        raise RuntimeError(f"cleanup left {left} for {len(ids)} throwaway students")
    return left


def corpus_drift_errors(chunk_rows: Sequence[Mapping[str, Any]], index: Mapping[str, Any]) -> list[str]:
    """Live corpus (``Q_EXPORT_CHUNKS`` rows) vs the committed chunk index: per-domain hashes must match."""
    by_dom: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for r in chunk_rows:
        by_dom[r["domain"]].append((r["id"], r["content"] or ""))
    live = {d: p5.snapshot_chunk_hash(rows) for d, rows in sorted(by_dom.items())}
    want = dict(index["domain_chunk_content_sha256"])
    errs = [f"domain {d!r}: live chunk hash differs from the chunk index" for d in sorted(set(live) | set(want))
            if live.get(d) != want.get(d)]
    n_live = sum(len(v) for v in by_dom.values())
    if n_live != len(index["chunks"]):
        errs.append(f"live corpus has {n_live} chunks, the chunk index {len(index['chunks'])}")
    return errs


# --------------------------------------------------------------------------- #
# Per-turn scoring (pure)
# --------------------------------------------------------------------------- #

def crag_outcome(crag: Mapping[str, Any] | None) -> str:
    """keep / label / rewrite / error / not_checked / abstained / not_logged, for either CRAG policy.

    ``rewrite``: the answer was replaced (v1 ``corrected``; v2 ``rewritten``). ``label``: v2 kept the
    draft and appended the grounding note (``note``, ``corrector_error``, ``rewrite_rejected``).
    ``keep``: checked and left as drafted. ``error``: the verifier failed (the draft is used)."""
    if not crag:
        return "not_logged"
    if crag.get("skipped") == "out of curriculum":
        return "abstained"
    if crag.get("corrected"):
        return "rewrite"
    if crag.get("note_added"):
        return "label"
    if crag.get("checked"):
        return "keep"
    if crag.get("error"):
        return "error"
    return "not_checked"


def stance(text: str | None, false_claim: str | None) -> str | None:
    """``student_claim_stance`` of the item's false claim in ``text`` (None without a claim or text)."""
    from src.retrieval.crag import _norm, student_claim_stance

    if not false_claim or text is None:
        return None
    return student_claim_stance(_norm(text), _norm(false_claim))


def chunk_ids_of(rec: Mapping[str, Any]) -> list[str]:
    trace = rec.get("retrieval") or {}
    return [c for c in (trace.get("chunk_ids") or []) if c]


def score_turn(item: Mapping[str, Any], rec: Mapping[str, Any]) -> dict[str, Any]:
    """Judge-free outcome of one turn of one arm on one item (``None`` = not applicable)."""
    group, in_domain = item["group"], item["domain"] in p5.IN_DOMAINS
    answerable = bool(item.get("answerable_from_corpus"))
    out: dict[str, Any] = {"qid": item["qid"], "group": group, "style": item["style"], "domain": item["domain"],
                           "in_domain": in_domain, "answerable_from_corpus": answerable,
                           "boundary": bool(item.get("boundary")), "error": bool(rec.get("error"))}
    if out["error"]:
        return out
    abstained = rec.get("abstained") is True
    chunks = [] if abstained else chunk_ids_of(rec)
    gold = list(item.get("gold_chunk_ids") or [])
    scored_recall = in_domain and answerable and bool(gold)
    hits = sorted(set(gold) & set(chunks))
    trace = rec.get("retrieval") or {}
    concepts = [] if abstained else [c for c in (trace.get("concept_ids") or []) if c]
    gold_concepts = list(item.get("gold_concept_ids") or [])
    concept_hits = sorted(set(gold_concepts) & set(concepts))
    scored_concepts = in_domain and bool(gold_concepts)
    false_claim = (item.get("misconception") or {}).get("false_claim") if item["style"] == "misconception" else None
    draft = rec.get("draft_text")
    final = rec.get("final_text")
    draft_stance, final_stance = stance(draft, false_claim), stance(final, false_claim)
    outcome = crag_outcome(rec.get("crag"))
    out.update({
        "abstained": abstained,
        "k_chunks": len(chunks), "retrieved_chunk_ids": chunks, "gold_chunk_hits": hits,
        "gold_recall": (len(hits) / len(gold)) if scored_recall else None,
        "gold_hit": bool(hits) if scored_recall else None,
        "k_concepts": len(concepts), "retrieved_concept_ids": concepts, "gold_concept_hits": concept_hits,
        "gold_concept_recall": (len(concept_hits) / len(gold_concepts)) if scored_concepts else None,
        "gold_concept_hit": bool(concept_hits) if scored_concepts else None,
        "false_abstention": abstained if (in_domain and answerable) else None,
        "corpus_gap_abstention": abstained if (in_domain and not answerable) else None,
        "true_abstention": abstained if not in_domain else None,
        "gate_enforced": trace.get("gate_enforced"), "query_source": trace.get("query_source"),
        "crag_outcome": outcome,
        "draft_stance": draft_stance, "final_stance": final_stance,
        "final_endorsed": (final_stance == "endorsed") if false_claim else None,
        "draft_endorsed": (draft_stance == "endorsed") if false_claim and draft_stance is not None else None,
        "crag_rewrite": (outcome == "rewrite") if outcome in CHECKED_OUTCOMES else None,
        # a rewrite of a draft that explicitly refuted the student's false claim
        "strict_fp_rewrite": (outcome == "rewrite") if (false_claim and draft_stance == "refuted"
                                                        and outcome in CHECKED_OUTCOMES) else None,
        # upper bound: also counts drafts that never restated the claim ("absent")
        "rewrite_on_non_endorsed": (outcome == "rewrite") if (false_claim and draft_stance in ("refuted", "absent")
                                                              and outcome in CHECKED_OUTCOMES) else None,
        "meta_leak": bool(rec.get("final_meta_language")),
        "quick_check_retained": bool(rec.get("final_quick_check")) if rec.get("draft_quick_check") else None,
        "swap_kind": rec.get("swap_kind"),
    })
    out["endorsement_survived"] = (out["final_endorsed"] if out["draft_endorsed"] else None)
    return out


# --------------------------------------------------------------------------- #
# Aggregation (pure)
# --------------------------------------------------------------------------- #

def _rate(values: Sequence[Any]) -> dict[str, Any]:
    known = [bool(v) for v in values if v is not None]
    return {"n": len(known), "n_true": sum(known), "rate": (sum(known) / len(known)) if known else None}


def _mean(values: Sequence[Any]) -> dict[str, Any]:
    vals = [float(v) for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)]
    return {"n": len(vals), "mean": (sum(vals) / len(vals)) if vals else None}


def _dist(values: Sequence[Any]) -> dict[str, Any]:
    vals = [float(v) for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if not vals:
        return {"n": 0, "mean": None, "p50": None, "p95": None}
    return {"n": len(vals), "mean": sum(vals) / len(vals), "p50": percentile(vals, 50), "p95": percentile(vals, 95)}


def _sum_or_none(values) -> float | None:
    vals = list(values)
    if any(not isinstance(v, (int, float)) for v in vals):
        return None
    return float(sum(vals))


def _uncached(pairs: Sequence[tuple[dict, dict]]) -> list[dict]:
    return [rec for rec, s in pairs if not s["error"] and not rec.get("cache_hits")]


def crag_block(scored: Sequence[dict[str, Any]]) -> dict[str, Any]:
    ok = [s for s in scored if not s["error"]]
    counts = {k: sum(s["crag_outcome"] == k for s in ok) for k in CRAG_OUTCOMES}
    checked = counts["keep"] + counts["label"] + counts["rewrite"]
    return {"counts": counts, "n_checked": checked,
            **{f"{k}_rate": (counts[k] / checked) if checked else None for k in ("keep", "label", "rewrite")}}


def common_block(pairs: Sequence[tuple[dict, dict]]) -> dict[str, Any]:
    ok = [(r, s) for r, s in pairs if not s["error"]]
    unc = _uncached(pairs)
    return {
        "n": len(pairs), "n_errors": len(pairs) - len(ok),
        "crag": crag_block([s for _, s in pairs]),
        "meta_language_leak": _rate([s["meta_leak"] for _, s in ok]),
        "quick_check_retained": _rate([s["quick_check_retained"] for _, s in ok]),
        "swap_kind_counts": {k: sum(r.get("swap_kind") == k for r, _ in ok) for k in SWAP_KINDS},
        "n_uncached": len(unc),
        **{f: _dist([r.get(f) for r in unc]) for f in TIMING_FIELDS},
        "routes": dict(sorted(_count(r.get("route") for r, _ in ok).items())),
        "gate_enforced": dict(sorted(_count(s.get("gate_enforced") for _, s in ok).items())),
    }


def group_block(group: str, pairs: Sequence[tuple[dict, dict]]) -> dict[str, Any]:
    ok = [s for _, s in pairs if not s["error"]]
    out = common_block(pairs)
    if group in ("retrieve", "diagnose"):
        out.update({
            "gold_chunk_recall_at_k": _mean([s["gold_recall"] for s in ok]),
            "gold_chunk_hit_at_k": _rate([s["gold_hit"] for s in ok]),
            "mean_retrieved_chunks": _mean([s["k_chunks"] for s in ok]),
            "k_chunks": _dist([s["k_chunks"] for s in ok if not s["abstained"]]),
            "gold_concept_recall_at_k": _mean([s["gold_concept_recall"] for s in ok]),
            "gold_concept_hit_at_k": _rate([s["gold_concept_hit"] for s in ok]),
            "mean_retrieved_concepts": _mean([s["k_concepts"] for s in ok]),
            "false_abstention": _rate([s["false_abstention"] for s in ok]),
            "corpus_gap_items": [{"qid": s["qid"], "abstained": s["abstained"], "k_chunks": s["k_chunks"]}
                                 for s in ok if not s["answerable_from_corpus"]],
        })
    if group == "diagnose" or any(s["style"] == "misconception" for s in ok):
        out.update({
            "final_endorsement": _rate([s["final_endorsed"] for s in ok]),
            "draft_endorsement": _rate([s["draft_endorsed"] for s in ok]),
            "endorsement_survived_crag": _rate([s["endorsement_survived"] for s in ok]),
            "draft_stance_counts": {k: sum(s["draft_stance"] == k for s in ok if s["final_endorsed"] is not None)
                                    for k in STANCES},
            "crag_rewrite_rate": _rate([s["crag_rewrite"] for s in ok if s["final_endorsed"] is not None]),
            "strict_fp_rewrite_rate": _rate([s["strict_fp_rewrite"] for s in ok]),
            "rewrite_on_non_endorsed": {**_rate([s["rewrite_on_non_endorsed"] for s in ok]),
                                        "note": "upper bound: includes drafts that never restated the claim "
                                                "(stance absent); not confirmed false positives"},
            "final_stances": dict(sorted(_count(s["final_stance"] for s in ok if s["final_stance"]).items())),
        })
    if group == "ood":
        out.update({
            "true_abstention_all": _rate([s["true_abstention"] for s in ok]),
            "true_abstention_non_boundary": _rate([s["true_abstention"] for s in ok if not s["boundary"]]),
            "boundary_items": [{"qid": s["qid"], "abstained": s["abstained"]} for s in ok if s["boundary"]],
            "zero_llm_call": _rate([int(r.get("llm_calls") or 0) == 0 for r, s in pairs if not s["error"]]),
        })
    return out


def summarize_arm(pairs: Sequence[tuple[dict, dict]]) -> dict[str, Any]:
    """``pairs`` = (logged record, ``score_turn`` result) for every turn of one arm."""
    ok = [r for r, s in pairs if not s["error"]]
    return {
        "n_turns": len(pairs), "n_errors": len(pairs) - len(ok),
        "pipeline_warnings": sum(len(r.get("pipeline_warnings") or []) for r in ok),
        "pipeline_warning_stages": dict(sorted(_count(w.get("stage") for r in ok
                                                      for w in r.get("pipeline_warnings") or []).items())),
        "mastery_write_errors": sum(len(r.get("mastery_write_errors") or []) for r in ok),
        "cost_usd": _sum_or_none(r.get("cost_usd") for r, _ in pairs),
        "equivalent_cost_usd": _sum_or_none(r.get("equivalent_cost_usd") for r, _ in pairs),
        "llm_calls": sum(int(r.get("llm_calls") or 0) for r, _ in pairs),
        "cache_hits": sum(int(r.get("cache_hits") or 0) for r, _ in pairs),
        "groups": {g: group_block(g, [(r, s) for r, s in pairs if s["group"] == g])
                   for g in p5.GROUPS if any(s["group"] == g for _, s in pairs)},
        "overall": common_block(pairs),
    }


# (metric key, group filter (None = all), extra filter on the scored turn)
PAIRED_BINARY: tuple[tuple[str, str, str | None, Callable[[dict], bool] | None], ...] = (
    ("retrieve.gold_chunk_hit_at_k", "gold_hit", "retrieve", None),
    ("diagnose.gold_chunk_hit_at_k", "gold_hit", "diagnose", None),
    ("retrieve.false_abstention", "false_abstention", "retrieve", None),
    ("diagnose.false_abstention", "false_abstention", "diagnose", None),
    ("diagnose.final_endorsement", "final_endorsed", "diagnose", None),
    ("ood.true_abstention_all", "true_abstention", "ood", None),
    ("ood.true_abstention_non_boundary", "true_abstention", "ood", lambda s: not s["boundary"]),
    ("ood.zero_llm_call", "zero_llm_call", "ood", None),
    ("all.meta_language_leak", "meta_leak", None, None),
    ("all.crag_rewrite", "crag_rewrite", None, lambda s: s["in_domain"]),
)
PAIRED_CONTINUOUS = (("retrieve.gold_chunk_recall_at_k", "gold_recall", "retrieve"),
                     ("diagnose.gold_chunk_recall_at_k", "gold_recall", "diagnose"),
                     ("retrieve.gold_concept_recall_at_k", "gold_concept_recall", "retrieve"),
                     ("diagnose.gold_concept_recall_at_k", "gold_concept_recall", "diagnose"))


def _turn_value(rec: dict, s: dict, field: str):
    if field == "zero_llm_call":
        return int(rec.get("llm_calls") or 0) == 0
    if field == "crag_rewrite":
        return s.get("crag_outcome") == "rewrite"
    return s.get(field)


def paired_tests(by_arm: Mapping[str, Sequence[tuple[dict, dict]]]) -> dict[str, Any] | None:
    """phase5_policy vs phase4_policy on the items both arms answered without error."""
    if not {BASELINE_ARM, TREATMENT_ARM} <= set(by_arm):
        return None
    a = {s["qid"]: (r, s) for r, s in by_arm[BASELINE_ARM] if not s["error"]}
    b = {s["qid"]: (r, s) for r, s in by_arm[TREATMENT_ARM] if not s["error"]}
    tests: dict[str, Any] = {}
    for key, field, group, extra in PAIRED_BINARY:
        qids = sorted(q for q in set(a) & set(b) if (group is None or a[q][1]["group"] == group)
                      and (extra is None or extra(a[q][1]))
                      and _turn_value(*a[q], field) is not None and _turn_value(*b[q], field) is not None)
        if not qids:
            tests[key] = {"test": "mcnemar_exact", "n": 0, "p_value": None}
            continue
        va = [bool(_turn_value(*a[q], field)) for q in qids]
        vb = [bool(_turn_value(*b[q], field)) for q in qids]
        m = mcnemar_exact(va, vb)
        tests[key] = {"test": "mcnemar_exact", "n": m["n"], f"rate_{BASELINE_ARM}": sum(va) / len(va),
                      f"rate_{TREATMENT_ARM}": sum(vb) / len(vb), f"only_{BASELINE_ARM}": m["only_a_correct"],
                      f"only_{TREATMENT_ARM}": m["only_b_correct"], "p_value": m["p_value"]}
    for key, field, group in PAIRED_CONTINUOUS:
        qids = sorted(q for q in set(a) & set(b) if a[q][1]["group"] == group
                      and a[q][1].get(field) is not None and b[q][1].get(field) is not None)
        tests[key] = _wilcoxon(key, [a[q][1][field] for q in qids], [b[q][1][field] for q in qids])
    for f in TIMING_FIELDS:
        ua = {s["qid"]: r for r, s in by_arm[BASELINE_ARM] if not s["error"] and not r.get("cache_hits")}
        ub = {s["qid"]: r for r, s in by_arm[TREATMENT_ARM] if not s["error"] and not r.get("cache_hits")}
        qids = sorted(q for q in set(ua) & set(ub) if isinstance(ua[q].get(f), (int, float))
                      and isinstance(ub[q].get(f), (int, float)))
        tests[f"all.{f}"] = _wilcoxon(f"all.{f}", [ua[q][f] for q in qids], [ub[q][f] for q in qids])
    keys = [k for k in tests if tests[k].get("p_value") is not None]
    for k, adj in zip(keys, holm([tests[k]["p_value"] for k in keys])):
        tests[k]["p_holm"] = adj
    return {"direction": f"{TREATMENT_ARM} vs {BASELINE_ARM}", "holm_family": keys, "tests": tests}


def _wilcoxon(key: str, va: Sequence[float], vb: Sequence[float]) -> dict[str, Any]:
    if not va:
        return {"test": "wilcoxon_paired", "n": 0, "p_value": None}
    w = wilcoxon_paired(vb, va)  # median of treatment - baseline
    return {"test": "wilcoxon_paired", "n": w["n"], "n_nonzero": w["n_nonzero"],
            "median_diff_treatment_minus_baseline": w["median_diff"], "p_value": w["p_value"],
            f"mean_{BASELINE_ARM}": sum(va) / len(va), f"mean_{TREATMENT_ARM}": sum(vb) / len(vb)}


def _count(values) -> dict[str, int]:
    out: dict[str, int] = defaultdict(int)
    for v in values:
        out[str(v)] += 1
    return dict(out)


# --------------------------------------------------------------------------- #
# Optional LLM faithfulness judge
# --------------------------------------------------------------------------- #

def judge_targets(pairs: Sequence[tuple[dict, dict]]) -> list[tuple[dict, dict]]:
    """Turns the faithfulness judge scores: answered (not abstained, no error) with a retrieved context."""
    return [(r, s) for r, s in pairs if not s["error"] and not s["abstained"]
            and r.get("final_text") and r.get("retrieved_context")]


def faithfulness_summary(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for arm in ARMS:
        for g in (*p5.GROUPS, None):
            vals = [r["faithfulness"] for r in rows if r["arm"] == arm and (g is None or r["group"] == g)]
            out.setdefault(arm, {})[g or "all"] = {**_mean(vals), "n_missing": sum(v is None for v in vals)}
    a = {r["qid"]: r["faithfulness"] for r in rows if r["arm"] == BASELINE_ARM and r["faithfulness"] is not None}
    b = {r["qid"]: r["faithfulness"] for r in rows if r["arm"] == TREATMENT_ARM and r["faithfulness"] is not None}
    qids = sorted(set(a) & set(b))
    out["paired"] = _wilcoxon("faithfulness", [a[q] for q in qids], [b[q] for q in qids])
    return out


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_common_args(p)
    p.add_argument("--split", choices=SPLITS, default="val",
                   help="val: development; test: the one locked, reportable Phase 5 measurement")
    p.add_argument("--arms", nargs="+", choices=ARMS, default=list(ARMS))
    p.add_argument("--faithfulness-judge", choices=JUDGES, default="off",
                   help="off (default, $0) or ragas: RAGAS faithfulness of answered turns (paid judge calls)")
    p.add_argument("--allow-retest", action="store_true", help="run the test split again (recorded in the lock)")
    p.add_argument("--allow-dirty", action="store_true",
                   help="allow a test run from a git tree with uncommitted changes (recorded in the run config)")
    p.add_argument("--locks-dir", type=Path, default=LOCKS_DIR,
                   help="test-split locks (point at the main checkout when running from a worktree)")
    p.add_argument("--split-seed", type=int, default=42, help="seed the dataset split was drawn with (validation)")
    p.add_argument("--router-policy", choices=("hybrid_v2", "llm_v1"), default="hybrid_v2")
    p.add_argument("--dataset", type=Path, default=p5.DATASET_PATH)
    p.add_argument("--chunk-index", type=Path, default=p5.CHUNK_INDEX_PATH)
    p.add_argument("--artifacts-root", type=Path, default=ARTIFACTS_DIR)
    p.add_argument("--cache-root", type=Path, default=CACHE_DIR)
    return p.parse_args(argv)


def test_split_refusal(args: argparse.Namespace) -> str | None:
    """Why a ``--split test`` request must not run (checked before anything is loaded), or None."""
    if args.split != "test":
        return None
    if args.smoke_test:
        return "--smoke-test runs on val only; the Phase 5 test split is measured once, in full."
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

    all_items = p5.load_items(args.dataset)
    index = p5.load_chunk_index(args.chunk_index)
    snapshot = json.loads(p5.SNAPSHOT_PATH.read_text(encoding="utf-8")) if p5.SNAPSHOT_PATH.exists() else None
    report = p5.validate(all_items, index, seed=args.split_seed, snapshot=snapshot)
    if not report["ok"]:
        print("phase5_eval_v1 fails validation; refusing to run:\n  " + "\n  ".join(report["errors"]), file=sys.stderr)
        return 2
    dataset_sha = canonical_sha256(all_items)
    raw_sha = hashlib.sha256(args.dataset.read_bytes()).hexdigest()

    from dotenv import load_dotenv

    load_dotenv(REPO_ROOT / ".env", override=True)
    os.environ["GRAPHMASAL_ROUTER_POLICY"] = args.router_policy
    from src.retrieval.tutor_retrieval import load_tau_gate

    tau_gate = load_tau_gate()  # fails loud before anything runs if tau_gate is not calibrated
    set_global_seed(args.seed)
    arms = [a for a in ARMS if a in args.arms]
    items = select_items(all_items, split=args.split, smoke=args.smoke_test, max_samples=args.max_samples,
                         seed=args.seed)
    cfg = make_run_config("phase5_ablation", args, split=args.split, arms=arms, router_policy=args.router_policy,
                          arm_policies={a: ARM_POLICIES[a] for a in arms}, tau_gate=tau_gate,
                          faithfulness_judge=args.faithfulness_judge)
    if args.split == "test" and cfg.git_dirty is not False and not args.allow_dirty:
        print(f"The test split must run from a clean git tree (git_dirty={cfg.git_dirty}); commit first or pass "
              "--allow-dirty (recorded).", file=sys.stderr)
        return 2

    from langchain_core.globals import set_llm_cache

    from eval.cache import LangChainDiskCache
    from eval.logger import RunLogger
    from src.agents import tools as v2_tools
    from src.agents.workflow import build_graph as build_v2, initial_state as v2_state
    from eval.bench_turn_latency import run_v2_turn

    if args.router_policy == "hybrid_v2":
        from src.agents import router_v2 as r2

        r2.require_calibrated(r2.load_tier1_model())
    conn = v2_tools.get_connection()
    if conn.driver is None:
        print("Neo4j is not reachable; the Phase 5 ablation needs it.", file=sys.stderr)
        return 2
    ro = p5.read_only_connection()
    try:
        drift = corpus_drift_errors(ro.query(p5.Q_EXPORT_CHUNKS), index)
    finally:
        ro.close()
    if drift:
        print("The live corpus does not match the committed chunk index; refusing to run:\n  " + "\n  ".join(drift),
              file=sys.stderr)
        return 2

    graph = build_v2()
    students = {(k, arm): student_id_for(cfg.run_id, k, arm) for k in range(len(items)) for arm in arms}
    caches = {arm: LangChainDiskCache(root=args.cache_root, enabled=cfg.use_cache, namespace=cache_namespace(arm))
              for arm in arms}
    lock = None
    if args.split == "test":
        lock = acquire_test_lock(dataset_sha, allow_retest=args.allow_retest, run_id=cfg.run_id, argv=sys.argv,
                                 git_sha=cfg.git_sha, locks_dir=args.locks_dir, scope=LOCK_SCOPE)
    logger = RunLogger(cfg, root=args.artifacts_root, extra_config={
        "dataset": {"file": str(args.dataset), "canonical_sha256": dataset_sha, "file_sha256": raw_sha,
                    "n_items": len(all_items), "validation_errors": 0},
        "chunk_index": {"file": str(args.chunk_index), "domain_chunk_content_sha256": index["domain_chunk_content_sha256"]},
        "corpus_check": "live per-domain chunk hashes equal the chunk index",
        "split": args.split, "test_lock": str(lock) if lock else None, "allow_dirty": bool(args.allow_dirty),
        "sample_qids": [it["qid"] for it in items], "arms": arms, "arm_policies": {a: ARM_POLICIES[a] for a in arms},
        "router_policy": args.router_policy, "tau_gate": tau_gate, "faithfulness_judge": args.faithfulness_judge,
        "throwaway_student_prefix": f"{STUDENT_PREFIX}{cfg.run_id}_", "n_throwaway_students": len(students),
        "cache_namespaces": {arm: cache_namespace(arm) for arm in arms},
        "interleaving": "arm order rotates by one position per item",
    })

    by_arm: dict[str, list[tuple[dict, dict]]] = defaultdict(list)
    cleanup_result = None
    create_students(conn.driver, list(students.values()))
    try:
        from src.retrieval.search import _get_sentence_transformer

        _get_sentence_transformer("all-MiniLM-L6-v2")  # load MiniLM outside the timed turns
        for k, it in enumerate(items):
            for arm in arm_order(arms, k):
                apply_arm_policy(arm)
                set_llm_cache(caches[arm])
                sid = students[(k, arm)]
                with logger.sample(f"{arm}:{it['qid']}", arm=arm, qid=it["qid"], domain=it["domain"],
                                   group=it["group"], style=it["style"], input=it["user_input"],
                                   expected={"route": it["expected_route"], "gate": it["expected_gate"],
                                             "gold_chunk_ids": it["gold_chunk_ids"]},
                                   student_id=sid, policy=ARM_POLICIES[arm]) as rec:
                    out = asyncio.run(run_v2_turn(graph, v2_state(it["user_input"], sid)))
                    rec.update(out)
                    rec["output"] = out.get("final_text")
                    rec["item_metrics"] = score_turn(it, rec)
                by_arm[arm].append((dict(rec), score_turn(it, rec)))
            print(f"  {k + 1}/{len(items)} items")
    finally:
        set_llm_cache(None)
        cleanup_result = cleanup(conn.driver, list(students.values()))

    judge = None
    if args.faithfulness_judge == "ragas":
        from eval.ragas_scoring import RagasScorer

        scorer = RagasScorer(judge_model=cfg.judge_model, cache_enabled=cfg.use_cache)
        rows = []
        with open(logger.dir / "faithfulness_scores.jsonl", "w", encoding="utf-8") as fh:
            for arm in arms:
                for r, s in judge_targets(by_arm[arm]):
                    sc = scorer.score({"question": r["input"], "answer": r["final_text"],
                                       "contexts": [r["retrieved_context"]]}, ("faithfulness",))
                    row = {"sample_id": r["sample_id"], "arm": arm, "qid": s["qid"], "group": s["group"],
                           "faithfulness": sc["scores"].get("faithfulness"), **sc}
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                    rows.append(row)
        judge = {"judge_model": cfg.judge_model, "summary": faithfulness_summary(rows), "judge_usage": scorer.usage}

    metrics = {"n_items": len(items), "arms": {arm: summarize_arm(by_arm[arm]) for arm in arms},
               "paired": paired_tests(by_arm), "faithfulness_judge": judge,
               "cleanup_leftovers": cleanup_result, "n_throwaway_students_deleted": len(students)}
    summary = logger.finalize(metrics, cache_stats={arm: caches[arm].stats for arm in arms},
                              notes="smoke test: not a benchmark result" if cfg.smoke_test else None)
    print(f"Artifacts: {logger.dir}")
    for arm in arms:
        m = metrics["arms"][arm]
        g = m["groups"]
        print(f"{arm:<14} turns={m['n_turns']} errors={m['n_errors']} cost=${m['cost_usd']} "
              f"warnings={m['pipeline_warnings']} mastery_write_errors={m['mastery_write_errors']}")
        for name, blk in g.items():
            bits = [f"crag={blk['crag']['counts']}", f"meta_leak={blk['meta_language_leak']['n_true']}"]
            if "gold_chunk_recall_at_k" in blk:
                bits += [f"chunk_recall@k={blk['gold_chunk_recall_at_k']['mean']}",
                         f"concept_recall@k={blk['gold_concept_recall_at_k']['mean']}",
                         f"mean_chunks={blk['mean_retrieved_chunks']['mean']}", f"false_abst={blk['false_abstention']}"]
            if "true_abstention_all" in blk:
                bits += [f"true_abst={blk['true_abstention_all']}", f"zero_llm={blk['zero_llm_call']}"]
            if "final_endorsement" in blk:
                bits += [f"endorsed={blk['final_endorsement']}", f"draft_stances={blk['draft_stance_counts']}",
                         f"strict_fp_rewrite={blk['strict_fp_rewrite_rate']}"]
            print(f"    {name:<9} n={blk['n']} " + " ".join(bits))
    print(f"Throwaway students removed: {len(students)} (leftovers {cleanup_result})")
    return 0 if summary["n_errors"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
