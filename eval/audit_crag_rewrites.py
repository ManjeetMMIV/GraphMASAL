"""
Offline audit of the Tutor's final answers in a turn-latency run (Phase 5; zero API cost).

Reads ``eval/artifacts/<source run>/samples.jsonl`` and, for runs that did not log the CRAG verdict
(Phase 4 runs), recovers it from the run's LLM disk cache: the corrector output equals the logged
final body, and the verifier verdict is the ``UNGROUNDED`` entry just before it. Nothing is sent to
any API and Neo4j is not touched.

Per v2 turn it records rule-based flags (they are heuristics, not judgements of correctness):

* ``unseeded_domain``: the item's domain is out of corpus (``--ood-domains``, default os api);
* ``verdict_quotes_student``: the verifier verdict quotes or restates the student's message (the
  bio:32 / KNOWN_DATA_ISSUES C1 pattern: the student's misconception blamed on the draft);
* ``final_meta_language``: ``src.agents.answer_hygiene.find_meta_language`` on the final body;
* ``hedge``: "I cannot …" / "does not include …" style refusals in the final body;
* ``quick_check_lost``: the draft had a Quick Check and the final does not;
* ``generic_video_heading``: the video block was keyed on a generic heading ("Example:", …);
* ``heuristic_cause``: the first of unseeded_domain > verdict_quotes_student > other. The
  hand-checked breakdown of the Phase 4 test run lives in KNOWN_DATA_ISSUES C1.

Outputs ``eval/artifacts/<run_id>/`` (config.json, samples.jsonl, summary.json) via ``RunLogger``.

Usage:
    uv run python -m eval.audit_crag_rewrites --source-run turn_latency-20261214-121819-50210fa-s42 --seed 42
    uv run python -m eval.audit_crag_rewrites --source-run <run> --smoke-test --seed 42
"""
from __future__ import annotations

import argparse
import difflib
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable, Sequence

from eval.config import ARTIFACTS_DIR, CACHE_DIR, add_common_args, make_run_config, set_global_seed
from eval.logger import RunLogger

VIDEO_MARK = "**\U0001F4FA Suggested Videos**"
HEDGE_RE = re.compile(r"\bI\s+(?:cannot|can't|am\s+unable\s+to)\b|\bdoes\s+not\s+(?:include|contain|provide|mention)\b"
                      r"|\bnot\s+(?:available|provided)\s+in\b", re.I)
_YT_QUERY_RE = re.compile(r"search_query=([^&)\s]+?)\+tutorial\+explained")


def body(text: str | None) -> str:
    """The final text without the YouTube block (and its ``---`` separator)."""
    t = text or ""
    i = t.find(VIDEO_MARK)
    return (t[:i] if i >= 0 else t).rstrip().rstrip("-").rstrip()


def video_topic(text: str | None) -> str | None:
    from urllib.parse import unquote_plus

    m = _YT_QUERY_RE.search(text or "")
    return unquote_plus(m.group(1)) if m else None


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", (s or "").lower())).strip()


def verdict_quotes_student(verdict: str | None, student: str) -> bool:
    """True when the verdict quotes or restates the student's message (after ``_norm``):
    a quoted span of >= 15 characters that is contained in the message or has a difflib ratio
    > 0.8 with it, or a verdict body (text after a leading ``LABEL:``) with a ratio > 0.85."""
    if not verdict:
        return False
    q = _norm(student)
    for quote in re.findall(r"[\"“]([^\"”]{15,})[\"”]", verdict):
        n = _norm(quote)
        if n and (n in q or difflib.SequenceMatcher(None, n, q).ratio() > 0.8):
            return True
    rest = verdict.split(":", 1)[1] if ":" in verdict[:20] else verdict
    return difflib.SequenceMatcher(None, _norm(rest), q).ratio() > 0.85


def load_cache_texts(namespace_dir: Path) -> list[tuple[str, str]]:
    """``(created_at, generated text)`` of every LangChain disk-cache entry, sorted by time."""
    out = []
    for f in namespace_dir.glob("*/*.json"):
        rec = json.loads(f.read_text(encoding="utf-8"))
        gens = json.loads(rec["value"]["generations"])
        out.append((rec.get("created_at") or "", (gens[0]["kwargs"].get("text", "") if gens else "")))
    return sorted(out)


def recover_verdict(final_body: str, cache_texts: Sequence[str]) -> str | None:
    """The verifier verdict preceding the corrector output equal to ``final_body`` (Phase 4 runs)."""
    target = final_body.strip()
    for i, text in enumerate(cache_texts):
        if text.strip() == target:
            for j in range(i - 1, max(i - 4, -1), -1):
                if "UNGROUNDED" in cache_texts[j][:40].upper():
                    return cache_texts[j]
            return None
    return None


