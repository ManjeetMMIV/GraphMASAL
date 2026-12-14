"""
Reproducible, domain-scoped corpus ingestion (Phase 5; KNOWN_DATA_ISSUES 1).

Replaces one domain's ``PDFChunk`` corpus from a manifest entry (``data/corpus_manifest.json``)
without touching its ``Concept`` nodes, their ids or ``IS_PREREQUISITE_FOR`` edges, and without
touching any other domain. Fixes the defects of ``scripts/seed_all_curricula.py`` that blocked a
clean Networks re-ingest (that script is left as it is, for v1 reproducibility):

1. stale chunks: the seeder MERGEs chunks under a new document id and never deletes the old ones;
   here the domain's chunks, their ``COVERS_CONCEPT`` / ``HAS_CHUNK`` edges and its ``PDFDocument``
   nodes are deleted in the same transaction that writes the new ones;
2. ``max_pages`` is honoured (the seeder read it and ignored it);
3. concept links are computed **within the domain** in Python. The seeder took the global vector
   top-8 and filtered by domain afterwards, so a large domain (QC, 300 chunks) could crowd a small
   one out. The k (8) and floor (0.35 on the Neo4j cosine score (1 + cos) / 2) are kept for
   comparability with the other domains;
4. provenance: source sha256 (checked against the manifest), license, page/section ranges, chunker
   and embedding settings, and ``corpus_version`` on every node.

Modes:
  ``--dry-run`` (default): builds chunks, MiniLM embeddings and the planned links offline and writes
      ``eval/artifacts/<run_id>/corpus_<key>.jsonl`` (one chunk per line, with its embedding) plus
      ``links_<key>.json``. No Neo4j.
  ``--apply``: one write transaction through the Neo4j driver (errors propagate: the frozen
      ``Neo4jConnection.query`` would swallow them). Preconditions, checked before Aura is touched:
        * the manifest entry has ``status`` "approved" (not "dry_run"), pinned sha256 hashes for every
          source file, a pinned ``license_file`` and a ``license``; the hashes are then verified;
        * every chunk and concept embedding is 384-d (``EMBEDDING_DIM``, also checked in dry runs);
        * the live ``pdf_chunk_embedding`` index (read-only session) is ONLINE, on
          ``PDFChunk.embedding``, 384-d and cosine.
      Inside the transaction, before the delete: every relationship on a node about to be deleted
      must be an in-domain ``HAS_CHUNK`` or ``COVERS_CONCEPT`` edge, so ``DETACH DELETE`` cannot remove
      a link of another domain or of any other node. After the writes it re-reads the whole graph
      state (per-domain chunk count, content and embedding hashes; per-domain ``PDFDocument`` count
      and hash; ``COVERS_CONCEPT`` counts per (chunk domain, concept domain) pair (``Q_LINK_COUNTS``);
      node counts by label and domain and relationship counts by type for everything outside the
      replaced corpus) and rolls back if anything outside the target corpus changed, or the target
      corpus is not exactly what was planned. Run it while the app is idle: a concurrent write
      (e.g. a student's mastery update) makes the check fail and roll back, which is safe.
      ``summary.json`` is written whether the apply commits or fails (stage, rollback, error).
      Refuses the OOD domains (os/api, by key and by domain name), whose seeders delete every concept.

Usage:
    uv run python scripts/ingest_domain_corpus.py --source net_v2 --seed 42            # dry run
    uv run python scripts/ingest_domain_corpus.py --source net_v2 --smoke-test --seed 42
    uv run python scripts/ingest_domain_corpus.py --source net_v2 --apply --seed 42    # writes Aura
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import os
import re
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from eval.config import ARTIFACTS_DIR, add_common_args, make_run_config, set_global_seed  # noqa: E402
from src.ingestion.pdf_pipeline import _chunk_page_text  # noqa: E402

MANIFEST = REPO_ROOT / "data" / "corpus_manifest.json"
SEEDER = REPO_ROOT / "scripts" / "seed_all_curricula.py"
REFUSED_DOMAIN_KEYS = ("os", "api")
# Domain names written by scripts/seed_os_knowledge.py and scripts/seed_api_knowledge.py.
REFUSED_DOMAIN_NAMES = ("operating systems", "rest api design")
APPROVED_STATUSES = ("approved",)
EMBEDDING_DIM = 384            # all-MiniLM-L6-v2; the pdf_chunk_embedding index is 384-d cosine
VECTOR_INDEX = "pdf_chunk_embedding"
NO_DOMAIN = "<none>"           # key for nodes without a domain property in the integrity state
SMOKE_MAX_CHUNKS = 10
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


@dataclass
class Chunk:
    id: str
    document_id: str
    file_name: str
    domain: str
    corpus_version: str
    page_number: int | None
    section: str | None
    chunk_number: int
    content: str


# --------------------------------------------------------------------------- #
# Sources
# --------------------------------------------------------------------------- #

def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def pdf_page_texts(path: Path, *, start_page: int = 0, end_page: int | None = None,
                   max_pages: int | None = None) -> list[tuple[int, str]]:
    """``[(1-based page number, text)]`` for the selected pages; ``max_pages`` caps the range."""
    import fitz  # PyMuPDF

    with fitz.open(path) as doc:
        end = min(end_page if end_page is not None else len(doc), len(doc))
        pages = list(range(start_page, end))
        if max_pages is not None:
            pages = pages[:max_pages]
        return [(i + 1, doc[i].get_text("text") or "") for i in pages]


_RST_DIRECTIVE = re.compile(r"^\.\.\s+[\w:-]+::.*$|^\.\.\s+_[^:]+:\s*$|^\.\.\s*$")
_RST_ROLE = re.compile(r":[\w:-]+:`([^`<]*?)(?:\s*<[^>]+>)?`")
_RST_UNDERLINE = re.compile(r"^([=\-~^\"'`#*+.])\1{2,}\s*$")


_RST_NUMREF = re.compile(r":numref:`\s*(Figure|Table|Listing)\s+%s\s*(\([a-z]\))?\s*<[^>]+>`", re.IGNORECASE)


def _rst_inline(text: str) -> str:
    """Reduce inline reStructuredText markup in one (whitespace-normalised) paragraph to text.
    Figures and tables are dropped, so numbered references become "the figure"/"the table"."""
    text = re.sub(r"``(.+?)``", r"\1", text)                     # inline literals first
    text = _RST_NUMREF.sub(lambda m: f"the {m.group(1).lower()}" + (f" {m.group(2)}" if m.group(2) else ""), text)
    text = _RST_ROLE.sub(r"\1", text)
    text = re.sub(r"`([^`<]+?)(?:\s*<[^>]+>)?`_{0,2}", r"\1", text)
    text = re.sub(r"\*\*?([^*]{1,200}?)\*\*?", r"\1", text)
    return text.replace("``", "").strip()


def rst_sections(text: str) -> list[tuple[str, str]]:
    """Split reStructuredText into ``[(section title, plain text)]``. Directives, comments, option
    lines, roles and inline markup are reduced to their text. Indented directive bodies (figures,
    code) are dropped."""
    lines = text.splitlines()
    sections: list[tuple[str, list[str]]] = [("", [])]
    skip_indented = False
    i = 0
    while i < len(lines):
        line = lines[i]
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if line.strip() and _RST_UNDERLINE.match(nxt) and len(nxt.strip()) >= len(line.strip()) - 1 \
                and not _RST_UNDERLINE.match(line):
            sections.append((line.strip(), []))
            i += 2
            skip_indented = False
            continue
        if _RST_UNDERLINE.match(line):          # overline / stray underline
            i += 1
            continue
        if _RST_DIRECTIVE.match(line.strip()) and not line.startswith((" ", "\t")):
            skip_indented = True
            i += 1
            continue
        if skip_indented and (line.startswith((" ", "\t")) or not line.strip()):
            i += 1
            continue
        skip_indented = False
        sections[-1][1].append(line)
        i += 1
    out = []
    for title, body in sections:
        # Inline markup is cleaned on the joined text: roles and links often wrap across lines.
        text_body = _rst_inline(re.sub(r"\s+", " ", " ".join(body)).strip())
        if text_body:
            out.append((title, text_body))
    return out


def build_chunks(entry: dict[str, Any], key: str, *, chunk_size: int, overlap: int,
                 root: Path = REPO_ROOT) -> tuple[list[Chunk], dict[str, Any]]:
    """Chunks for one manifest entry, plus the provenance actually used (hashes, pages, files)."""
    src = entry["source"]
    domain, version = entry["domain"], entry["corpus_version"]
    path = (root / src["path"]).resolve()
    # Corpus-level name for the one PDFDocument node: the PDF's file name, or the source directory's
    # name for a multi-file rst_dir corpus (each chunk keeps its own file_name and section).
    provenance: dict[str, Any] = {"type": src["type"], "path": src["path"], "corpus_file_name": path.name}
    chunks: list[Chunk] = []
    if src["type"] == "pdf":
        digest = sha256_file(path)
        if src.get("sha256") and digest != src["sha256"]:
            raise ValueError(f"{path}: sha256 {digest} does not match the manifest ({src['sha256']})")
        doc_id = f"doc-{key}-{version}-{digest[:10]}"
        pages = pdf_page_texts(path, start_page=src.get("start_page", 0), end_page=src.get("end_page"),
                               max_pages=src.get("max_pages"))
        provenance.update(sha256=digest, pages=[p for p, _ in pages])
        for page, text in pages:
            for n, content in enumerate(_chunk_page_text(text, chunk_size=chunk_size, overlap=overlap), start=1):
                chunks.append(Chunk(f"{doc_id}-p{page}-c{n}", doc_id, path.name, domain, version, page, None, n, content))
    elif src["type"] == "rst_dir":
        # Each entry is a file path (all sections) or {"file": path, "sections": [exact titles]}.
        specs = [{"file": f, "sections": None} if isinstance(f, str) else {"file": f["file"], "sections": f.get("sections")}
                 for f in (src.get("files") or [])]
        files = [sp["file"] for sp in specs]
        if not files:
            raise ValueError(f"manifest entry {key!r} lists no source files (status {entry.get('status')!r})")
        wanted = {sp["file"]: sp["sections"] for sp in specs}
        hashes = {f: sha256_file(path / f) for f in files}
        expected = src.get("sha256_of_files") or {}
        if "sha256_of_files" in src:            # a pinned source: every listed file must be hashed
            unhashed = sorted(f for f in files if f not in expected)
            if unhashed:
                raise ValueError(f"manifest entry {key!r} has no sha256 for: {unhashed}")
        bad = {f: h for f, h in hashes.items() if expected.get(f) and expected[f] != h}
        if bad:
            raise ValueError(f"source files changed since the manifest was written: {sorted(bad)}")
        combined = hashlib.sha256("".join(f"{f}:{hashes[f]}\n" for f in files).encode()).hexdigest()
        doc_id = f"doc-{key}-{version}-{combined[:10]}"
        provenance.update(sha256_of_files=hashes, combined_sha256=combined, commit=src.get("commit"),
                          sections={f: wanted[f] or "all" for f in files})
        for f in files:
            stem = re.sub(r"[^a-z0-9]+", "-", Path(f).with_suffix("").as_posix().lower()).strip("-")
            sections = rst_sections((path / f).read_text(encoding="utf-8"))
            if wanted[f] is not None:
                titles = [t for t, _ in sections]
                missing = [t for t in wanted[f] if t not in titles]
                if missing:
                    raise ValueError(f"{f}: sections not found: {missing}")
            for s_idx, (title, text) in enumerate(sections, start=1):
                if wanted[f] is not None and title not in wanted[f]:
                    continue
                for n, content in enumerate(_chunk_page_text(text, chunk_size=chunk_size, overlap=overlap), start=1):
                    section = f"{f}#{title}" if title else f
                    chunks.append(Chunk(f"{doc_id}-{stem}-s{s_idx}-c{n}", doc_id, Path(f).name, domain, version,
                                        None, section, n, content))
    else:
        raise ValueError(f"unknown source type {src['type']!r}")
    # License file: relative to the source directory (rst_dir) or to the PDF's directory.
    lic = src.get("license_file")
    if lic:
        lic_path = (path if src["type"] == "rst_dir" else path.parent) / lic["path"]
        lic_sha = sha256_file(lic_path)
        if lic.get("sha256") and lic["sha256"] != lic_sha:
            raise ValueError(f"license file {lic['path']!r} changed since the manifest was written")
        provenance["license_sha256"] = lic_sha
    return chunks, provenance


# --------------------------------------------------------------------------- #
# --apply preconditions (checked before Aura is touched)
# --------------------------------------------------------------------------- #

def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA256_RE.match(value))


def refusal_reason(key: str, entry: dict[str, Any]) -> str | None:
    """Why this manifest entry may never be ingested here (OS/API: the out-of-corpus set)."""
    if key in REFUSED_DOMAIN_KEYS:
        return f"refusing domain {key!r}: the OS/API curricula are the out-of-corpus set"
    if str(entry.get("domain", "")).strip().casefold() in REFUSED_DOMAIN_NAMES:
        return (f"refusing domain {entry.get('domain')!r} (entry {key!r}): the OS/API curricula are the "
                f"out-of-corpus set")
    return None


def apply_requirements(entry: dict[str, Any]) -> list[str]:
    """What an entry lacks before ``--apply`` may write it (empty: ready). Dry runs do not need these."""
    problems: list[str] = []
    if entry.get("status") not in APPROVED_STATUSES:
        problems.append(f"status is {entry.get('status')!r}; --apply needs one of {APPROVED_STATUSES} "
                        f"(set after the dry run was reviewed)")
    src = entry.get("source") or {}
    if src.get("type") == "pdf":
        if not _is_sha256(src.get("sha256")):
            problems.append("source.sha256 (the pinned PDF hash) is missing or malformed")
    elif src.get("type") == "rst_dir":
        files = [f if isinstance(f, str) else f.get("file") for f in (src.get("files") or [])]
        if not files:
            problems.append("source.files is empty")
        pinned = src.get("sha256_of_files") or {}
        unpinned = sorted(f for f in files if not _is_sha256(pinned.get(f)))
        if unpinned:
            problems.append(f"source.sha256_of_files has no pinned sha256 for: {unpinned}")
    else:
        problems.append(f"unknown source type {src.get('type')!r}")
    lic = src.get("license_file") or {}
    if not lic.get("path") or not _is_sha256(lic.get("sha256")):
        problems.append("source.license_file with a path and a pinned sha256 is required")
    if not entry.get("license"):
        problems.append("license is required")
    return problems


def check_embedding_dims(vectors: Sequence[Sequence[float]], what: str, dim: int = EMBEDDING_DIM) -> None:
    """Every vector must be ``dim``-d and finite: Neo4j leaves a wrong-sized vector out of the index
    without an error."""
    for i, v in enumerate(vectors):
        if len(v) != dim:
            raise ValueError(f"{what} embedding #{i} is {len(v)}-d, expected {dim}-d")
        if not all(math.isfinite(x) for x in v):
            raise ValueError(f"{what} embedding #{i} has a non-finite value")


# --------------------------------------------------------------------------- #
# Concepts and links
# --------------------------------------------------------------------------- #

def load_curriculum(domain_key: str) -> list[dict[str, Any]]:
    """The domain's concept specs from ``seed_all_curricula.CURRICULA`` (the single source of truth)."""
    spec = importlib.util.spec_from_file_location("_seed_all_curricula", SEEDER)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return list(module.CURRICULA[domain_key]["concepts"])


