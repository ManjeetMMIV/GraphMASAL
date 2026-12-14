"""
Read-only snapshot of the curriculum corpus in Neo4j (Phase 5, step 0 and post-ingest verification).

Every query runs in a READ-access session through ``session.execute_read``: the driver routes it as a
read transaction and the server rejects any write. Nothing is created, merged or deleted.

Records, per domain: Concept count and a content hash (id, name, description, prerequisite edges),
PDFDocument and PDFChunk counts, a chunk content hash (id | content, sorted by id) and an embedding
hash, COVERS_CONCEPT link count and relevance-score range. For the domain in ``--detail-domain``
(default Computer Networks) also every chunk id, its document, and every link. Plus the vector
indexes and a cosine-scaling probe:

* ``vector.similarity.cosine`` on fixed vectors (same, orthogonal, opposite);
* the ``pdf_chunk_embedding`` index queried with a stored chunk embedding, its scores compared with
  the client-side cosine of the same vectors (this is the score the seeder's 0.35 floor applied to).

Writes ``eval/artifacts/<run_id>/aura_snapshot.json``. Diff two snapshots with ``--diff A B``.

Usage:
    uv run python scripts/aura_snapshot.py --seed 42
    uv run python scripts/aura_snapshot.py --diff <snapshot_a.json> <snapshot_b.json>
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from eval.config import ARTIFACTS_DIR, add_common_args, make_run_config, set_global_seed  # noqa: E402

Q_CONCEPTS = """
MATCH (c:Concept)
OPTIONAL MATCH (c)-[:IS_PREREQUISITE_FOR]->(d:Concept)
WITH c, collect(d.id) AS unlocks
RETURN c.domain AS domain, c.id AS id, c.name AS name, c.description AS description, unlocks
ORDER BY id
"""
Q_DOCS = "MATCH (d:PDFDocument) RETURN d.domain AS domain, d.id AS id, d.file_name AS file_name, d.sha256 AS sha256 ORDER BY id"
Q_CHUNKS = """
MATCH (ch:PDFChunk)
OPTIONAL MATCH (d:PDFDocument)-[:HAS_CHUNK]->(ch)
RETURN ch.domain AS domain, ch.id AS id, ch.content AS content, ch.embedding AS embedding,
       ch.document_id AS document_id, d.id AS doc_node
ORDER BY id
"""
Q_LINKS = """
MATCH (ch:PDFChunk)-[r:COVERS_CONCEPT]->(c:Concept)
RETURN ch.domain AS chunk_domain, c.domain AS concept_domain, ch.id AS chunk_id, c.id AS concept_id,
       r.relevance_score AS score
ORDER BY chunk_id, concept_id
"""
Q_PREREQ_COUNT = "MATCH ()-[r:IS_PREREQUISITE_FOR]->() RETURN count(r) AS n"
Q_OTHER_LABELS = """
MATCH (n) WHERE NOT (n:Concept OR n:PDFChunk OR n:PDFDocument)
RETURN labels(n) AS labels, count(*) AS n ORDER BY n DESC
"""
Q_EVAL_LEFTOVERS = "MATCH (s:Student) WHERE s.id STARTS WITH 'eval_' RETURN count(s) AS n"
Q_INDEXES = """
SHOW INDEXES YIELD name, type, labelsOrTypes, properties, options, state
WHERE type = 'VECTOR'
RETURN name, labelsOrTypes, properties, state, options
"""
Q_COSINE_FN = """
RETURN vector.similarity.cosine([1.0, 0.0], [1.0, 0.0]) AS same,
       vector.similarity.cosine([1.0, 0.0], [0.0, 1.0]) AS orthogonal,
       vector.similarity.cosine([1.0, 0.0], [-1.0, 0.0]) AS opposite,
       vector.similarity.cosine([1.0, 0.0], [0.6, 0.8]) AS cos_0_6
