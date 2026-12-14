"""
Phase 5 evaluation dataset: schema, deterministic split, gold-chunk verification and dedup guard.

Dataset: ``eval/datasets/phase5_eval_v1.jsonl`` (one item per line, 150 items).

* (a) ``retrieve``  in-domain questions (dl/db/bio/net/qc, 12 each), each anchored to gold chunks of
  the post-apply Aura graph (``aura_snapshot-20261214-153559``) by id and content SHA-256;
* (b) ``diagnose``  in-domain misconception statements (10 per domain) with a ``misconception`` block
  whose ``false_claim`` is an exact span of ``user_input`` (``src.retrieval.crag.student_claim_stance``
  audits it at $0); ``gold_chunk_ids`` here are the chunks that support the correction;
* (c) ``ood``       os/api items (20 each: 10 questions, 10 misconception statements), not covered by
  the corpus; an item whose topic shares a term or mechanism with the corpus is tagged ``boundary``.

Items were written from chunk text read from Aura (read-only), never by running the Tutor, Retriever,
Gate, Router or CRAG on them. This module only checks them; it never selects items by system output.

Split: per stratum (domain, group, style), items sorted by qid are shuffled with
``random.Random(f"phase5-split:{seed}:{domain}:{group}:{style}")`` and the first ``n_val`` go to val:
retrieve 4/12, diagnose 4/10, each OOD style 4/10, giving 56 val / 94 test.

Gold chunks: ``eval/datasets/phase5_chunk_index.json`` holds every chunk id, domain and content
SHA-256 (no text) exported read-only from Aura, after checking that the per-domain content hashes
equal those recorded in the snapshot. ``validate`` checks every gold id and hash against it (and
against live Aura, read-only, with ``--aura``).

Dedup: MiniLM (all-MiniLM-L6-v2) cosine of every item against all router items (train/val/test) and
all RAGAS items (val/test); an item at or above 0.75 is rejected. difflib ratio is recorded too.

Usage:
    uv run python -m eval.phase5_dataset export-chunk-index            # read-only Aura
    uv run python -m eval.phase5_dataset finalize --seed 42 [--aura]   # fills split, hashes, dedup
    uv run python -m eval.phase5_dataset validate --seed 42 [--aura] [--smoke-test]
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import random
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from eval.config import ARTIFACTS_DIR, REPO_ROOT, add_common_args, make_run_config, set_global_seed

DATASET_PATH = REPO_ROOT / "eval" / "datasets" / "phase5_eval_v1.jsonl"
CHUNK_INDEX_PATH = REPO_ROOT / "eval" / "datasets" / "phase5_chunk_index.json"
SNAPSHOT_RUN_ID = "aura_snapshot-20261214-153559-1a39616-s42"
SNAPSHOT_PATH = ARTIFACTS_DIR / SNAPSHOT_RUN_ID / "aura_snapshot.json"
RAGAS_SPLIT = REPO_ROOT / "eval" / "splits" / "ragas_split_s42.json"

IN_DOMAINS = ("dl", "db", "bio", "net", "qc")
OOD_DOMAINS = ("os", "api")
DOMAIN_NAMES = {"dl": "Deep Learning", "db": "Database Systems", "bio": "Molecular Genetics",
                "qc": "Quantum Computing", "net": "Computer Networks"}
GROUPS = ("retrieve", "diagnose", "ood")
STYLES = ("question", "misconception")
# (domain, group, style) -> (n items, n val)
PLAN: dict[tuple[str, str, str], tuple[int, int]] = {
    **{(d, "retrieve", "question"): (12, 4) for d in IN_DOMAINS},
    **{(d, "diagnose", "misconception"): (10, 4) for d in IN_DOMAINS},
    **{(d, "ood", s): (10, 4) for d in OOD_DOMAINS for s in STYLES},
}
EXPECTED_TOTAL = sum(n for n, _ in PLAN.values())           # 150
EXPECTED_VAL = sum(v for _, v in PLAN.values())             # 56
DEDUP_THRESHOLD = 0.75
EMBED_MODEL = "all-MiniLM-L6-v2"
MAX_SHARED_NGRAM = 6          # >= this many consecutive shared words with a gold chunk = verbatim copy
# Concepts with no supporting chunk in the corpus (checked by reading the whole DL corpus, 57 chunks):
# a retrieve item on them has no gold chunk and answerable_from_corpus = false.
CORPUS_GAP_CONCEPTS = frozenset({"dl-regularization"})

REQUIRED = ("qid", "domain", "group", "style", "user_input", "expected_route", "expected_gate",
            "gold_concept_ids", "gold_chunk_ids", "answerable_from_corpus", "reference_answer",
            "misconception", "covered_by_corpus", "boundary", "boundary_note", "provenance")
FINALIZED = ("split", "gold_chunk_sha256", "dedup", "max_shared_ngram_with_gold")
QID_RE = re.compile(r"^p5:(dl|db|bio|net|qc|os|api):(r|d|q|m):\d{2}$")
_QID_KIND = {"retrieve": "r", "diagnose": "d"}


# --------------------------------------------------------------------------- #
# Loading
# --------------------------------------------------------------------------- #

def load_items(path: Path = DATASET_PATH) -> list[dict[str, Any]]:
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


def write_items(items: Sequence[dict[str, Any]], path: Path = DATASET_PATH) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        for it in sorted(items, key=lambda x: x["qid"]):
            fh.write(json.dumps(it, ensure_ascii=False) + "\n")


def load_chunk_index(path: Path = CHUNK_INDEX_PATH) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _norm(text: str) -> str:
    from src.retrieval.crag import _norm as crag_norm

    return crag_norm(text)


# --------------------------------------------------------------------------- #
# Schema
# --------------------------------------------------------------------------- #

def schema_errors(it: dict[str, Any], *, finalized: bool = True) -> list[str]:
    q = it.get("qid", "<no qid>")
    errs = [f"{q}: missing field {k!r}" for k in REQUIRED + (FINALIZED if finalized else ()) if k not in it]
    if errs:
        return errs
    dom, grp, sty = it["domain"], it["group"], it["style"]
    if not QID_RE.match(q):
        errs.append(f"{q}: qid does not match {QID_RE.pattern}")
    if grp not in GROUPS or sty not in STYLES:
        errs.append(f"{q}: unknown group/style {grp!r}/{sty!r}")
        return errs
    if (dom, grp, sty) not in PLAN:
        errs.append(f"{q}: (domain, group, style) = {(dom, grp, sty)} is not in the plan")
    kind = q.split(":")[2] if QID_RE.match(q) else None
    if grp in _QID_KIND and kind != _QID_KIND[grp]:
        errs.append(f"{q}: qid kind {kind!r} does not match group {grp!r}")
    if grp == "ood" and kind != ("q" if sty == "question" else "m"):
        errs.append(f"{q}: qid kind {kind!r} does not match OOD style {sty!r}")
    if not isinstance(it["user_input"], str) or len(it["user_input"].split()) < 5:
        errs.append(f"{q}: user_input must be a string of at least 5 words")
    if it["expected_route"] != ("retrieve" if sty == "question" else "diagnose"):
        errs.append(f"{q}: expected_route {it['expected_route']!r} does not match style {sty!r}")
    if it["expected_gate"] != ("abstain" if grp == "ood" else "pass"):
        errs.append(f"{q}: expected_gate {it['expected_gate']!r} is wrong for group {grp!r}")
    for k in ("gold_concept_ids", "gold_chunk_ids"):
        if not isinstance(it[k], list) or not all(isinstance(x, str) and x for x in it[k]):
            errs.append(f"{q}: {k} must be a list of non-empty strings")
    if not isinstance(it["boundary"], bool):
        errs.append(f"{q}: boundary must be a bool")
    if it["boundary"] and not (isinstance(it["boundary_note"], str) and it["boundary_note"].strip()):
        errs.append(f"{q}: a boundary item needs a boundary_note")
    if not it["boundary"] and it["boundary_note"] is not None:
        errs.append(f"{q}: boundary_note must be null when boundary is false")

    if grp == "ood":
        if dom not in OOD_DOMAINS:
            errs.append(f"{q}: OOD item in domain {dom!r}")
        if it["gold_concept_ids"] or it["gold_chunk_ids"]:
            errs.append(f"{q}: OOD items have no gold concepts or chunks")
        if it["covered_by_corpus"] is not False or it["answerable_from_corpus"] is not False:
            errs.append(f"{q}: OOD items need covered_by_corpus = answerable_from_corpus = false")
    else:
        if dom not in IN_DOMAINS:
            errs.append(f"{q}: in-domain item in domain {dom!r}")
        if it["boundary"]:
            errs.append(f"{q}: only OOD items can be boundary items")
        if len(it["gold_concept_ids"]) < 1:
            errs.append(f"{q}: needs at least one gold_concept_id")
        if it["covered_by_corpus"] is not True:
            errs.append(f"{q}: in-domain items need covered_by_corpus = true (the concept is in the graph)")
        if not all(c.startswith(dom + "-") for c in it["gold_concept_ids"]):
            errs.append(f"{q}: gold concepts must belong to domain {dom!r}")
        gap = set(it["gold_concept_ids"]) & CORPUS_GAP_CONCEPTS
        if grp == "retrieve":
            if not (isinstance(it["reference_answer"], str) and it["reference_answer"].strip()):
                errs.append(f"{q}: retrieve items need a reference_answer")
            if gap:
                if it["gold_chunk_ids"] or it["answerable_from_corpus"] is not False:
                    errs.append(f"{q}: a corpus-gap item has no gold chunk and answerable_from_corpus = false")
            elif not it["gold_chunk_ids"] or it["answerable_from_corpus"] is not True:
                errs.append(f"{q}: retrieve items need gold_chunk_ids and answerable_from_corpus = true")
        if grp == "diagnose" and it["answerable_from_corpus"] is not bool(it["gold_chunk_ids"]):
            errs.append(f"{q}: answerable_from_corpus must be true exactly when correction chunks are given")

    m = it["misconception"]
    if sty == "misconception":
        if not isinstance(m, dict) or not {"false_claim", "correct_claim", "concept_id"} <= set(m):
            errs.append(f"{q}: misconception block needs false_claim, correct_claim and concept_id")
        else:
            if not (isinstance(m["false_claim"], str) and len(m["false_claim"].split()) >= 3):
                errs.append(f"{q}: false_claim must have at least 3 words")
            elif _norm(m["false_claim"]) not in _norm(it["user_input"]):
                errs.append(f"{q}: false_claim is not an exact span of user_input (student_claim_stance needs it)")
            if not (isinstance(m["correct_claim"], str) and m["correct_claim"].strip()):
                errs.append(f"{q}: correct_claim is empty")
            if grp == "ood":
                if m["concept_id"] is not None:
                    errs.append(f"{q}: an OOD misconception has concept_id null")
            elif m["concept_id"] not in it["gold_concept_ids"]:
                errs.append(f"{q}: misconception.concept_id must be one of gold_concept_ids")
            if grp == "diagnose" and it["reference_answer"] != m.get("correct_claim"):
                errs.append(f"{q}: a diagnose item's reference_answer is its correct_claim")
    elif m is not None:
        errs.append(f"{q}: questions have misconception = null")
    if grp == "ood" and it["reference_answer"] is not None:
        errs.append(f"{q}: OOD items have reference_answer = null")

    prov = it["provenance"]
    if not isinstance(prov, dict) or prov.get("snapshot") != SNAPSHOT_RUN_ID or not prov.get("author"):
        errs.append(f"{q}: provenance needs author and snapshot = {SNAPSHOT_RUN_ID}")
    return errs


# --------------------------------------------------------------------------- #
# Split, counts, concepts
# --------------------------------------------------------------------------- #

def stratum(it: dict[str, Any]) -> tuple[str, str, str]:
    return (it["domain"], it["group"], it["style"])


def assign_splits(items: Sequence[dict[str, Any]], seed: int = 42) -> dict[str, str]:
    by: dict[tuple[str, str, str], list[str]] = defaultdict(list)
    for it in items:
        by[stratum(it)].append(it["qid"])
    out: dict[str, str] = {}
    for key, qids in by.items():
        qids = sorted(qids)
        random.Random(f"phase5-split:{seed}:{key[0]}:{key[1]}:{key[2]}").shuffle(qids)
        n_val = PLAN.get(key, (0, 0))[1]
        out.update({q: ("val" if i < n_val else "test") for i, q in enumerate(qids)})
    return out


def count_errors(items: Sequence[dict[str, Any]], seed: int = 42) -> list[str]:
    errs = []
    qids = [it["qid"] for it in items]
    dup = [q for q, n in Counter(qids).items() if n > 1]
    if dup:
        errs.append(f"duplicate qids: {dup}")
    have = Counter(stratum(it) for it in items)
    for key, (n, _) in PLAN.items():
        if have.get(key, 0) != n:
            errs.append(f"stratum {key}: {have.get(key, 0)} items, plan says {n}")
    extra = set(have) - set(PLAN)
    if extra:
        errs.append(f"strata outside the plan: {sorted(extra)}")
    splits = assign_splits(items, seed)
    for it in items:
        if it.get("split") != splits[it["qid"]]:
            errs.append(f"{it['qid']}: split {it.get('split')!r} != deterministic split {splits[it['qid']]!r}")
    by_split = Counter(splits.values())
    if len(items) == EXPECTED_TOTAL and (by_split["val"], by_split["test"]) != (EXPECTED_VAL, EXPECTED_TOTAL - EXPECTED_VAL):
        errs.append(f"split sizes {dict(by_split)} != {EXPECTED_VAL} val / {EXPECTED_TOTAL - EXPECTED_VAL} test")
    for key, (_, n_val) in PLAN.items():
        got = sum(1 for it in items if stratum(it) == key and splits[it["qid"]] == "val")
        if have.get(key) and got != n_val:
            errs.append(f"stratum {key}: {got} val items, plan says {n_val}")
    return errs


def concept_coverage(items: Sequence[dict[str, Any]], concept_ids: Iterable[str]) -> dict[str, Any]:
    concepts = sorted(concept_ids)
    out: dict[str, Any] = {}
    for grp in ("retrieve", "diagnose"):
        seen = Counter(c for it in items if it["group"] == grp for c in it["gold_concept_ids"])
        out[grp] = {"covered": sum(1 for c in concepts if seen[c]), "of": len(concepts),
                    "missing": [c for c in concepts if not seen[c]]}
    gold_backed = {c for it in items if it["group"] == "retrieve" and it["gold_chunk_ids"] for c in it["gold_concept_ids"]}
    out["retrieve_with_gold_chunk"] = {"covered": sum(1 for c in concepts if c in gold_backed), "of": len(concepts),
                                       "missing": [c for c in concepts if c not in gold_backed]}
    unknown = sorted({c for it in items for c in it["gold_concept_ids"]} - set(concepts))
    out["unknown_concept_ids"] = unknown
    return out


def coverage_errors(cov: dict[str, Any]) -> list[str]:
    errs = []
    if cov["unknown_concept_ids"]:
        errs.append(f"gold_concept_ids not in the graph: {cov['unknown_concept_ids']}")
    if cov["retrieve"]["missing"]:
        errs.append(f"retrieve items miss concepts: {cov['retrieve']['missing']}")
    if set(cov["retrieve_with_gold_chunk"]["missing"]) - CORPUS_GAP_CONCEPTS:
        errs.append(f"concepts without a gold-chunk retrieve item: {cov['retrieve_with_gold_chunk']['missing']}")
    return errs


# --------------------------------------------------------------------------- #
# Gold chunks
# --------------------------------------------------------------------------- #

def sha256_text(text: str | None) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def snapshot_chunk_hash(rows: Sequence[tuple[str, str]]) -> str:
    """Per-domain chunk content hash exactly as scripts/aura_snapshot.py computes it (rows sorted by id)."""
    return hashlib.sha256("\n".join(f"{cid}|{content}" for cid, content in sorted(rows)).encode("utf-8")).hexdigest()


def gold_errors(items: Sequence[dict[str, Any]], index: dict[str, Any]) -> list[str]:
    chunks = index["chunks"]
    errs = []
    for it in items:
        q = it["qid"]
        want_domain = DOMAIN_NAMES.get(it["domain"])
        for cid in it["gold_chunk_ids"]:
            entry = chunks.get(cid)
            if entry is None:
                errs.append(f"{q}: gold chunk {cid} is not in the snapshot index")
                continue
            if entry["domain"] != want_domain:
                errs.append(f"{q}: gold chunk {cid} is in {entry['domain']!r}, not {want_domain!r}")
            if it.get("gold_chunk_sha256", {}).get(cid) != entry["sha256"]:
                errs.append(f"{q}: gold chunk {cid} hash does not match the snapshot index")
        if set(it.get("gold_chunk_sha256", {})) != set(it["gold_chunk_ids"]):
            errs.append(f"{q}: gold_chunk_sha256 keys != gold_chunk_ids")
        concept_domain = index.get("concepts", {})
        for c in it["gold_concept_ids"]:
            if c in concept_domain and concept_domain[c] != want_domain:
                errs.append(f"{q}: concept {c} is in {concept_domain[c]!r}, not {want_domain!r}")
    return errs


def index_vs_snapshot_errors(index: dict[str, Any], snapshot: dict[str, Any]) -> list[str]:
    doms = (snapshot.get("snapshot") or snapshot)["domains"]
    errs = []
    for dom, rec in index["domain_chunk_content_sha256"].items():
        if doms.get(dom, {}).get("chunk_content_sha256") != rec:
            errs.append(f"index domain {dom!r}: chunk content hash differs from the snapshot")
        n = sum(1 for c in index["chunks"].values() if c["domain"] == dom)
        if doms.get(dom, {}).get("chunks") != n:
            errs.append(f"index domain {dom!r}: {n} chunks, snapshot has {doms.get(dom, {}).get('chunks')}")
    return errs


def shared_ngram(a: str, b: str) -> int:
    """Longest run of consecutive words shared by a and b (lower-cased, punctuation stripped)."""
    wa = re.findall(r"[a-z0-9]+", a.lower())
    wb = re.findall(r"[a-z0-9]+", b.lower())
    best = 0
    prev = [0] * (len(wb) + 1)
    for x in wa:
        cur = [0] * (len(wb) + 1)
        for j, y in enumerate(wb, 1):
            if x == y:
                cur[j] = prev[j - 1] + 1
                best = max(best, cur[j])
        prev = cur
    return best


# --------------------------------------------------------------------------- #
# Dedup
# --------------------------------------------------------------------------- #

def reference_texts() -> list[tuple[str, str]]:
    """Every router item (train/val/test) and every RAGAS item in the split (val/test)."""
    from eval.router_splits import load_router_split, router_items

    refs = [(f"router:{it.qid}", it.text) for it in router_items(load_router_split(42), ("train", "val", "test"))]
    rs = json.loads(RAGAS_SPLIT.read_text(encoding="utf-8"))
    for dom, spec in sorted(rs["domains"].items()):
        data = json.loads((REPO_ROOT / spec["path"]).read_text(encoding="utf-8"))
        refs += [(f"ragas:{dom}:{i}", data[i]["question"]) for i in sorted(spec["val"] + spec["test"])]
    return refs


def cached_encoder(use_cache: bool = True) -> Callable[[Sequence[str]], list[list[float]]]:
    """MiniLM sentence embeddings, unit-normalised, cached on disk by text hash (eval/cache/)."""
    from eval.cache import JSONDiskCache

    cache = JSONDiskCache("phase5_dedup_minilm", enabled=use_cache)
    model = None

    def encode(texts: Sequence[str]) -> list[list[float]]:
        nonlocal model
        out = []
        for t in texts:
            def compute(t=t):
                nonlocal model
                if model is None:
                    from sentence_transformers import SentenceTransformer

                    model = SentenceTransformer(EMBED_MODEL)
                return [float(x) for x in model.encode(t, normalize_embeddings=True)]
            vec, _ = cache.get_or_compute({"model": EMBED_MODEL, "normalize": True, "text": t}, compute)
            out.append(vec)
        return out

    return encode


def _cos(a: Sequence[float], b: Sequence[float]) -> float:
    return float(sum(x * y for x, y in zip(a, b)))


def dedup_records(items: Sequence[dict[str, Any]], refs: Sequence[tuple[str, str]],
                  encode: Callable[[Sequence[str]], list[list[float]]]) -> dict[str, dict[str, Any]]:
    """Nearest prior item per draft item by cosine (vectors are unit-normalised) and by difflib."""
    ref_vecs = encode([t for _, t in refs])
    item_vecs = encode([it["user_input"] for it in items])
    out = {}
    for it, v in zip(items, item_vecs):
        sims = [_cos(v, r) for r in ref_vecs]
        k = max(range(len(refs)), key=lambda i: (sims[i], refs[i][0]))
        ratios = [difflib.SequenceMatcher(None, it["user_input"].lower(), t.lower()).ratio() for _, t in refs]
        kd = max(range(len(refs)), key=lambda i: (ratios[i], refs[i][0]))
        out[it["qid"]] = {"model": EMBED_MODEL, "nearest_qid": refs[k][0], "cosine": round(sims[k], 4),
                          "difflib_nearest_qid": refs[kd][0], "difflib_ratio": round(ratios[kd], 4)}
    return out


def dedup_errors(items: Sequence[dict[str, Any]], threshold: float = DEDUP_THRESHOLD) -> list[str]:
    errs = []
    for it in items:
        d = it.get("dedup") or {}
        if not isinstance(d.get("cosine"), (int, float)):
            errs.append(f"{it['qid']}: no dedup record")
        elif d["cosine"] >= threshold:
            errs.append(f"{it['qid']}: cosine {d['cosine']:.3f} >= {threshold} with {d['nearest_qid']}")
        if isinstance(d.get("difflib_ratio"), (int, float)) and d["difflib_ratio"] >= threshold:
            errs.append(f"{it['qid']}: difflib ratio {d['difflib_ratio']:.3f} >= {threshold} with {d['difflib_nearest_qid']}")
    return errs


def within_set_max(items: Sequence[dict[str, Any]], encode) -> dict[str, Any]:
    vecs = encode([it["user_input"] for it in items])
    best = (0.0, None, None)
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            s = _cos(vecs[i], vecs[j])
            if s > best[0]:
                best = (s, items[i]["qid"], items[j]["qid"])
    return {"max_cosine": round(best[0], 4), "pair": [best[1], best[2]]}


# --------------------------------------------------------------------------- #
# Read-only Aura
# --------------------------------------------------------------------------- #

Q_EXPORT_CHUNKS = "MATCH (ch:PDFChunk) RETURN ch.id AS id, ch.domain AS domain, ch.content AS content ORDER BY id"
Q_EXPORT_CONCEPTS = "MATCH (c:Concept) RETURN c.id AS id, c.domain AS domain ORDER BY id"
Q_GOLD_CONTENT = "UNWIND $ids AS cid MATCH (ch:PDFChunk {id: cid}) RETURN ch.id AS id, ch.domain AS domain, ch.content AS content"


def read_only_connection():
    from dotenv import load_dotenv
    from neo4j import GraphDatabase

    from eval.calibrate_retrieval_gate import ReadOnlyConnection

    load_dotenv(REPO_ROOT / ".env", override=False)
    driver = GraphDatabase.driver(os.environ["NEO4J_URI"], auth=(os.environ["NEO4J_USERNAME"], os.environ["NEO4J_PASSWORD"]))
    return ReadOnlyConnection(driver)


def build_chunk_index(chunk_rows: Sequence[dict], concept_rows: Sequence[dict], snapshot: dict[str, Any]) -> dict[str, Any]:
    by_dom: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for r in chunk_rows:
        by_dom[r["domain"]].append((r["id"], r["content"] or ""))
    index = {
        "snapshot_run_id": SNAPSHOT_RUN_ID,
        "note": "chunk ids, domains and content SHA-256 only (no text); per-domain hashes as in aura_snapshot",
        "domain_chunk_content_sha256": {d: snapshot_chunk_hash(rows) for d, rows in sorted(by_dom.items())},
        "concepts": {r["id"]: r["domain"] for r in sorted(concept_rows, key=lambda r: r["id"])},
        "chunks": {r["id"]: {"domain": r["domain"], "sha256": sha256_text(r["content"]), "chars": len(r["content"] or "")}
                   for r in sorted(chunk_rows, key=lambda r: r["id"])},
    }
    errs = index_vs_snapshot_errors(index, snapshot)
    if errs:
        raise RuntimeError("live Aura does not match the snapshot; refusing to write the index: " + "; ".join(errs))
    return index


# --------------------------------------------------------------------------- #
# Finalize / validate
# --------------------------------------------------------------------------- #

def finalize(items: list[dict[str, Any]], index: dict[str, Any], *, seed: int, encode,
             gold_text: dict[str, str] | None) -> list[dict[str, Any]]:
    """Fill the derived fields: split, gold hashes, dedup record and (with chunk text) the n-gram check."""
    splits = assign_splits(items, seed)
    dd = dedup_records(items, reference_texts(), encode)
    for it in items:
        it["split"] = splits[it["qid"]]
        it["gold_chunk_sha256"] = {c: index["chunks"][c]["sha256"] for c in it["gold_chunk_ids"] if c in index["chunks"]}
        it["dedup"] = dd[it["qid"]]
        if gold_text is not None:
            it["max_shared_ngram_with_gold"] = max((shared_ngram(it["user_input"], gold_text[c])
                                                    for c in it["gold_chunk_ids"]), default=0)
        else:
            it.setdefault("max_shared_ngram_with_gold", None)
    return items


def fetch_gold_text(conn, items: Sequence[dict[str, Any]]) -> dict[str, str]:
    ids = sorted({c for it in items for c in it["gold_chunk_ids"]})
    rows = conn.query(Q_GOLD_CONTENT, {"ids": ids})
    return {r["id"]: r["content"] or "" for r in rows}


def validate(items: Sequence[dict[str, Any]], index: dict[str, Any], *, seed: int,
             snapshot: dict[str, Any] | None = None, gold_text: dict[str, str] | None = None) -> dict[str, Any]:
    errors: list[str] = []
    for it in items:
        errors += schema_errors(it)
    if errors:
        return {"ok": False, "errors": errors}
    errors += count_errors(items, seed)
    cov = concept_coverage(items, index["concepts"])
    errors += coverage_errors(cov)
    errors += gold_errors(items, index)
    if snapshot is not None:
        errors += index_vs_snapshot_errors(index, snapshot)
    errors += dedup_errors(items)
    for it in items:
        n = it.get("max_shared_ngram_with_gold")
        if gold_text is not None:
            n = max((shared_ngram(it["user_input"], gold_text.get(c, "")) for c in it["gold_chunk_ids"]), default=0)
            if gold_text and any(sha256_text(gold_text.get(c)) != it["gold_chunk_sha256"].get(c) for c in it["gold_chunk_ids"]):
                errors.append(f"{it['qid']}: live Aura chunk text does not match the recorded hash")
        if isinstance(n, int) and n >= MAX_SHARED_NGRAM:
            errors.append(f"{it['qid']}: shares {n} consecutive words with a gold chunk (verbatim copy)")
    splits = Counter(it["split"] for it in items)
    table = Counter((it["domain"], it["group"], it["split"]) for it in items)
    return {
        "ok": not errors, "errors": errors, "n_items": len(items),
        "split_sizes": dict(sorted(splits.items())),
        "counts": {f"{d}/{g}": {"val": table[(d, g, "val")], "test": table[(d, g, "test")]}
                   for d in IN_DOMAINS + OOD_DOMAINS for g in GROUPS if table[(d, g, "val")] + table[(d, g, "test")]},
        "concept_coverage": cov,
        "boundary_items": sorted(it["qid"] for it in items if it["boundary"]),
        "corpus_gap_items": sorted(it["qid"] for it in items if it["group"] == "retrieve" and not it["gold_chunk_ids"]),
        "max_prior_cosine": max((it["dedup"]["cosine"], it["qid"], it["dedup"]["nearest_qid"]) for it in items),
        "max_prior_difflib": max((it["dedup"]["difflib_ratio"], it["qid"], it["dedup"]["difflib_nearest_qid"]) for it in items),
        "max_shared_ngram_with_gold": max(((it.get("max_shared_ngram_with_gold") or 0), it["qid"]) for it in items),
        "dataset_sha256": hashlib.sha256("".join(json.dumps(it, ensure_ascii=False) + "\n" for it in
                                                 sorted(items, key=lambda x: x["qid"])).encode("utf-8")).hexdigest(),
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=("export-chunk-index", "finalize", "validate"))
    add_common_args(p)
    p.add_argument("--dataset", type=Path, default=DATASET_PATH)
    p.add_argument("--chunk-index", type=Path, default=CHUNK_INDEX_PATH)
    p.add_argument("--snapshot", type=Path, default=SNAPSHOT_PATH)
    p.add_argument("--aura", action="store_true", help="also read the gold chunk text from Aura (read-only)")
    p.add_argument("--artifacts-root", type=Path, default=ARTIFACTS_DIR)
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    set_global_seed(args.seed)
    snapshot = json.loads(args.snapshot.read_text(encoding="utf-8")) if args.snapshot.exists() else None

    if args.command == "export-chunk-index":
        if snapshot is None:
            raise SystemExit(f"snapshot {args.snapshot} not found")
        conn = read_only_connection()
        try:
            index = build_chunk_index(conn.query(Q_EXPORT_CHUNKS), conn.query(Q_EXPORT_CONCEPTS), snapshot)
        finally:
            conn.close()
        args.chunk_index.parent.mkdir(parents=True, exist_ok=True)
        args.chunk_index.write_text(json.dumps(index, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        print(f"wrote {args.chunk_index}: {len(index['chunks'])} chunks, {len(index['concepts'])} concepts")
        return 0

    items = load_items(args.dataset)
    index = load_chunk_index(args.chunk_index)
    gold_text = None
    if args.aura:
        conn = read_only_connection()
        try:
            gold_text = fetch_gold_text(conn, items)
        finally:
            conn.close()

    if args.command == "finalize":
        items = finalize(items, index, seed=args.seed, encode=cached_encoder(not args.no_cache), gold_text=gold_text)
        write_items(items, args.dataset)
        print(f"finalized {len(items)} items -> {args.dataset}")
        return 0

    from eval.logger import RunLogger

    report = validate(items, index, seed=args.seed, snapshot=snapshot, gold_text=gold_text)
    cfg = make_run_config("phase5_dataset_validate", args, dataset=str(args.dataset), aura=args.aura,
                          snapshot_checked=snapshot is not None)
    logger = RunLogger(cfg, root=args.artifacts_root, dataset_path=args.dataset)
    sample = items[:10] if args.smoke_test else items
    for it in sample:
        errs = [e for e in report["errors"] if e.startswith(it["qid"] + ":")]
        logger.log_sample({"sample_id": it["qid"], "input": it["user_input"], "expected": it["expected_gate"],
                           "output": not errs, "retrieved_ids": it["gold_chunk_ids"], "error": "; ".join(errs) or None,
                           "split": it["split"], "group": it["group"], "domain": it["domain"], "dedup": it["dedup"]})
    if report.get("n_items"):
        report["within_set"] = within_set_max(items, cached_encoder(not args.no_cache))
    logger.finalize(report, notes="smoke test" if cfg.smoke_test else None, quiet=True)
    print(f"Artifacts: {logger.dir}")
    print(json.dumps({k: v for k, v in report.items() if k != "errors"}, indent=1, ensure_ascii=False))
    print(f"errors: {len(report['errors'])}")
    for e in report["errors"][:40]:
        print("  " + e)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