def neo4j_cosine_score(a: Sequence[float], b: Sequence[float]) -> float:
    """Neo4j's vector-index cosine score: (1 + cos) / 2, in [0, 1]."""
    import numpy as np

    va, vb = np.asarray(a, dtype=float), np.asarray(b, dtype=float)
    denom = float(np.linalg.norm(va) * np.linalg.norm(vb)) or 1.0
    return (1.0 + float(va @ vb) / denom) / 2.0


def plan_links(concepts: Sequence[dict[str, Any]], concept_embs: Sequence[Sequence[float]],
               chunk_ids: Sequence[str], chunk_embs: Sequence[Sequence[float]], *,
               top_k: int = 8, min_score: float = 0.35) -> list[dict[str, Any]]:
    """``COVERS_CONCEPT`` links: per concept, its top-k chunks *of this domain* with score >= min_score."""
    links = []
    for concept, c_emb in zip(concepts, concept_embs):
        # score descending, ties broken by ascending chunk id (deterministic)
        scored = sorted(((neo4j_cosine_score(c_emb, e), cid) for cid, e in zip(chunk_ids, chunk_embs)),
                        key=lambda p: (-p[0], p[1]))
        for score, cid in scored[:top_k]:
            if score >= min_score:
                links.append({"concept_id": concept["id"], "chunk_id": cid, "relevance_score": round(score, 6)})
    return links