"""
Q_INDEX_PROBE = """
CALL db.index.vector.queryNodes('pdf_chunk_embedding', $k, $emb)
YIELD node, score
RETURN node.id AS id, node.embedding AS embedding, score
"""


def _sha(rows: list[str]) -> str:
    return hashlib.sha256("\n".join(rows).encode("utf-8")).hexdigest()


def _cos(a, b) -> float:
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    return sum(x * y for x, y in zip(a, b)) / ((na * nb) or 1.0)


def read_all(tx, *, detail_domain: str, probe_k: int) -> dict[str, Any]:
    concepts = [dict(r) for r in tx.run(Q_CONCEPTS)]
    docs = [dict(r) for r in tx.run(Q_DOCS)]
    chunks = [dict(r) for r in tx.run(Q_CHUNKS)]
    links = [dict(r) for r in tx.run(Q_LINKS)]
    out: dict[str, Any] = {
        "prerequisite_edges": tx.run(Q_PREREQ_COUNT).single()["n"],
        "other_labels": [dict(r) for r in tx.run(Q_OTHER_LABELS)],
        "eval_student_leftovers": tx.run(Q_EVAL_LEFTOVERS).single()["n"],
    }

    domains: dict[str, dict[str, Any]] = defaultdict(lambda: {"concepts": 0, "documents": 0, "chunks": 0, "links": 0})
    for c in concepts:
        domains[c["domain"]]["concepts"] += 1
    for dom in list(domains):
        rows = [f"{c['id']}|{c['name']}|{c['description']}|{','.join(sorted(c['unlocks']))}" for c in concepts if c["domain"] == dom]
        domains[dom]["concept_sha256"] = _sha(rows)
    for d in docs:
        domains[d["domain"]]["documents"] += 1
    by_dom_chunks: dict[str, list[dict]] = defaultdict(list)
    for ch in chunks:
        by_dom_chunks[ch["domain"]].append(ch)
    for dom, rows in by_dom_chunks.items():
        domains[dom]["chunks"] = len(rows)
        domains[dom]["chunk_content_sha256"] = _sha([f"{r['id']}|{r['content'] or ''}" for r in rows])
        domains[dom]["chunk_embedding_sha256"] = _sha([f"{r['id']}|" + ",".join(f"{x:.6f}" for x in (r["embedding"] or []))
                                                       for r in rows])
        domains[dom]["chunks_without_embedding"] = sum(not r["embedding"] for r in rows)
        domains[dom]["chunks_without_document_edge"] = sum(r["doc_node"] is None for r in rows)
    for l in links:
        d = domains[l["chunk_domain"]]
        d["links"] += 1
        d.setdefault("link_scores", []).append(l["score"])
        if l["chunk_domain"] != l["concept_domain"]:
            d["cross_domain_links"] = d.get("cross_domain_links", 0) + 1
    for d in domains.values():
        scores = [s for s in d.pop("link_scores", []) if isinstance(s, (int, float))]
        d["link_score_min"] = min(scores) if scores else None
        d["link_score_max"] = max(scores) if scores else None
        d["link_score_mean"] = sum(scores) / len(scores) if scores else None
    out["domains"] = dict(sorted(domains.items(), key=lambda kv: str(kv[0])))
    out["totals"] = {"concepts": len(concepts), "documents": len(docs), "chunks": len(chunks), "links": len(links)}

    det_chunks = by_dom_chunks.get(detail_domain, [])
    det_ids = {c["id"] for c in det_chunks}
    out["detail"] = {
        "domain": detail_domain,
        "documents": [d for d in docs if d["domain"] == detail_domain],
        "chunks": [{"id": c["id"], "document_id": c["document_id"], "chars": len(c["content"] or ""),
                    "content_sha256": hashlib.sha256((c["content"] or "").encode("utf-8")).hexdigest(),
                    "preview": (c["content"] or "")[:120]} for c in det_chunks],
        "links": [l for l in links if l["chunk_id"] in det_ids],
        "links_per_concept": dict(sorted(defaultdict(int, {k: sum(1 for l in links if l["chunk_id"] in det_ids and l["concept_id"] == k)
                                                       for k in {l["concept_id"] for l in links if l["chunk_id"] in det_ids}}).items())),
    }

    anchor = next((c for c in det_chunks or chunks if c["embedding"]), None)
    out["_anchor"] = {"id": anchor["id"], "embedding": anchor["embedding"]} if anchor else None
    return out


def read_indexes(tx) -> list[dict[str, Any]]:
    return [{k: (str(v) if k == "options" else v) for k, v in dict(r).items()} for r in tx.run(Q_INDEXES)]


def read_cosine_fn(tx) -> dict[str, Any]:
    return dict(tx.run(Q_COSINE_FN).single())


def read_index_probe(tx, *, anchor: dict, probe_k: int) -> dict[str, Any]:
    if True:
        rows = [dict(r) for r in tx.run(Q_INDEX_PROBE, k=probe_k, emb=anchor["embedding"])]
        pairs = []
        for r in rows:
            cos = _cos(anchor["embedding"], r["embedding"])
            pairs.append({"id": r["id"], "index_score": r["score"], "client_cos": cos, "client_one_plus_cos_over_2": (1 + cos) / 2})
        return {"anchor_chunk": anchor["id"], "k": probe_k, "pairs": pairs,
                "max_abs_err_vs_raw_cos": max(abs(p["index_score"] - p["client_cos"]) for p in pairs),
                "max_abs_err_vs_one_plus_cos_over_2": max(abs(p["index_score"] - p["client_one_plus_cos_over_2"]) for p in pairs)}


def _safe(session, fn, **kw):
    """Run one read transaction; a failure is recorded, not fatal (and cannot abort the others)."""
    try:
        return session.execute_read(fn, **kw)
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}


def diff(a: dict, b: dict) -> dict[str, Any]:
    out = {}
    for dom in sorted(set(a["domains"]) | set(b["domains"]), key=str):
        da, db_ = a["domains"].get(dom, {}), b["domains"].get(dom, {})
        changed = {k: (da.get(k), db_.get(k)) for k in sorted(set(da) | set(db_)) if da.get(k) != db_.get(k)}
        out[str(dom)] = changed or "unchanged"
    out["totals"] = {k: (a["totals"].get(k), b["totals"].get(k)) for k in a["totals"]}
    out["prerequisite_edges"] = (a["prerequisite_edges"], b["prerequisite_edges"])
    return out


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_common_args(p)
    p.add_argument("--detail-domain", default="Computer Networks")
    p.add_argument("--probe-k", type=int, default=5)
    p.add_argument("--artifacts-root", type=Path, default=ARTIFACTS_DIR)
    p.add_argument("--diff", nargs=2, type=Path, metavar=("A", "B"))
    args = p.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if args.diff:
        a, b = (json.loads(x.read_text(encoding="utf-8")) for x in args.diff)
        print(json.dumps(diff(a["snapshot"], b["snapshot"]), indent=1, default=str))
        return 0

    from dotenv import load_dotenv
    from neo4j import READ_ACCESS, GraphDatabase

    load_dotenv(REPO_ROOT / ".env", override=True)
    set_global_seed(args.seed)
    cfg = make_run_config("aura_snapshot", args, detail_domain=args.detail_domain)
    driver = GraphDatabase.driver(os.environ["NEO4J_URI"], auth=(os.environ["NEO4J_USERNAME"], os.environ["NEO4J_PASSWORD"]))
    try:
        with driver.session(default_access_mode=READ_ACCESS) as session:
            snap = session.execute_read(read_all, detail_domain=args.detail_domain, probe_k=args.probe_k)
            anchor = snap.pop("_anchor")
            snap["vector_indexes"] = _safe(session, read_indexes)
            snap["cosine_probe"] = {"function": _safe(session, read_cosine_fn),
                                    "index": _safe(session, read_index_probe, anchor=anchor, probe_k=args.probe_k)
                                    if anchor else None}
        server = driver.get_server_info()
    finally:
        driver.close()
    out_dir = args.artifacts_root / cfg.run_id
    out_dir.mkdir(parents=True, exist_ok=False)
    from dataclasses import asdict

    doc = {"run": asdict(cfg), "argv": sys.argv, "read_only": True,
           "server": {"agent": server.agent, "protocol_version": list(server.protocol_version)}, "snapshot": snap}
    (out_dir / "aura_snapshot.json").write_text(json.dumps(doc, indent=1, default=str, sort_keys=False), encoding="utf-8")
    print(f"Artifacts: {out_dir / 'aura_snapshot.json'}")
    summary = {k: snap[k] for k in ("totals", "prerequisite_edges", "eval_student_leftovers", "other_labels")}
    summary["domains"] = snap["domains"]
    summary["cosine_probe"] = {"function": snap["cosine_probe"].get("function"),
                               **{k: v for k, v in (snap["cosine_probe"].get("index") or {}).items() if k != "pairs"}}
    summary["detail_chunk_ids"] = [c["id"] for c in snap["detail"]["chunks"]]
    summary["detail_links_per_concept"] = snap["detail"]["links_per_concept"]
    summary["vector_indexes"] = snap["vector_indexes"]
    print(json.dumps(summary, indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