def audit_turn(rec: dict[str, Any], *, ood_domains: Iterable[str], cache_texts: Sequence[str] | None) -> dict[str, Any]:
    from src.agents.answer_hygiene import find_meta_language, has_quick_check, is_generic_heading

    final_b = body(rec.get("final_text"))
    draft = rec.get("draft_text") or ""
    crag = rec.get("crag") or {}
    verdict = crag.get("verification")
    verdict_source = "logged" if verdict else None
    if not verdict and rec.get("swap_kind") == "crag_rewrite" and cache_texts is not None:
        verdict = recover_verdict(final_b, cache_texts)
        verdict_source = "cache" if verdict else None
    topic = video_topic(rec.get("final_text"))
    flags = {
        "unseeded_domain": rec.get("domain") in set(ood_domains),
        "verdict_quotes_student": verdict_quotes_student(verdict, rec.get("input") or ""),
        "final_meta_language": find_meta_language(final_b),
        "hedge": bool(HEDGE_RE.search(final_b)),
        "quick_check_lost": has_quick_check(draft) and not has_quick_check(final_b),
        "generic_video_heading": topic is not None and is_generic_heading(topic),
    }
    cause = ("unseeded_domain" if flags["unseeded_domain"]
             else "verdict_quotes_student" if flags["verdict_quotes_student"] else "other")
    return {"qid": rec.get("qid"), "domain": rec.get("domain"), "route": rec.get("route"),
            "swap_kind": rec.get("swap_kind"), "abstained": rec.get("abstained"),
            "crag_decision": crag.get("decision"), "verdict": verdict, "verdict_source": verdict_source,
            "video_topic": topic, "heuristic_cause": cause, **flags}


def summarize(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    def count(rs, key):
        return sum(bool(r[key]) for r in rs)
    rewrites = [r for r in rows if r["swap_kind"] == "crag_rewrite"]
    by_dom: dict[str, Counter] = defaultdict(Counter)
    for r in rewrites:
        by_dom[r["heuristic_cause"]][r["domain"]] += 1
    flag_keys = ("unseeded_domain", "verdict_quotes_student", "final_meta_language", "hedge", "quick_check_lost",
                 "generic_video_heading")
    return {
        "n_turns": len(rows),
        "swap_kind_counts": dict(Counter(r["swap_kind"] for r in rows)),
        "crag_rewrites": len(rewrites),
        "verdicts_recovered": sum(r["verdict"] is not None for r in rewrites),
        "rewrites_by_heuristic_cause_and_domain": {k: dict(sorted(v.items())) for k, v in sorted(by_dom.items())},
        "flags_all_turns": {k: count(rows, k) for k in flag_keys},
        "flags_crag_rewrites": {k: count(rewrites, k) for k in flag_keys},
        "abstained": sum(bool(r["abstained"]) for r in rows),
        "note": "rule-based flags; not a correctness judgement (see KNOWN_DATA_ISSUES C1 for the hand-checked breakdown)",
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_common_args(p)
    p.add_argument("--source-run", required=True, help="turn_latency run id under --artifacts-root")
    p.add_argument("--arm", default="pipeline_v2")
    p.add_argument("--ood-domains", nargs="+", default=["os", "api"])
    p.add_argument("--artifacts-root", type=Path, default=ARTIFACTS_DIR)
    p.add_argument("--cache-root", type=Path, default=CACHE_DIR,
                   help="where the source run's LLM cache lives (verdict recovery for runs that did not log it)")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    set_global_seed(args.seed)
    src = args.artifacts_root / args.source_run / "samples.jsonl"
    recs = [json.loads(line) for line in src.read_text(encoding="utf-8").splitlines() if line.strip()]
    recs = [r for r in recs if r.get("arm") == args.arm]
    if args.smoke_test:
        recs = recs[:10]
    elif args.max_samples:
        recs = recs[: args.max_samples]
    ns = args.cache_root / f"llm_turn_{args.arm}"
    cache_texts = [t for _, t in load_cache_texts(ns)] if ns.is_dir() else None

    cfg = make_run_config("crag_audit", args, source_run=args.source_run, arm=args.arm, ood_domains=args.ood_domains)
    logger = RunLogger(cfg, root=args.artifacts_root, dataset_path=src,
                       extra_config={"source_run": args.source_run, "cache_namespace": str(ns),
                                     "cache_available": cache_texts is not None})
    rows = []
    for r in recs:
        with logger.sample(f"{args.arm}:{r.get('qid')}", input=r.get("input"), reraise=True) as out:
            row = audit_turn(r, ood_domains=args.ood_domains, cache_texts=cache_texts)
            out.update(row)
            out["output"] = row["heuristic_cause"]
        rows.append(row)
    metrics = summarize(rows)
    logger.finalize(metrics, notes="smoke test" if cfg.smoke_test else None)
    print(f"Artifacts: {logger.dir}")
    print(json.dumps(metrics, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