# --------------------------------------------------------------------------- #
# Apply (Neo4j, one transaction)
# --------------------------------------------------------------------------- #

# Read-only state queries for the integrity guard (run inside the write transaction, before and
# after the writes). Nodes without a domain are grouped under NO_DOMAIN.
Q_CHUNK_STATE = """
MATCH (ch:PDFChunk)
RETURN coalesce(ch.domain, '<none>') AS domain, ch.id AS id, ch.content AS content, ch.embedding AS embedding
ORDER BY id
"""
Q_DOC_STATE = """
MATCH (d:PDFDocument)
RETURN coalesce(d.domain, '<none>') AS domain, d.id AS id, d.file_name AS file_name, d.sha256 AS sha256,
       d.corpus_version AS corpus_version
ORDER BY id
"""
Q_LINK_COUNTS = """
MATCH (ch:PDFChunk)-[r:COVERS_CONCEPT]->(c:Concept)
RETURN coalesce(ch.domain, '<none>') AS chunk_domain, coalesce(c.domain, '<none>') AS concept_domain,
       count(r) AS links
"""
# Everything outside the corpus being replaced (the target domain's PDFChunk/PDFDocument nodes).
Q_NODES_OUTSIDE = """
MATCH (n)
WHERE NOT ((n:PDFChunk OR n:PDFDocument) AND n.domain = $domain)
RETURN labels(n) AS labels, coalesce(n.domain, '<none>') AS domain, count(*) AS n
"""
Q_RELS_OUTSIDE = """
MATCH (a)-[r]->(b)
WHERE NOT ((a:PDFChunk OR a:PDFDocument) AND a.domain = $domain)
  AND NOT ((b:PDFChunk OR b:PDFDocument) AND b.domain = $domain)
RETURN type(r) AS type, count(r) AS n
"""
# Every relationship that DETACH DELETE would remove with the target corpus.
Q_TARGET_RELS = """
MATCH (n)-[r]-()
WHERE (n:PDFChunk OR n:PDFDocument) AND n.domain = $domain
WITH DISTINCT r
WITH r, startNode(r) AS a, endNode(r) AS b
RETURN type(r) AS type, labels(a) AS from_labels, a.domain AS from_domain,
       labels(b) AS to_labels, b.domain AS to_domain, count(*) AS n
"""
Q_CONCEPT_STATE = """
MATCH (c:Concept {domain: $domain})
OPTIONAL MATCH (c)-[r:IS_PREREQUISITE_FOR]->(d:Concept)
RETURN c.id AS id, collect(d.id) AS unlocks ORDER BY id
"""
Q_DELETE_DOMAIN = """
MATCH (n) WHERE (n:PDFChunk OR n:PDFDocument) AND n.domain = $domain
DETACH DELETE n
"""
Q_CREATE_DOC = """
CREATE (d:PDFDocument {id: $id})
SET d.file_name = $file_name, d.domain = $domain, d.sha256 = $sha256, d.page_count = $page_count,
    d.embedding_model = $embedding_model, d.corpus_version = $corpus_version, d.license = $license,
    d.source = $source, d.created_at = datetime(), d.updated_at = datetime()
"""
Q_CREATE_CHUNKS = """
UNWIND $batch AS c
MATCH (d:PDFDocument {id: c.document_id})
CREATE (chunk:PDFChunk {id: c.id})
SET chunk.document_id = c.document_id, chunk.file_name = c.file_name, chunk.domain = c.domain,
    chunk.page_number = c.page_number, chunk.section = c.section, chunk.chunk_number = c.chunk_number,
    chunk.content = c.content, chunk.embedding = c.embedding, chunk.corpus_version = c.corpus_version,
    chunk.updated_at = datetime()
CREATE (d)-[:HAS_CHUNK]->(chunk)
"""
# Both ends must be in the target domain: a concept id that resolves to another domain links nothing,
# so the created-link count check fails and the transaction rolls back.
Q_CREATE_LINKS = """
UNWIND $links AS l
MATCH (chunk:PDFChunk {id: l.chunk_id}), (concept:Concept {id: l.concept_id})
WHERE chunk.domain = $domain AND concept.domain = $domain
CREATE (chunk)-[r:COVERS_CONCEPT]->(concept)
SET r.relevance_score = l.relevance_score, r.method = 'within_domain_v1'
RETURN count(r) AS n
"""
Q_VECTOR_INDEXES = """
SHOW INDEXES YIELD name, type, labelsOrTypes, properties, options, state
WHERE type = 'VECTOR'
RETURN name, labelsOrTypes, properties, options, state
"""


