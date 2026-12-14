"""
Calibrate ``tau_gate`` for Retrieval Gate v2 (Phase 5; $0: no LLM call, read-only Neo4j).

The gate score of a question is exactly what the Tutor computes under ``GRAPHMASAL_RETRIEVAL_GATE=v2``
(``src.retrieval.tutor_retrieval.retrieve_for_tutor_v2`` with the real ``HybridRetriever``, MiniLM and
the sigmoid-calibrated ms-marco cross-encoder), scored with ``enforce_gate=False`` so every candidate
is logged. The tutor code is called unchanged; only the connection is wrapped.

Questions (dev only; the Phase 4 router ``test`` split and the RAGAS ``test`` split are never read
into the calibration set, and a test qid inside a dev split fails the run):

* router ``train`` + ``val`` items of all 7 domains;
* RAGAS ``val`` items of all 7 domains (labelled ``retrieve``: they are questions).

A dev item whose text equals a test item of the other source (the router and RAGAS sets share a few
questions) is excluded and listed in the run's config and metrics.

Slices:

* ``in_retrieve``  in-domain (dl/db/bio/net/qc) ``retrieve`` questions: the gate should pass;
* ``in_diagnose``  in-domain ``diagnose`` turns (a student statement), scored on the raw text. In the
  Tutor the gate is enforced on such a turn only when the Diagnoser resolves no affected concept
  (``query_source == "user_input"``); this slice measures that worst case;
* ``ood``          os/api questions of either label: the gate should abstain.

Tuning rule (fixed before the run): among candidate thresholds (midpoints between consecutive distinct
scores of ``in_retrieve`` and ``ood``), pick the one that maximises Youden's J = pass rate on
``in_retrieve`` - pass rate on ``ood`` (pass = score >= tau); ties go to the lowest tau (fewer false
abstentions). ``in_diagnose`` is reported, never tuned on. Rates on these dev items are in-sample.

Connection: every query runs through ``session.execute_read`` in a READ-access session, and a Cypher
write keyword is refused before it is sent, so the run cannot change the graph.

Usage:
    uv run python -m eval.calibrate_retrieval_gate --smoke-test --seed 42
    uv run python -m eval.calibrate_retrieval_gate --seed 42            # writes the draft thresholds file
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import statistics
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from eval.config import ARTIFACTS_DIR, REPO_ROOT, add_common_args, make_run_config, set_global_seed
from eval.logger import RunLogger

RAGAS_SPLIT = REPO_ROOT / "eval" / "splits" / "ragas_split_s42.json"
DEFAULT_OUT = REPO_ROOT / "eval" / "thresholds" / "retrieval_gate_v2.json"
OOD_DOMAINS = ("os", "api")
# Concept.domain values in Aura (seed_all_curricula.CURRICULA[key]["domain"]; checked in tests).
DOMAIN_NAMES = {"dl": "Deep Learning", "db": "Database Systems", "bio": "Molecular Genetics",
                "qc": "Quantum Computing", "net": "Computer Networks"}
SLICES = ("in_retrieve", "in_diagnose", "ood")
# A student id with no Student node: mastery 0 everywhere, as for a new student. Only read.
CALIBRATION_STUDENT_ID = "calib_gate_v2_no_student"
AURA_BASELINE = "aura_snapshot-20261214-153559-1a39616-s42"
TUNING_RULE = ("max Youden J = P(pass | in_retrieve) - P(pass | ood), pass = gate_score >= tau; "
               "candidates = midpoints between consecutive distinct scores; ties -> lowest tau")


# --------------------------------------------------------------------------- #
# Calibration items
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class CalibItem:
    qid: str
    source: str        # "router" | "ragas"
    split: str         # "train" | "val"
    domain: str
    label: str         # "retrieve" | "diagnose"
    slice: str
    text: str


def slice_of(domain: str, label: str) -> str:
    if domain in OOD_DOMAINS:
        return "ood"
    return "in_retrieve" if label == "retrieve" else "in_diagnose"


def _norm(text: str) -> str:
    return " ".join(text.lower().split())


def _ragas_items(ragas_split: dict[str, Any], which: str) -> list[tuple[str, str, str]]:
    """(qid, domain, question) of one RAGAS split."""
    out = []
    for domain, spec in sorted(ragas_split["domains"].items()):
        data = json.loads((REPO_ROOT / spec["path"]).read_text(encoding="utf-8"))
        out += [(f"ragas:{domain}:{i}", domain, data[i]["question"]) for i in spec[which]]
    return out


def calibration_set(router_split: dict[str, Any], ragas_split: dict[str, Any]
                    ) -> tuple[list[CalibItem], list[dict[str, str]]]:
    """Dev items only, in a fixed order, plus the dev items excluded because their text equals a
    test item of the other source (the router and RAGAS sets share a few questions: such a text is a
    test item and is dropped). A test qid inside a dev split is an error, not an exclusion."""
    from eval.router_splits import router_items

    items = [CalibItem(f"router:{it.qid}", "router", it.split, it.domain, it.label,
                       slice_of(it.domain, it.label), it.text)
             for it in router_items(router_split, ("train", "val"))]
    items += [CalibItem(qid, "ragas", "val", domain, "retrieve", slice_of(domain, "retrieve"), text)
              for qid, domain, text in _ragas_items(ragas_split, "val")]

    router_test = [(f"router:{it.qid}", it.text) for it in router_items(router_split, "test")]
    test = router_test + [(qid, text) for qid, _, text in _ragas_items(ragas_split, "test")]
    test_qids = {qid for qid, _ in test}
    leaked = [it.qid for it in items if it.qid in test_qids]
    if leaked:
        raise RuntimeError(f"calibration set contains test items or test texts: {leaked}")
    if any(it.split not in ("train", "val") for it in items):
        raise RuntimeError("calibration set contains a non-dev split")
    if len({it.qid for it in items}) != len(items):
        raise RuntimeError("duplicate qids in the calibration set")

    test_text_qid = {}
    for qid, text in test:
        test_text_qid.setdefault(_norm(text), qid)
    excluded = [{"qid": it.qid, "equals_test_item": test_text_qid[_norm(it.text)], "text": it.text}
                for it in items if _norm(it.text) in test_text_qid]
    drop = {e["qid"] for e in excluded}
    kept = [it for it in items if it.qid not in drop]
    if any(_norm(it.text) in test_text_qid for it in kept):  # pragma: no cover - defensive
        raise RuntimeError("calibration set contains test items or test texts")
    return kept, excluded


def calibration_items(router_split: dict[str, Any], ragas_split: dict[str, Any]) -> list[CalibItem]:
    return calibration_set(router_split, ragas_split)[0]


def split_hash(items: Iterable[CalibItem]) -> str:
    """sha256 over the sorted (qid, slice, text) triples: identifies the exact calibration set."""
    payload = json.dumps(sorted((it.qid, it.slice, it.text) for it in items), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def smoke_subset(items: Sequence[CalibItem], n: int = 10) -> list[CalibItem]:
    """Round-robin over the slices so a smoke run has both classes."""
    by_slice = {s: [it for it in items if it.slice == s] for s in SLICES}
    out: list[CalibItem] = []
    while len(out) < n and any(by_slice.values()):
        for s in SLICES:
            if by_slice[s] and len(out) < n:
                out.append(by_slice[s].pop(0))
    return out


# --------------------------------------------------------------------------- #
# Threshold selection and metrics
# --------------------------------------------------------------------------- #

def candidate_thresholds(scores: Iterable[float]) -> list[float]:
    vals = sorted(set(float(s) for s in scores))
    return [(a + b) / 2 for a, b in zip(vals, vals[1:])]


def pass_rate(scores: Sequence[float], tau: float) -> float:
    return sum(s >= tau for s in scores) / len(scores) if scores else float("nan")


def tune_tau(pos: Sequence[float], neg: Sequence[float]) -> dict[str, Any]:
    """Youden-J threshold between ``pos`` (should pass) and ``neg`` (should abstain); ties -> lowest tau."""
    if not pos or not neg:
        raise ValueError("tuning needs scores from both classes")
    cands = [t for t in candidate_thresholds(list(pos) + list(neg)) if 0.0 < t < 1.0]
    if not cands:
        raise ValueError("no candidate threshold strictly inside (0, 1)")
    best = None
    for t in cands:  # ascending, so a strict '>' keeps the lowest tau among ties
        j = pass_rate(pos, t) - pass_rate(neg, t)
        if best is None or j > best[1] + 1e-12:
            best = (t, j)
    tau, j = best
    n_ties = sum(1 for t in cands if abs((pass_rate(pos, t) - pass_rate(neg, t)) - j) <= 1e-12)
    return {"tau_gate": tau, "youden_j": j, "n_candidates": len(cands), "n_tied_candidates": n_ties}


def wilson(k: int, n: int, z: float = 1.959963984540054) -> tuple[float, float] | None:
    if n == 0:
        return None
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, c - h), min(1.0, c + h))


def slice_report(scores: Sequence[float], tau: float, *, should_pass: bool) -> dict[str, Any]:
    n = len(scores)
    k_abstain = sum(s < tau for s in scores)
    ci = wilson(k_abstain, n)
    return {"n": n, "abstain": k_abstain, "abstention_rate": (k_abstain / n) if n else None,
            "abstention_ci95": [round(ci[0], 4), round(ci[1], 4)] if ci else None,
            "error_kind": "false_abstention" if should_pass else "false_pass (1 - recall)",
            "score_median": statistics.median(scores) if scores else None,
            "score_min": min(scores) if scores else None}


def summarize(records: Sequence[dict[str, Any]], tau: float) -> dict[str, Any]:
    by_slice = {s: [r for r in records if r["slice"] == s] for s in SLICES}
    out: dict[str, Any] = {}
    for s, recs in by_slice.items():
        rep = slice_report([r["gate_score"] for r in recs], tau, should_pass=(s != "ood"))
        rep["by_domain"] = {d: slice_report([r["gate_score"] for r in recs if r["domain"] == d], tau,
                                            should_pass=(s != "ood"))
                            for d in sorted({r["domain"] for r in recs})}
        if s != "ood":
            rep["top_concept_domain_match"] = (sum(r["gate_domain"] == DOMAIN_NAMES.get(r["domain"])
                                                   for r in recs) / len(recs) if recs else None)
        else:
            rep["routed_to_domain"] = {d: sum(r["gate_domain"] == d for r in recs)
                                       for d in sorted({str(r["gate_domain"]) for r in recs})}
        out[s] = rep
    return out


def sweep(records: Sequence[dict[str, Any]], taus: Sequence[float]) -> list[dict[str, Any]]:
    """Abstention per slice at a few reference thresholds (information only; not a decision rule)."""
    rows = []
    for t in taus:
        row = {"tau": t}
        for s in SLICES:
            sc = [r["gate_score"] for r in records if r["slice"] == s]
            row[f"{s}_abstention"] = (1 - pass_rate(sc, t)) if sc else None
        rows.append(row)
    return rows


# --------------------------------------------------------------------------- #
# Read-only connection
# --------------------------------------------------------------------------- #

_WRITE_RE = re.compile(r"\b(CREATE|MERGE|SET|DELETE|DETACH|REMOVE|DROP|LOAD\s+CSV|FOREACH)\b", re.IGNORECASE)
_WRITE_PROC_RE = re.compile(r"\b(apoc\.(create|merge|refactor|periodic)|db\.create|gds\.[\w.]*\.write)", re.IGNORECASE)


class ReadOnlyConnection:
    """``Neo4jConnection.query``-compatible wrapper: READ-access session, ``execute_read``, and a
    refusal of any Cypher that looks like a write. Errors raise (the frozen db layer returns None)."""

    def __init__(self, driver, database: str | None = None):
        self._driver = driver
        self._database = database
        self.n_queries = 0

    @staticmethod
    def check_read_only(cypher: str) -> None:
        if _WRITE_RE.search(cypher) or _WRITE_PROC_RE.search(cypher):
            raise PermissionError(f"refusing a write query on the read-only calibration connection: {cypher[:120]!r}")

    def query(self, cypher: str, parameters: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        from neo4j import READ_ACCESS

        self.check_read_only(cypher)
        kwargs = {"default_access_mode": READ_ACCESS}
        if self._database:
            kwargs["database"] = self._database
        with self._driver.session(**kwargs) as session:
            rows = session.execute_read(lambda tx: [r.data() for r in tx.run(cypher, parameters or {})])
        self.n_queries += 1
        return rows

    def close(self) -> None:
        self._driver.close()


# --------------------------------------------------------------------------- #
# Scoring
# --------------------------------------------------------------------------- #

def score_item(conn, item: CalibItem, *, retriever, encode: Callable, scorer: Callable) -> dict[str, Any]:
    from src.retrieval.tutor_retrieval import retrieve_for_tutor_v2

    r = retrieve_for_tutor_v2(conn, item.text, CALIBRATION_STUDENT_ID, retriever=retriever, encode=encode,
                              scorer=scorer, tau_gate=0.5, enforce_gate=False)
    best_chunk = max(((k, v) for k, v in r.scores.items() if k.startswith("chunk:")), key=lambda kv: kv[1],
                     default=(None, None))
    best_card = max(((k, v) for k, v in r.scores.items() if k.startswith("concept:")), key=lambda kv: kv[1],
                    default=(None, None))
    return {"gate_score": float(r.gate_score) if r.gate_score is not None else 0.0,
            "gate_score_missing": r.gate_score is None, "gate_domain": r.domain,
            "concept_ids": r.concept_ids, "dropped_concept_ids": r.dropped_concept_ids,
            "chunk_ids": r.chunk_ids, "scores": {k: round(v, 6) for k, v in r.scores.items()},
            "best_chunk": best_chunk[0], "best_chunk_score": best_chunk[1],
            "best_card": best_card[0], "best_card_score": best_card[1], "warnings": r.warnings}


def thresholds_doc(*, tau: dict[str, Any], run_id: str, shash: str, n: dict[str, int], git_sha: str,
                   git_dirty: bool | None, metrics: dict[str, Any], scorer_model: str,
                   full_run: bool = True) -> dict[str, Any]:
    return {
        "tau_gate": tau["tau_gate"],
        "tuned_on": "dev",
        "calibration_run_id": run_id,
        "split_hash": shash,
        # "calibrated" only for a full run (no smoke/max-samples) from a clean tree; anything else is a draft.
        "status": "calibrated" if (git_dirty is False and full_run) else "draft",
        "rule": TUNING_RULE,
        "youden_j_dev": tau["youden_j"],
        "n_by_slice": n,
        "dev_abstention": {s: {"rate": metrics[s]["abstention_rate"], "ci95": metrics[s]["abstention_ci95"]}
                           for s in SLICES},
        "gate_score": "max sigmoid(ms-marco logit) over kept concept cards and top domain excerpts",
        "scorer_model": scorer_model,
        "aura_baseline": AURA_BASELINE,
        "dev_sources": "router train+val (Phase 4 split s42), RAGAS val (ragas_split_s42); no test item",
        "git_sha": git_sha,
        "git_dirty": git_dirty,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_common_args(p)
    p.add_argument("--artifacts-root", type=Path, default=ARTIFACTS_DIR)
    p.add_argument("--out", type=Path, default=DEFAULT_OUT, help="draft thresholds file (full runs only)")
    p.add_argument("--no-write-thresholds", action="store_true", help="do not write --out")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    set_global_seed(args.seed)

    from eval.router_splits import load_router_split

    all_items, excluded = calibration_set(load_router_split(42), json.loads(RAGAS_SPLIT.read_text(encoding="utf-8")))
    items = smoke_subset(all_items) if args.smoke_test else all_items
    if args.max_samples and not args.smoke_test:
        items = smoke_subset(all_items, args.max_samples)
    shash = split_hash(items)
    n_by_slice = {s: sum(it.slice == s for it in items) for s in SLICES}

    from dotenv import load_dotenv
    from neo4j import GraphDatabase

    load_dotenv(REPO_ROOT / ".env", override=False)
    driver = GraphDatabase.driver(os.environ["NEO4J_URI"], auth=(os.environ["NEO4J_USERNAME"], os.environ["NEO4J_PASSWORD"]))
    conn = ReadOnlyConnection(driver)

    from src.retrieval.cross_encoder import DEFAULT_CROSS_ENCODER, CrossEncoderScorer
    from src.retrieval.hybrid import HybridRetriever
    from src.retrieval.tutor_retrieval import default_encode

    ce = CrossEncoderScorer()
    scorer = lambda q, t: ce.score(q, t, purpose="gate_calibration")  # noqa: E731
    retriever = HybridRetriever(conn)

    cfg = make_run_config("gate_calibration", args, n_items=len(items), split_hash=shash, n_by_slice=n_by_slice,
                          student_id=CALIBRATION_STUDENT_ID, aura_baseline=AURA_BASELINE)
    logger = RunLogger(cfg, root=args.artifacts_root, extra_config={
        "items": [it.qid for it in items], "excluded_test_text_duplicates": excluded,
        "tuning_rule": TUNING_RULE, "scorer_model": DEFAULT_CROSS_ENCODER,
        "connection": "READ_ACCESS session + execute_read; write keywords refused"})
    records: list[dict[str, Any]] = []
    try:
        for it in items:
            with logger.sample(it.qid, reraise=True, input=it.text, expected="pass" if it.slice != "ood" else "abstain",
                               source=it.source, split=it.split, domain=it.domain, label=it.label,
                               slice=it.slice) as rec:
                res = score_item(conn, it, retriever=retriever, encode=default_encode, scorer=scorer)
                rec.update(res)
                rec["retrieved_ids"] = res["concept_ids"] + res["chunk_ids"]
                rec["output"] = res["gate_score"]
                records.append(dict(rec))
    finally:
        conn.close()

    pos = [r["gate_score"] for r in records if r["slice"] == "in_retrieve"]
    neg = [r["gate_score"] for r in records if r["slice"] == "ood"]
    tau = tune_tau(pos, neg)
    by_slice = summarize(records, tau["tau_gate"])
    metrics = {"tuning": tau, "rule": TUNING_RULE, "split_hash": shash, "n_by_slice": n_by_slice,
               "by_slice": by_slice, "n_neo4j_read_queries": conn.n_queries,
               "excluded_test_text_duplicates": [e["qid"] for e in excluded],
               "n_missing_gate_score": sum(r["gate_score_missing"] for r in records),
               "n_with_warnings": sum(bool(r["warnings"]) for r in records),
               "sweep": sweep(records, [0.05, 0.1, 0.2, 0.3, 0.3524, 0.4, 0.5, tau["tau_gate"]]),
               "in_sample_note": "rates are on the dev items tau was tuned on (optimistic for in_retrieve/ood)"}
    full_run = not args.smoke_test and not args.max_samples
    doc = thresholds_doc(tau=tau, run_id=cfg.run_id, shash=shash, n=n_by_slice, git_sha=cfg.git_sha,
                         git_dirty=cfg.git_dirty, metrics=by_slice, scorer_model=DEFAULT_CROSS_ENCODER,
                         full_run=full_run)
    (logger.dir / "retrieval_gate_v2.thresholds.json").write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    wrote = None
    if full_run and not args.no_write_thresholds:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
        wrote = str(args.out)
    logger.finalize(metrics, notes=("smoke test" if cfg.smoke_test else None))
    print(f"Artifacts: {logger.dir}")
    print(f"Thresholds file written: {wrote}")
    print(json.dumps({"tuning": tau, "by_slice": {s: {k: v for k, v in rep.items() if k != "by_domain"}
                                                  for s, rep in by_slice.items()}}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