def _sha(rows: Iterable[str]) -> str:
    return hashlib.sha256("\n".join(rows).encode("utf-8")).hexdigest()


def _vector_text(embedding) -> str:
    return ",".join(repr(float(x)) for x in (embedding or []))


def graph_state(tx, domain: str) -> dict[str, Any]:
    """Counts and hashes of everything the integrity guard compares (all JSON-serialisable)."""
    chunk_rows: dict[str, list[dict]] = defaultdict(list)
    for rec in tx.run(Q_CHUNK_STATE):
        chunk_rows[rec["domain"]].append(dict(rec))
    chunks = {}
    for dom, rows in chunk_rows.items():
        chunks[dom] = {
            "chunks": len(rows),
            "content_sha256": _sha(f"{r['id']}|{r['content'] or ''}" for r in rows),
            "embedding_sha256": _sha(f"{r['id']}|{_vector_text(r['embedding'])}" for r in rows),
            "without_embedding": sum(not r["embedding"] for r in rows),
            "wrong_dimension": sum(bool(r["embedding"]) and len(r["embedding"]) != EMBEDDING_DIM for r in rows),
        }
    doc_rows: dict[str, list[dict]] = defaultdict(list)
    for rec in tx.run(Q_DOC_STATE):
        doc_rows[rec["domain"]].append(dict(rec))
    documents = {dom: {"documents": len(rows),
                       "sha256": _sha(f"{r['id']}|{r['file_name']}|{r['sha256']}|{r['corpus_version']}" for r in rows)}
                 for dom, rows in doc_rows.items()}
    links: dict[str, dict[str, int]] = defaultdict(dict)
    for rec in tx.run(Q_LINK_COUNTS):
        links[rec["chunk_domain"]][rec["concept_domain"]] = rec["links"]
    nodes_outside: dict[str, int] = defaultdict(int)
    for rec in tx.run(Q_NODES_OUTSIDE, domain=domain):
        nodes_outside[f"{':'.join(sorted(rec['labels']))}@{rec['domain']}"] += rec["n"]
    rels_outside = {rec["type"]: rec["n"] for rec in tx.run(Q_RELS_OUTSIDE, domain=domain)}
    return {"chunks": dict(sorted(chunks.items())), "documents": dict(sorted(documents.items())),
            "links": {k: dict(sorted(v.items())) for k, v in sorted(links.items())},
            "nodes_outside": dict(sorted(nodes_outside.items())), "rels_outside": dict(sorted(rels_outside.items()))}


def compare_states(before: dict[str, Any], after: dict[str, Any], domain: str) -> list[str]:
    """Problems outside the target corpus: any change to another domain's chunks (count, content,
    embeddings), documents or COVERS_CONCEPT links, or to any node or relationship count outside
    the replaced corpus."""
    problems = []
    for section in ("chunks", "documents", "links"):
        for dom in sorted(set(before[section]) | set(after[section])):
            if dom != domain and before[section].get(dom) != after[section].get(dom):
                problems.append(f"{section} of domain {dom!r} changed: {before[section].get(dom)} -> "
                                f"{after[section].get(dom)}")
    for section in ("nodes_outside", "rels_outside"):
        b, a = before[section], after[section]
        changed = {k: (b.get(k), a.get(k)) for k in sorted(set(b) | set(a)) if b.get(k) != a.get(k)}
        if changed:
            problems.append(f"{section} changed (before, after): {changed}")
    return problems


def _allowed_target_rel(r: dict[str, Any], domain: str) -> bool:
    """The only relationships the replaced corpus may carry: in-domain HAS_CHUNK and COVERS_CONCEPT."""
    from_l, to_l = set(r["from_labels"] or []), set(r["to_labels"] or [])
    same_domain = r["from_domain"] == domain and r["to_domain"] == domain
    if r["type"] == "HAS_CHUNK":
        return same_domain and "PDFDocument" in from_l and "PDFChunk" in to_l
    if r["type"] == "COVERS_CONCEPT":
        return same_domain and "PDFChunk" in from_l and "Concept" in to_l
    return False


def target_relationships(tx, domain: str) -> list[dict[str, Any]]:
    return [dict(r) for r in tx.run(Q_TARGET_RELS, domain=domain)]


def concept_state(tx, domain: str) -> list[tuple[str, tuple[str, ...]]]:
    return [(r["id"], tuple(sorted(r["unlocks"]))) for r in tx.run(Q_CONCEPT_STATE, domain=domain)]


class IntegrityError(RuntimeError):
    """A check inside the apply transaction failed; the transaction was rolled back."""


def apply_in_tx(tx, *, domain: str, document: dict[str, Any], chunks: Sequence[dict[str, Any]],
                links: Sequence[dict[str, Any]], batch_size: int = 50) -> dict[str, Any]:
    """All writes for one domain inside ``tx``. Raises IntegrityError (the caller rolls back) when the
    delete would remove a relationship that is not an in-domain corpus edge, when anything outside the
    target corpus changed, or when the target corpus is not exactly what was planned."""
    concepts_before = concept_state(tx, domain)
    if not concepts_before:
        raise IntegrityError(f"no Concept nodes with domain {domain!r}: seed the concepts first")
    foreign = [r for r in target_relationships(tx, domain) if not _allowed_target_rel(r, domain)]
    if foreign:
        raise IntegrityError(
            f"refusing to DETACH DELETE the {domain!r} corpus: it would also remove "
            f"{sum(r['n'] for r in foreign)} relationship(s) that are not in-domain HAS_CHUNK/COVERS_CONCEPT "
            f"edges: {[(r['type'], r['from_labels'], r['from_domain'], r['to_labels'], r['to_domain'], r['n']) for r in foreign]}")
    before = graph_state(tx, domain)

    tx.run(Q_DELETE_DOMAIN, domain=domain).consume()
    tx.run(Q_CREATE_DOC, **document).consume()
    for i in range(0, len(chunks), batch_size):
        tx.run(Q_CREATE_CHUNKS, batch=list(chunks[i:i + batch_size])).consume()
    created_links = tx.run(Q_CREATE_LINKS, links=list(links), domain=domain).single()["n"]

    after = graph_state(tx, domain)
    problems = compare_states(before, after, domain)
    target = after["chunks"].get(domain, {})
    if target.get("chunks") != len(chunks):
        problems.append(f"{domain!r} has {target.get('chunks')} chunks, expected {len(chunks)}")
    if target.get("without_embedding") or target.get("wrong_dimension"):
        problems.append(f"{domain!r} has {target.get('without_embedding')} chunks without an embedding and "
                        f"{target.get('wrong_dimension')} with a non-{EMBEDDING_DIM}-d embedding")
    if after["documents"].get(domain, {}).get("documents") != 1:
        problems.append(f"{domain!r} has {after['documents'].get(domain, {}).get('documents')} PDFDocument nodes, "
                        f"expected 1")
    expected_links = {domain: len(links)} if links else {}
    if after["links"].get(domain, {}) != expected_links:
        problems.append(f"{domain!r} chunk links by concept domain are {after['links'].get(domain, {})}, "
                        f"expected {expected_links}")
    if created_links != len(links):
        problems.append(f"created {created_links} links, expected {len(links)}")
    if concept_state(tx, domain) != concepts_before:
        problems.append("the domain's concepts or prerequisite edges changed")
    if problems:
        raise IntegrityError("; ".join(problems))
    return {"before": before, "after": after, "links_created": created_links, "concepts": len(concepts_before)}


def check_vector_index(rows: Sequence[dict[str, Any]], *, name: str = VECTOR_INDEX,
                       dim: int = EMBEDDING_DIM) -> dict[str, Any]:
    """The live vector index must be the one the chunks are written for (raises IntegrityError)."""
    matches = [r for r in rows if r.get("name") == name]
    if len(matches) != 1:
        raise IntegrityError(f"expected one vector index named {name!r}, found {len(matches)}")
    r = matches[0]
    options = r.get("options") or {}
    cfg = options.get("indexConfig") or {} if isinstance(options, dict) else {}
    found = {"labels": list(r.get("labelsOrTypes") or []), "properties": list(r.get("properties") or []),
             "state": r.get("state"), "dimensions": cfg.get("vector.dimensions"),
             "similarity": str(cfg.get("vector.similarity_function") or "").lower(),
             "quantization": cfg.get("vector.quantization.type")}
    problems = []
    if found["labels"] != ["PDFChunk"] or found["properties"] != ["embedding"]:
        problems.append(f"indexes {found['labels']}.{found['properties']}, expected ['PDFChunk'].['embedding']")
    if found["state"] != "ONLINE":
        problems.append(f"state {found['state']!r}, expected 'ONLINE'")
    if found["dimensions"] != dim:
        problems.append(f"{found['dimensions']!r} dimensions, expected {dim}")
    if found["similarity"] != "cosine":
        problems.append(f"similarity {found['similarity']!r}, expected 'cosine'")
    if problems:
        raise IntegrityError(f"vector index {name!r} does not match the corpus: {'; '.join(problems)}")
    return {"name": name, **found}


def verify_vector_index(driver) -> dict[str, Any]:
    """Read the live vector-index configuration in a read-only session, before any write."""
    with driver.session() as session:
        rows = session.execute_read(lambda tx: [dict(r) for r in tx.run(Q_VECTOR_INDEXES)])
    return check_vector_index(rows)


def apply_to_neo4j(driver, *, progress: dict[str, Any] | None = None, **kwargs) -> dict[str, Any]:
    """Check the vector index, then run ``apply_in_tx`` in one explicit transaction and commit only if
    every check passed. ``progress`` records the stage reached (``index_check``, ``transaction``,
    ``commit``, ``committed``) and the rollback outcome, for the failure summary. A failing
    ``tx.rollback()`` never hides the original error: it is attached to it as a note."""
    progress = {} if progress is None else progress
    progress["stage"] = "index_check"
    progress["vector_index"] = verify_vector_index(driver)
    with driver.session() as session:
        progress["stage"] = "transaction"
        tx = session.begin_transaction()
        try:
            report = apply_in_tx(tx, **kwargs)
        except BaseException as exc:
            try:
                tx.rollback()
                progress["rolled_back"] = True
            except Exception as rollback_exc:  # noqa: BLE001 - recorded, and the original error is re-raised
                progress["rolled_back"] = False
                progress["rollback_error"] = f"{type(rollback_exc).__name__}: {rollback_exc}"
                exc.add_note(f"tx.rollback() also failed ({progress['rollback_error']}); the server discards an "
                             f"uncommitted transaction when its session closes")
            raise exc
        progress["stage"] = "commit"
        tx.commit()
        progress["stage"] = "committed"
    report["vector_index"] = progress["vector_index"]
    return report


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_common_args(p)
    p.add_argument("--source", required=True, help="manifest entry key, e.g. net_v2")
    p.add_argument("--manifest", type=Path, default=MANIFEST)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True, help="offline only (default)")
    mode.add_argument("--apply", action="store_true", help="replace the domain's chunks in Neo4j")
    p.add_argument("--artifacts-root", type=Path, default=ARTIFACTS_DIR)
    return p.parse_args(argv)


_FAILURE_OUTCOME = {
    None: "nothing written (no Neo4j connection was made)",
    "index_check": "nothing written (the vector-index check failed before the transaction)",
    "commit": "commit outcome unknown (the commit call failed): verify with scripts/aura_snapshot.py --diff",
}


def _write_run_files(out_dir: Path, summary: dict[str, Any], cfg) -> None:
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=1, default=str), encoding="utf-8")
    (out_dir / "config.json").write_text(json.dumps({"run": asdict(cfg), "argv": sys.argv}, indent=1, default=str),
                                         encoding="utf-8")


def failure_record(exc: BaseException, progress: dict[str, Any]) -> dict[str, Any]:
    """The ``neo4j`` block of a failed apply's summary: where it stopped and what was undone."""
    stage = progress.get("stage")
    if stage == "transaction":
        outcome = ("rolled back: nothing committed" if progress.get("rolled_back")
                   else "rollback failed; the server discards the uncommitted transaction when the session "
                        "closes: verify with scripts/aura_snapshot.py --diff")
    else:
        outcome = _FAILURE_OUTCOME.get(stage, f"stopped at stage {stage!r}")
    return {"status": "failed", "stage": stage, "outcome": outcome,
            "rolled_back": progress.get("rolled_back"), "rollback_error": progress.get("rollback_error"),
            "vector_index": progress.get("vector_index"),
            "error_type": type(exc).__name__, "error": str(exc), "error_notes": list(getattr(exc, "__notes__", []))}


def run(args: argparse.Namespace, *, encode: Callable[[list[str]], Any] | None = None,
        driver_factory: Callable[[], Any] | None = None) -> dict[str, Any]:
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    entry = manifest["domains"][args.source]
    key = entry.get("domain_key", args.source)
    refusal = refusal_reason(key, entry)
    if refusal:
        raise SystemExit(refusal)
    if args.apply and (args.smoke_test or args.max_samples):
        raise SystemExit("--apply writes the full corpus; it cannot be combined with --smoke-test/--max-samples")
    if args.apply:
        missing = apply_requirements(entry)
        if missing:
            raise SystemExit(f"--apply refused for {args.source!r}: " + "; ".join(missing))
    dim = manifest.get("embedding_dimensions", EMBEDDING_DIM)
    if dim != EMBEDDING_DIM:
        raise SystemExit(f"manifest embedding_dimensions={dim!r}, but the pdf_chunk_embedding index is {EMBEDDING_DIM}-d")
    chunker = manifest["chunker"]
    chunks, provenance = build_chunks(entry, key, chunk_size=chunker["chunk_size"], overlap=chunker["overlap"])
    if args.smoke_test:
        chunks = chunks[:SMOKE_MAX_CHUNKS]
    elif args.max_samples:
        chunks = chunks[: args.max_samples]
    if not chunks:
        raise SystemExit("no chunks were produced")

    if encode is None:
        from sentence_transformers import SentenceTransformer

        model = SentenceTransformer(manifest["embedding_model"])
        encode = lambda texts: model.encode(texts)  # noqa: E731
    concepts = load_curriculum(key)
    chunk_embs = [list(map(float, e)) for e in encode([c.content for c in chunks])]
    concept_embs = [list(map(float, e)) for e in encode([f"{c['name']}. {c['description']}" for c in concepts])]
    check_embedding_dims(chunk_embs, "chunk")
    check_embedding_dims(concept_embs, "concept")
    link_cfg = manifest["linking"]
    links = plan_links(concepts, concept_embs, [c.id for c in chunks], chunk_embs,
                       top_k=link_cfg["top_k_per_concept"], min_score=link_cfg["min_score"])

    set_global_seed(args.seed)
    cfg = make_run_config("corpus_ingest", args, source=args.source, domain=entry["domain"], apply=bool(args.apply))
    out_dir = args.artifacts_root / cfg.run_id
    out_dir.mkdir(parents=True, exist_ok=False)
    with open(out_dir / f"corpus_{key}.jsonl", "w", encoding="utf-8") as fh:
        for c, e in zip(chunks, chunk_embs):
            fh.write(json.dumps({**asdict(c), "embedding": e}, ensure_ascii=False) + "\n")
    (out_dir / f"links_{key}.json").write_text(json.dumps(links, indent=1), encoding="utf-8")
    per_concept = {c["id"]: sum(l["concept_id"] == c["id"] for l in links) for c in concepts}
    summary: dict[str, Any] = {
        "run_id": cfg.run_id, "source": args.source, "domain": entry["domain"], "corpus_version": entry["corpus_version"],
        "license": entry.get("license"), "provenance": provenance, "n_chunks": len(chunks),
        "embedding_dimensions": EMBEDDING_DIM,
        "chars": {"min": min(len(c.content) for c in chunks), "max": max(len(c.content) for c in chunks),
                  "mean": sum(len(c.content) for c in chunks) / len(chunks)},
        "n_links": len(links), "links_per_concept": per_concept, "apply": bool(args.apply),
        "smoke_test": bool(args.smoke_test), "git_sha": cfg.git_sha, "git_dirty": cfg.git_dirty,
    }
    if args.apply:
        if driver_factory is None:
            from dotenv import load_dotenv
            from neo4j import GraphDatabase

            load_dotenv(REPO_ROOT / ".env", override=True)
            driver_factory = lambda: GraphDatabase.driver(  # noqa: E731
                os.environ["NEO4J_URI"], auth=(os.environ["NEO4J_USERNAME"], os.environ["NEO4J_PASSWORD"]))
        doc = {"id": chunks[0].document_id, "file_name": provenance["corpus_file_name"], "domain": entry["domain"],
               "sha256": provenance.get("sha256") or provenance.get("combined_sha256"),
               "page_count": len(provenance.get("pages") or provenance.get("sha256_of_files") or []),
               "embedding_model": manifest["embedding_model"], "corpus_version": entry["corpus_version"],
               "license": entry.get("license"), "source": json.dumps(provenance, sort_keys=True)}
        progress: dict[str, Any] = {}
        try:
            driver = driver_factory()
            try:
                report = apply_to_neo4j(driver, progress=progress, domain=entry["domain"], document=doc,
                                        chunks=[{**asdict(c), "embedding": e} for c, e in zip(chunks, chunk_embs)],
                                        links=links)
            finally:
                driver.close()
        except BaseException as exc:
            # Persist what happened before re-raising the original error (CLAUDE.md rule 2).
            summary["neo4j"] = failure_record(exc, progress)
            _write_run_files(out_dir, summary, cfg)
            exc.add_note(f"--apply failed; summary written to {out_dir / 'summary.json'}")
            raise
        summary["neo4j"] = {"status": "committed", **report}
    _write_run_files(out_dir, summary, cfg)
    summary["artifacts"] = str(out_dir)
    return summary


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    summary = run(parse_args(argv))
    print(json.dumps({k: v for k, v in summary.items() if k != "neo4j"}, indent=1, default=str))
    if "neo4j" in summary:
        print("neo4j:", json.dumps({k: summary["neo4j"].get(k) for k in ("status", "links_created", "concepts")},
                                   default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
