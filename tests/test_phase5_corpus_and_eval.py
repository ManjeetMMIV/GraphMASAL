"""Phase 5: domain-scoped corpus ingestion, the turn-bench logging changes and the CRAG audit (offline)."""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]


def _load_ingest():
    spec = importlib.util.spec_from_file_location("ingest_domain_corpus", REPO / "scripts" / "ingest_domain_corpus.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod          # dataclasses look the module up while the class is built
    spec.loader.exec_module(mod)
    return mod


ing = _load_ingest()


# --------------------------------------------------------------------------- #
# Sources and chunking
# --------------------------------------------------------------------------- #

def make_pdf(path: Path, pages: list[str]) -> Path:
    import fitz

    doc = fitz.open()
    for text in pages:
        page = doc.new_page()
        page.insert_textbox(fitz.Rect(36, 36, 560, 800), text, fontsize=9)
    doc.save(path)
    doc.close()
    return path


def test_pdf_chunks_honour_max_pages_and_the_manifest_hash(tmp_path):
    pdf = make_pdf(tmp_path / "net.pdf", [f"Page {i} explains sliding windows. " * 30 for i in range(5)])
    entry = {"domain": "Computer Networks", "corpus_version": "t1",
             "source": {"type": "pdf", "path": "net.pdf", "start_page": 1, "max_pages": 2}}
    chunks, prov = ing.build_chunks(entry, "net", chunk_size=300, overlap=50, root=tmp_path)
    assert prov["pages"] == [2, 3] and {c.page_number for c in chunks} == {2, 3}
    assert all(c.domain == "Computer Networks" and c.corpus_version == "t1" for c in chunks)
    assert len({c.id for c in chunks}) == len(chunks)
    entry["source"]["sha256"] = "0" * 64
    with pytest.raises(ValueError, match="does not match the manifest"):
        ing.build_chunks(entry, "net", chunk_size=300, overlap=50, root=tmp_path)


RST = """\
.. _sec-udp:

Simple Demultiplexer (UDP)
==========================

The simplest transport protocol is :term:`UDP`, which extends host-to-host delivery
into a *process-to-process* service using ``ports``. See `RFC 768 <https://x>`__.

.. figure:: figures/f05-01.png
   :width: 300px

   Format for UDP header.

TCP Segment Format
------------------

Each **segment** carries a SequenceNum field.
"""


def test_rst_sections_strip_markup_and_figures():
    sections = ing.rst_sections(RST)
    assert [t for t, _ in sections] == ["Simple Demultiplexer (UDP)", "TCP Segment Format"]
    udp = sections[0][1]
    assert "UDP, which extends" in udp and "process-to-process" in udp and "ports" in udp and "RFC 768" in udp
    assert "figure" not in udp and "f05-01" not in udp and "Format for UDP header" not in udp and "``" not in udp
    assert sections[1][1] == "Each segment carries a SequenceNum field."


def test_rst_roles_wrapped_across_lines_are_cleaned():
    text = ("Wrapped\n=======\n\nThis is illustrated in :numref:`Figure\n%s <fig-interfaces>`. A\n"
            ":term:`round-trip\ntime` and a `link\n<https://x>`__ follow.\n")
    (title, body), = ing.rst_sections(text)
    assert body == "This is illustrated in the figure. A round-trip time and a link follow."
    (_, body), = ing.rst_sections("Title\n=====\n\nSee :numref:`Figure %s(a) <fig-x>` for ``GET``\n"
                                  "and ``www.cs.princeton.edu``; `RFC 768 <https://x>`__.\n")
    assert body == "See the figure (a) for GET and www.cs.princeton.edu; RFC 768."


def test_pinned_rst_source_needs_every_hash_and_an_unchanged_license(tmp_path):
    (tmp_path / "src" / "e2e").mkdir(parents=True)
    (tmp_path / "src" / "e2e" / "udp.rst").write_text(RST, encoding="utf-8")
    (tmp_path / "src" / "e2e" / "tcp.rst").write_text(RST, encoding="utf-8")
    (tmp_path / "src" / "LICENSE").write_bytes(b"CC BY 4.0\n")                  # upstream: LF
    udp_sha = ing.sha256_file(tmp_path / "src" / "e2e" / "udp.rst")
    lic_sha = ing.sha256_file(tmp_path / "src" / "LICENSE")
    entry = {"domain": "Computer Networks", "corpus_version": "pd1", "status": "ok",
             "source": {"type": "rst_dir", "path": "src", "files": ["e2e/udp.rst", "e2e/tcp.rst"],
                        "sha256_of_files": {"e2e/udp.rst": udp_sha},
                        "license_file": {"path": "LICENSE", "sha256": lic_sha}}}
    with pytest.raises(ValueError, match="no sha256 for.*e2e/tcp.rst"):
        ing.build_chunks(entry, "net", chunk_size=800, overlap=120, root=tmp_path)
    entry["source"]["files"] = ["e2e/udp.rst"]
    _, prov = ing.build_chunks(entry, "net", chunk_size=800, overlap=120, root=tmp_path)
    assert prov["license_sha256"] == lic_sha
    (tmp_path / "src" / "LICENSE").write_bytes(b"CC BY 4.0\r\n")      # e.g. an autocrlf checkout
    with pytest.raises(ValueError, match="license file 'LICENSE' changed"):
        ing.build_chunks(entry, "net", chunk_size=800, overlap=120, root=tmp_path)


def test_rst_dir_chunks_need_listed_files_and_detect_changes(tmp_path):
    (tmp_path / "src" / "e2e").mkdir(parents=True)
    (tmp_path / "src" / "e2e" / "udp.rst").write_text(RST, encoding="utf-8")
    entry = {"domain": "Computer Networks", "corpus_version": "pd1", "status": "ok",
             "source": {"type": "rst_dir", "path": "src", "files": ["e2e/udp.rst"]}}
    chunks, prov = ing.build_chunks(entry, "net", chunk_size=800, overlap=120, root=tmp_path)
    assert [c.section for c in chunks] == ["e2e/udp.rst#Simple Demultiplexer (UDP)", "e2e/udp.rst#TCP Segment Format"]
    assert chunks[0].id.startswith("doc-net-pd1-") and "-e2e-udp-s1-c1" in chunks[0].id
    entry["source"]["files"] = [{"file": "e2e/udp.rst", "sections": ["TCP Segment Format"]}]
    only, prov = ing.build_chunks(entry, "net", chunk_size=800, overlap=120, root=tmp_path)
    assert [c.section for c in only] == ["e2e/udp.rst#TCP Segment Format"] and "-s2-c1" in only[0].id  # index kept
    assert prov["sections"] == {"e2e/udp.rst": ["TCP Segment Format"]}
    entry["source"]["files"] = [{"file": "e2e/udp.rst", "sections": ["No Such Section"]}]
    with pytest.raises(ValueError, match="sections not found"):
        ing.build_chunks(entry, "net", chunk_size=800, overlap=120, root=tmp_path)
    entry["source"]["files"] = ["e2e/udp.rst"]
    entry["source"]["sha256_of_files"] = {"e2e/udp.rst": "f" * 64}
    with pytest.raises(ValueError, match="changed since the manifest"):
        ing.build_chunks(entry, "net", chunk_size=800, overlap=120, root=tmp_path)
    entry["source"]["files"] = []
    with pytest.raises(ValueError, match="lists no source files"):
        ing.build_chunks(entry, "net", chunk_size=800, overlap=120, root=tmp_path)


def test_manifest_sources_match_the_files_on_disk():
    manifest = json.loads((REPO / "data" / "corpus_manifest.json").read_text(encoding="utf-8"))
    for key, entry in manifest["domains"].items():
        src = entry["source"]
        if src["type"] == "pdf":
            path = (REPO / src["path"]).resolve()
            if not path.exists():
                pytest.skip(f"{path} not present in this checkout")
            assert ing.sha256_file(path) == src["sha256"], key
    assert manifest["domains"]["net_v2"]["license"] == "CC BY 4.0"


# --------------------------------------------------------------------------- #
# Links
# --------------------------------------------------------------------------- #

def test_neo4j_cosine_score_is_one_plus_cos_over_two():
    assert ing.neo4j_cosine_score([1, 0], [1, 0]) == pytest.approx(1.0)
    assert ing.neo4j_cosine_score([1, 0], [0, 1]) == pytest.approx(0.5)
    assert ing.neo4j_cosine_score([1, 0], [-1, 0]) == pytest.approx(0.0)


def test_links_are_top_k_within_the_domain_above_the_floor():
    concepts = [{"id": "a"}, {"id": "b"}]
    links = ing.plan_links(concepts, [[1, 0], [0, 1]], ["c1", "c2", "c3"], [[1, 0], [0.9, 0.1], [-1, 0]],
                           top_k=2, min_score=0.35)
    assert [(l["concept_id"], l["chunk_id"]) for l in links] == [("a", "c1"), ("a", "c2"), ("b", "c2"), ("b", "c1")]
    assert ing.plan_links(concepts[:1], [[1, 0]], ["c3"], [[-1, 0]], min_score=0.35) == []


# --------------------------------------------------------------------------- #
# Apply: one transaction, rollback on any integrity problem
# --------------------------------------------------------------------------- #

class FakeResult(list):
    def consume(self):
        return None

    def single(self):
        return self[0]


NET, QC = "Computer Networks", "Quantum Computing"
EMB = [0.1] * ing.EMBEDDING_DIM


class FakeTx:
    """An in-memory graph that executes each query apply_in_tx runs (matched by identity)."""

    def __init__(self, *, concepts=(("net-a", NET), ("q-a", QC)), on_delete=None, drop_link=False,
                 extra_rels=(), rollback_error=None):
        self.nodes: dict[str, dict] = {}
        self.rels: list[tuple[str, str, str]] = []
        for cid, dom in concepts:
            self.add(cid, {"Concept"}, domain=dom)
        self.add("qdoc", {"PDFDocument"}, domain=QC, file_name="qc.pdf", sha256="q", corpus_version="v")
        self.add("q1", {"PDFChunk"}, domain=QC, content="qubit", embedding=list(EMB))
        self.add("ndoc-old", {"PDFDocument"}, domain=NET, file_name="toc.pdf", sha256="n", corpus_version="toc")
        self.add("old1", {"PDFChunk"}, domain=NET, content="toc", embedding=list(EMB))
        self.add("upload", {"PDFChunk"}, content="student upload", embedding=list(EMB))   # no domain
        self.add("s1", {"Student"})
        self.rels += [("HAS_CHUNK", "qdoc", "q1"), ("HAS_CHUNK", "ndoc-old", "old1")]
        if "q-a" in self.nodes:
            self.rels += [("COVERS_CONCEPT", "q1", "q-a"), ("HAS_MASTERY", "s1", "q-a")]
        if "net-a" in self.nodes:
            self.rels.append(("COVERS_CONCEPT", "old1", "net-a"))
        self.rels += list(extra_rels)
        self.on_delete, self.drop_link, self.rollback_error = on_delete, drop_link, rollback_error
        self.queries, self.committed, self.rolled_back = [], False, False

    def add(self, nid, labels, **props):
        self.nodes[nid] = {"labels": set(labels), "props": props}

    def _dom(self, nid):
        return self.nodes[nid]["props"].get("domain")

    def _is_target(self, nid, domain):
        n = self.nodes[nid]
        return bool(n["labels"] & {"PDFChunk", "PDFDocument"}) and n["props"].get("domain") == domain

    def run(self, q, **p):
        self.queries.append(q)
        nodes, rels = self.nodes, self.rels
        dom = lambda nid: self._dom(nid) or ing.NO_DOMAIN  # noqa: E731
        if q is ing.Q_CONCEPT_STATE:
            return FakeResult({"id": i, "unlocks": [b for t, a, b in rels if t == "IS_PREREQUISITE_FOR" and a == i]}
                              for i in sorted(nodes) if "Concept" in nodes[i]["labels"] and self._dom(i) == p["domain"])
        if q is ing.Q_TARGET_RELS:
            groups: dict = {}
            for t, a, b in rels:
                if self._is_target(a, p["domain"]) or self._is_target(b, p["domain"]):
                    k = (t, tuple(sorted(nodes[a]["labels"])), self._dom(a), tuple(sorted(nodes[b]["labels"])), self._dom(b))
                    groups[k] = groups.get(k, 0) + 1
            return FakeResult({"type": k[0], "from_labels": list(k[1]), "from_domain": k[2], "to_labels": list(k[3]),
                               "to_domain": k[4], "n": n} for k, n in groups.items())
        if q is ing.Q_CHUNK_STATE:
            return FakeResult({"domain": dom(i), "id": i, "content": nodes[i]["props"].get("content"),
                               "embedding": nodes[i]["props"].get("embedding")}
                              for i in sorted(nodes) if "PDFChunk" in nodes[i]["labels"])
        if q is ing.Q_DOC_STATE:
            return FakeResult({"domain": dom(i), "id": i, **{k: nodes[i]["props"].get(k) for k in
                                                               ("file_name", "sha256", "corpus_version")}}
                              for i in sorted(nodes) if "PDFDocument" in nodes[i]["labels"])
        if q is ing.Q_LINK_COUNTS:
            counts: dict = {}
            for t, a, b in rels:
                if t == "COVERS_CONCEPT":
                    counts[(dom(a), dom(b))] = counts.get((dom(a), dom(b)), 0) + 1
            return FakeResult({"chunk_domain": a, "concept_domain": b, "links": n} for (a, b), n in counts.items())
        if q is ing.Q_NODES_OUTSIDE:
            return FakeResult({"labels": sorted(nodes[i]["labels"]), "domain": dom(i), "n": 1}
                              for i in nodes if not self._is_target(i, p["domain"]))
        if q is ing.Q_RELS_OUTSIDE:
            counts = {}
            for t, a, b in rels:
                if not (self._is_target(a, p["domain"]) or self._is_target(b, p["domain"])):
                    counts[t] = counts.get(t, 0) + 1
            return FakeResult({"type": t, "n": n} for t, n in counts.items())
        if q is ing.Q_DELETE_DOMAIN:
            gone = {i for i in nodes if self._is_target(i, p["domain"])}
            self.rels = [r for r in rels if r[1] not in gone and r[2] not in gone]
            for i in gone:
                del nodes[i]
            if self.on_delete:
                self.on_delete(self)
        elif q is ing.Q_CREATE_DOC:
            self.add(p["id"], {"PDFDocument"}, **{k: v for k, v in p.items() if k != "id"})
        elif q is ing.Q_CREATE_CHUNKS:
            for c in p["batch"]:
                if c["document_id"] in nodes:
                    self.add(c["id"], {"PDFChunk"}, **{k: v for k, v in c.items() if k != "id"})
                    self.rels.append(("HAS_CHUNK", c["document_id"], c["id"]))
        elif q is ing.Q_CREATE_LINKS:
            n = 0
            for l in p["links"]:
                ok = (l["chunk_id"] in nodes and l["concept_id"] in nodes and self._dom(l["chunk_id"]) == p["domain"]
                      and self._dom(l["concept_id"]) == p["domain"])
                if ok:
                    self.rels.append(("COVERS_CONCEPT", l["chunk_id"], l["concept_id"]))
                    n += 1
            return FakeResult([{"n": n - int(self.drop_link)}])
        return FakeResult()

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True
        if self.rollback_error:
            raise self.rollback_error


GOOD_INDEX = {"name": "pdf_chunk_embedding", "labelsOrTypes": ["PDFChunk"], "properties": ["embedding"], "state": "ONLINE",
              "options": {"indexConfig": {"vector.dimensions": 384, "vector.similarity_function": "COSINE",
                                          "vector.quantization.type": "BINARY"}}}


class FakeDriver:
    def __init__(self, tx, index_rows=(GOOD_INDEX,)):
        self.tx, self.index_rows, self.began, self.closed = tx, list(index_rows), False, False

    def close(self):
        self.closed = True

    def session(self):
        driver = self

        class S:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute_read(self, fn):
                return fn(SimpleNamespace(run=lambda q, **p: FakeResult(driver.index_rows) if q is ing.Q_VECTOR_INDEXES
                                          else pytest.fail(f"unexpected read: {q}")))

            def begin_transaction(self):
                driver.began = True
                return driver.tx
        return S()


KW = dict(domain=NET, document={"id": "doc", "file_name": "net_systems_approach", "domain": NET, "sha256": "s",
                                "page_count": 1, "embedding_model": "m", "corpus_version": "pd", "license": "CC BY 4.0",
                                "source": "{}"},
          chunks=[{"id": "n1", "document_id": "doc", "domain": NET, "content": "tcp", "embedding": list(EMB)},
                  {"id": "n2", "document_id": "doc", "domain": NET, "content": "udp", "embedding": list(EMB)}],
          links=[{"concept_id": "net-a", "chunk_id": "n1", "relevance_score": 0.9}])


def test_apply_replaces_only_the_domain_and_commits():
    tx = FakeTx()
    report = ing.apply_to_neo4j(FakeDriver(tx), **KW)
    assert tx.committed and not tx.rolled_back
    assert {i for i, n in tx.nodes.items() if n["props"].get("domain") == NET and "PDFChunk" in n["labels"]} == {"n1", "n2"}
    assert "old1" not in tx.nodes and "ndoc-old" not in tx.nodes
    for section in ("chunks", "documents", "links"):
        assert report["before"][section][QC] == report["after"][section][QC]
    assert report["before"]["chunks"][ing.NO_DOMAIN] == report["after"]["chunks"][ing.NO_DOMAIN]   # uploads untouched
    assert report["before"]["rels_outside"] == report["after"]["rels_outside"]
    assert report["after"]["links"][NET] == {NET: 1} and report["links_created"] == 1
    assert report["vector_index"]["dimensions"] == 384


def _corrupt(fn):
    return {"on_delete": fn}


def _detach_delete(g, nid):
    """What a stray DETACH DELETE of another node would do."""
    g.rels[:] = [r for r in g.rels if nid not in (r[1], r[2])]
    g.nodes.pop(nid)


@pytest.mark.parametrize("fault, message", [
    (_corrupt(lambda g: g.nodes["q1"]["props"].update(content="oops")), "chunks of domain 'Quantum Computing' changed"),
    (_corrupt(lambda g: g.nodes["q1"]["props"].update(embedding=[0.2] * 384)), "chunks of domain 'Quantum Computing' changed"),
    (_corrupt(lambda g: g.nodes["q1"]["props"].pop("embedding")), "chunks of domain 'Quantum Computing' changed"),
    (_corrupt(lambda g: g.nodes["upload"]["props"].update(content="x")), "chunks of domain '<none>' changed"),
    (_corrupt(lambda g: g.nodes["qdoc"]["props"].update(sha256="x")), "documents of domain 'Quantum Computing' changed"),
    (_corrupt(lambda g: g.rels.remove(("COVERS_CONCEPT", "q1", "q-a"))), "links of domain 'Quantum Computing' changed"),
    (_corrupt(lambda g: g.rels.remove(("HAS_MASTERY", "s1", "q-a"))), "rels_outside changed"),
    (_corrupt(lambda g: _detach_delete(g, "s1")), "nodes_outside changed"),
    (_corrupt(lambda g: _detach_delete(g, "q-a")), "links of domain 'Quantum Computing' changed"),
    ({"drop_link": True}, "created 0 links, expected 1"),
    ({"concepts": (("q-a", QC),)}, "no Concept nodes"),
])
def test_apply_rolls_back_on_any_integrity_problem(fault, message):
    tx = FakeTx(**fault)
    with pytest.raises(ing.IntegrityError, match=message):
        ing.apply_to_neo4j(FakeDriver(tx), **KW)
    assert tx.rolled_back and not tx.committed


@pytest.mark.parametrize("rel", [("COVERS_CONCEPT", "old1", "q-a"),     # a Networks chunk linked to a QC concept
                                 ("READ", "s1", "old1"),                # any other node pointing at the corpus
                                 ("HAS_CHUNK", "qdoc", "old1")])        # another domain's document
def test_delete_is_refused_if_it_would_remove_a_foreign_relationship(rel):
    tx = FakeTx(extra_rels=[rel])
    with pytest.raises(ing.IntegrityError, match="refusing to DETACH DELETE"):
        ing.apply_to_neo4j(FakeDriver(tx), **KW)
    assert ing.Q_DELETE_DOMAIN not in tx.queries and tx.rolled_back and "old1" in tx.nodes


def test_a_link_to_another_domains_concept_is_not_created():
    tx = FakeTx()
    kw = {**KW, "links": [{"concept_id": "q-a", "chunk_id": "n1", "relevance_score": 0.9}]}
    with pytest.raises(ing.IntegrityError, match="created 0 links, expected 1"):
        ing.apply_to_neo4j(FakeDriver(tx), **kw)
    assert tx.rolled_back


def test_target_chunks_must_carry_384_d_embeddings():
    tx = FakeTx()
    kw = {**KW, "chunks": [{**KW["chunks"][0], "embedding": [0.1] * 3}, KW["chunks"][1]]}
    with pytest.raises(ing.IntegrityError, match="non-384-d embedding"):
        ing.apply_to_neo4j(FakeDriver(tx), **kw)


def test_a_failing_rollback_keeps_the_original_integrity_error():
    tx = FakeTx(drop_link=True, rollback_error=ConnectionError("socket closed"))
    progress: dict = {}
    with pytest.raises(ing.IntegrityError, match="created 0 links") as info:
        ing.apply_to_neo4j(FakeDriver(tx), progress=progress, **KW)
    assert any("tx.rollback() also failed (ConnectionError: socket closed)" in n for n in info.value.__notes__)
    assert progress["rolled_back"] is False and progress["stage"] == "transaction"


@pytest.mark.parametrize("change, message", [
    ({"options": {"indexConfig": {"vector.dimensions": 768, "vector.similarity_function": "COSINE"}}}, "768 dimensions"),
    ({"options": {"indexConfig": {"vector.dimensions": 384, "vector.similarity_function": "EUCLIDEAN"}}}, "similarity"),
    ({"state": "POPULATING"}, "ONLINE"),
    ({"labelsOrTypes": ["Concept"]}, "expected \\['PDFChunk'\\]"),
    ({"name": "other_index"}, "found 0"),
])
def test_the_live_vector_index_must_match_before_any_write(change, message):
    tx = FakeTx()
    driver = FakeDriver(tx, index_rows=[{**GOOD_INDEX, **change}])
    with pytest.raises(ing.IntegrityError, match=message):
        ing.apply_to_neo4j(driver, **KW)
    assert not driver.began and tx.queries == []


def test_check_vector_index_reports_the_config():
    assert ing.check_vector_index([GOOD_INDEX]) == {"name": "pdf_chunk_embedding", "labels": ["PDFChunk"],
                                                    "properties": ["embedding"], "state": "ONLINE", "dimensions": 384,
                                                    "similarity": "cosine", "quantization": "BINARY"}


# --------------------------------------------------------------------------- #
# run(): refusals, --apply preconditions, dimensions, failure summary
# --------------------------------------------------------------------------- #

def _args(tmp_path, **kw):
    base = dict(source="net", manifest=REPO / "data" / "corpus_manifest.json", apply=False, dry_run=True,
                smoke_test=False, max_samples=None, seed=42, run_id=None, no_cache=False, artifacts_root=tmp_path)
    return argparse.Namespace(**{**base, **kw})


def test_ood_domains_are_refused(tmp_path):
    manifest = {"chunker": {"chunk_size": 800, "overlap": 120}, "embedding_model": "x",
                "linking": {"top_k_per_concept": 8, "min_score": 0.35},
                "domains": {"os": {"domain": "Operating Systems", "corpus_version": "v", "source": {}}}}
    m = tmp_path / "m.json"
    m.write_text(json.dumps(manifest))
    with pytest.raises(SystemExit, match="refusing domain 'os'"):
        ing.run(_args(tmp_path, source="os", manifest=m))


def test_apply_cannot_be_a_smoke_test(tmp_path):
    pdf = REPO.parent / "Kurose_Ross_TOC_8E.pdf"
    if not pdf.exists():
        pytest.skip("source PDF not present")
    with pytest.raises(SystemExit, match="cannot be combined"):
        ing.run(_args(tmp_path, apply=True, smoke_test=True), encode=lambda texts: [[0.0] * 3 for _ in texts])


def test_dry_run_writes_chunks_links_and_summary_offline(tmp_path):
    pdf = REPO.parent / "Kurose_Ross_TOC_8E.pdf"
    if not pdf.exists():
        pytest.skip("source PDF not present")
    fake = lambda texts: [[1.0, float(i % 3)] + [0.0] * 382 for i in range(len(texts))]  # noqa: E731
    out = ing.run(_args(tmp_path, smoke_test=True), encode=fake,
                  driver_factory=lambda: pytest.fail("dry run must not connect"))
    d = Path(out["artifacts"])
    rows = [json.loads(l) for l in (d / "corpus_net.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(rows) == out["n_chunks"] <= ing.SMOKE_MAX_CHUNKS and len(rows[0]["embedding"]) == 384
    assert json.loads((d / "summary.json").read_text())["provenance"]["sha256"].startswith("f23a87")
    assert set(out["links_per_concept"]) == {c["id"] for c in ing.load_curriculum("net")}



FAKE_384 = lambda texts: [[1.0, float(i % 3)] + [0.0] * 382 for i in range(len(texts))]  # noqa: E731


def _approved_rst_manifest(tmp_path, **entry_overrides):
    """A complete, approved rst_dir manifest entry for the Networks domain (key 'net')."""
    src = tmp_path / "src"
    (src / "e2e").mkdir(parents=True)
    (src / "e2e" / "udp.rst").write_text(RST, encoding="utf-8")
    (src / "LICENSE").write_bytes(b"CC BY 4.0\n")
    entry = {"domain": NET, "domain_key": "net", "corpus_version": "pd-test", "status": "approved", "license": "CC BY 4.0",
             "source": {"type": "rst_dir", "path": str(src), "files": ["e2e/udp.rst"],
                        "sha256_of_files": {"e2e/udp.rst": ing.sha256_file(src / "e2e" / "udp.rst")},
                        "license_file": {"path": "LICENSE", "sha256": ing.sha256_file(src / "LICENSE")}}}
    entry.update(entry_overrides)
    manifest = {"chunker": {"chunk_size": 800, "overlap": 120}, "embedding_model": "all-MiniLM-L6-v2",
                "embedding_dimensions": 384, "linking": {"top_k_per_concept": 8, "min_score": 0.35},
                "domains": {"net_test": entry}}
    m = tmp_path / "m.json"
    m.write_text(json.dumps(manifest), encoding="utf-8")
    return m, manifest


def test_ood_domains_are_refused_by_name_too(tmp_path):
    manifest = {"chunker": {"chunk_size": 800, "overlap": 120}, "embedding_model": "x",
                "linking": {"top_k_per_concept": 8, "min_score": 0.35},
                "domains": {"net_x": {"domain": "Operating Systems", "domain_key": "net", "corpus_version": "v", "source": {}},
                            "api2": {"domain": "  rest api design ", "corpus_version": "v", "source": {}}}}
    m = tmp_path / "m.json"
    m.write_text(json.dumps(manifest))
    for source in ("net_x", "api2"):
        with pytest.raises(SystemExit, match="refusing domain .*out-of-corpus"):
            ing.run(_args(tmp_path, source=source, manifest=m))


def test_apply_needs_an_approved_fully_pinned_entry():
    manifest = json.loads((REPO / "data" / "corpus_manifest.json").read_text(encoding="utf-8"))
    assert manifest["embedding_dimensions"] == ing.EMBEDDING_DIM
    net_v2 = manifest["domains"]["net_v2"]
    assert net_v2["status"] == "approved" and ing.apply_requirements(net_v2) == []    # the live, approved entry
    assert ing.apply_requirements({**net_v2, "status": "dry_run"}) == [
        "status is 'dry_run'; --apply needs one of ('approved',) (set after the dry run was reviewed)"]
    unpinned = json.loads(json.dumps(net_v2))
    unpinned["status"] = "approved"
    del unpinned["source"]["sha256_of_files"]["e2e/tcp.rst"]
    del unpinned["source"]["license_file"]["sha256"]
    problems = ing.apply_requirements(unpinned)
    assert any("no pinned sha256 for: ['e2e/tcp.rst']" in p for p in problems)
    assert any("license_file with a path and a pinned sha256" in p for p in problems)
    old_pdf = manifest["domains"]["db"]                                    # pre-Phase 5: no license file
    assert any("license_file" in p for p in ing.apply_requirements({**old_pdf, "status": "approved"}))


def test_apply_refusal_happens_before_any_work(tmp_path):
    manifest = json.loads((REPO / "data" / "corpus_manifest.json").read_text(encoding="utf-8"))
    manifest["domains"]["net_v2"]["status"] = "dry_run"                       # an unapproved copy
    m = tmp_path / "manifest_unapproved.json"
    m.write_text(json.dumps(manifest), encoding="utf-8")
    out = tmp_path / "artifacts"
    with pytest.raises(SystemExit, match="--apply refused for 'net_v2': status is 'dry_run'"):
        ing.run(_args(out, source="net_v2", manifest=m, apply=True), encode=lambda t: pytest.fail("must not encode"),
                driver_factory=lambda: pytest.fail("must not connect"))
    assert not out.exists()


def test_net_v2_dry_run_still_works_without_approval(tmp_path):
    out = ing.run(_args(tmp_path, source="net_v2", smoke_test=True), encode=FAKE_384,
                  driver_factory=lambda: pytest.fail("dry run must not connect"))
    assert out["n_chunks"] == ing.SMOKE_MAX_CHUNKS and out["embedding_dimensions"] == 384
    assert out["provenance"]["corpus_file_name"] == "net_systems_approach" and "neo4j" not in out


def test_embeddings_must_be_384_d(tmp_path):
    with pytest.raises(ValueError, match="chunk embedding #0 is 2-d, expected 384-d"):
        ing.run(_args(tmp_path, source="net_v2", smoke_test=True), encode=lambda texts: [[1.0, 0.0] for _ in texts])
    with pytest.raises(ValueError, match="non-finite"):
        ing.check_embedding_dims([[float("nan")] * 384], "chunk")


def test_a_successful_apply_names_the_multi_file_document_after_the_corpus(tmp_path):
    m, _ = _approved_rst_manifest(tmp_path)
    tx = FakeTx(concepts=[(c["id"], NET) for c in ing.load_curriculum("net")] + [("q-a", QC)])
    out = ing.run(_args(tmp_path, source="net_test", manifest=m, apply=True), encode=FAKE_384,
                  driver_factory=lambda: FakeDriver(tx))
    docs = [n for n in tx.nodes.values() if "PDFDocument" in n["labels"] and n["props"].get("domain") == NET]
    assert len(docs) == 1 and docs[0]["props"]["file_name"] == "src"                # the corpus directory
    assert out["neo4j"]["status"] == "committed" and tx.committed
    summary = json.loads((Path(out["artifacts"]) / "summary.json").read_text(encoding="utf-8"))
    assert summary["neo4j"]["status"] == "committed" and summary["neo4j"]["vector_index"]["dimensions"] == 384


def test_a_failed_apply_still_writes_the_summary_with_the_reason(tmp_path):
    m, _ = _approved_rst_manifest(tmp_path)
    tx = FakeTx(on_delete=lambda g: g.nodes["q1"]["props"].update(content="oops"))
    driver = FakeDriver(tx)
    with pytest.raises(ing.IntegrityError, match="Quantum Computing") as info:
        ing.run(_args(tmp_path, source="net_test", manifest=m, apply=True), encode=FAKE_384, driver_factory=lambda: driver)
    run_dirs = [d for d in tmp_path.iterdir() if d.is_dir() and d.name.startswith("corpus_ingest-")]
    summary = json.loads((run_dirs[0] / "summary.json").read_text(encoding="utf-8"))
    assert summary["neo4j"]["status"] == "failed" and summary["neo4j"]["stage"] == "transaction"
    assert summary["neo4j"]["rolled_back"] is True and summary["neo4j"]["outcome"] == "rolled back: nothing committed"
    assert summary["neo4j"]["error_type"] == "IntegrityError" and "Quantum Computing" in summary["neo4j"]["error"]
    assert (run_dirs[0] / "config.json").exists() and driver.closed and tx.rolled_back and not tx.committed
    assert any("summary written to" in n for n in info.value.__notes__)


def test_an_index_mismatch_is_recorded_as_nothing_written(tmp_path):
    m, _ = _approved_rst_manifest(tmp_path)
    driver = FakeDriver(FakeTx(), index_rows=[{**GOOD_INDEX, "state": "FAILED"}])
    with pytest.raises(ing.IntegrityError):
        ing.run(_args(tmp_path, source="net_test", manifest=m, apply=True), encode=FAKE_384, driver_factory=lambda: driver)
    run_dir = next(d for d in tmp_path.iterdir() if d.name.startswith("corpus_ingest-"))
    neo = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))["neo4j"]
    assert neo["stage"] == "index_check" and neo["outcome"].startswith("nothing written") and not driver.began


def test_a_pdf_license_file_is_checked_next_to_the_pdf(tmp_path):
    pdf = make_pdf(tmp_path / "net.pdf", ["Sliding windows. " * 40])
    (tmp_path / "LICENSE.txt").write_bytes(b"license\n")
    entry = {"domain": NET, "corpus_version": "t1",
             "source": {"type": "pdf", "path": "net.pdf", "license_file": {"path": "LICENSE.txt", "sha256": "0" * 64}}}
    with pytest.raises(ValueError, match="license file 'LICENSE.txt' changed"):
        ing.build_chunks(entry, "net", chunk_size=300, overlap=50, root=tmp_path)
    entry["source"]["license_file"]["sha256"] = ing.sha256_file(tmp_path / "LICENSE.txt")
    _, prov = ing.build_chunks(entry, "net", chunk_size=300, overlap=50, root=tmp_path)
    assert prov["corpus_file_name"] == "net.pdf" and prov["license_sha256"] == entry["source"]["license_file"]["sha256"]


# --------------------------------------------------------------------------- #
# Turn bench: Phase 5 logging
# --------------------------------------------------------------------------- #

def test_swap_kind_recognises_the_grounding_note():
    from eval.bench_turn_latency import classify_swap
    from src.agents.answer_hygiene import GROUNDING_NOTE
    from src.agents.tutor_agent import _make_youtube_links

    draft = "### TCP\nbody"
    assert classify_swap(draft, draft + GROUNDING_NOTE, False) == "grounding_note"
    assert classify_swap(draft, draft + GROUNDING_NOTE + _make_youtube_links("TCP"), False) == "grounding_note"
    assert classify_swap(draft, draft + _make_youtube_links("TCP"), False) == "video_suffix"
    assert classify_swap(draft, draft + GROUNDING_NOTE + "x", False) == "other"


def test_phase5_policies_are_refused_on_the_phase4_test_split():
    from eval.bench_turn_latency import parse_args, test_split_refusal

    assert "never run on the Phase 4 router test split" in test_split_refusal(
        parse_args(["--split", "test", "--crag-policy", "crag_v2"]))
    assert "never run" in test_split_refusal(parse_args(["--split", "test", "--retrieval-gate", "v2"]))
    assert test_split_refusal(parse_args(["--split", "dev", "--crag-policy", "crag_v2"])) is None
    assert test_split_refusal(parse_args(["--split", "test"])) is None          # the Phase 4 measurement itself
    assert "never run" in test_split_refusal(parse_args(["--split", "test", "--concept-video-links", "on"]))
    assert parse_args([]).concept_video_links == "off"


def test_phase5_fields_log_ids_context_and_crag_detail():
    from eval.bench_turn_latency import phase5_fields, phase5_summary

    meta = {"retrieval": {"policy": "v2", "concept_ids": ["net-udp"], "chunk_ids": ["n1"], "gate_score": 0.8,
                          "tau_gate": 0.4, "scores": {"chunk:n1": 0.8}},
            "abstained": False, "crag": {"policy": "crag_v2", "decision": "note"}}
    f = phase5_fields({"retrieved_context": "ctx"}, meta, "final *Quick Check:* q", "draft Quick check")
    assert f["retrieved_ids"] == ["net-udp", "n1"] and f["scores"]["gate_score"] == 0.8
    assert f["retrieved_context_sha256"] and f["final_quick_check"] and f["draft_quick_check"]
    s = phase5_summary([f, {**f, "final_quick_check": False, "final_meta_language": ["CONTEXT"],
                            "abstained": True, "crag": {"policy": "crag_v2", "decision": "grounded"}}])
    assert s == {"abstained": 1, "final_meta_language": 1,
                 "quick_check_retained": {"n_drafts_with_check": 2, "n_retained": 1},
                 "crag_decisions": {"grounded": 1, "note": 1}}


# --------------------------------------------------------------------------- #
# CRAG audit
# --------------------------------------------------------------------------- #

def test_audit_flags():
    from eval import audit_crag_rewrites as au
    from src.agents.tutor_agent import _make_youtube_links

    student = "Spliceosomes remove exons and splice introns together to form the mature mRNA transcript."
    assert au.verdict_quotes_student('UNGROUNDED: The claim that "spliceosomes remove exons and splice introns '
                                     'together" is unsupported.', student)
    assert au.verdict_quotes_student("UNGROUNDED: " + student, student)
    assert not au.verdict_quotes_student("UNGROUNDED: the context does not mention RAID 5.", student)
    final = "The CONTEXT does not provide this. I cannot answer." + _make_youtube_links("Example:")
    assert au.body(final).endswith("I cannot answer.") and au.video_topic(final) == "Example:"
    row = au.audit_turn({"qid": "bio:1", "domain": "bio", "swap_kind": "crag_rewrite", "input": student,
                         "draft_text": "*Quick Check:* q?", "final_text": final},
                        ood_domains=["os", "api"], cache_texts=["x", "UNGROUNDED: " + student, au.body(final)])
    assert row["verdict_source"] == "cache" and row["verdict_quotes_student"] and row["heuristic_cause"] == "verdict_quotes_student"
    assert row["final_meta_language"] and row["hedge"] and row["quick_check_lost"] and row["generic_video_heading"]


# --------------------------------------------------------------------------- #
# Offline coverage bench
# --------------------------------------------------------------------------- #

def test_coverage_questions_never_include_test_items():
    import numpy as np

    from eval import bench_net_coverage as cov
    from eval.router_splits import load_router_split, router_items

    qs = cov.dev_questions("net")
    test_texts = {it.text for it in router_items(load_router_split(42), "test") if it.domain == "net"}
    ragas = json.loads(cov.RAGAS_SPLIT.read_text(encoding="utf-8"))["domains"]["net"]
    assert len(qs) == 14 + 16 + len(ragas["val"])
    assert not test_texts & {q["text"] for q in qs}
    assert all(q["split"] in ("train", "val") for q in qs)
    assert not {f"ragas:net:{i}" for i in ragas["test"]} & {q["qid"] for q in qs}

    rows = [{"id": "b"}, {"id": "a"}, {"id": "c"}]
    emb = np.asarray([[1.0, 0.0], [1.0, 0.0], [0.0, 1.0]])
    assert [r["id"] for r, _ in cov.retrieve(np.asarray([1.0, 0.0]), rows, emb, 2)] == ["a", "b"]   # tie -> id
    s = cov.summarize([{"best_ce": 0.5, "best_cosine": 0.4}, {"best_ce": 0.1, "best_cosine": 0.2}], 0.35)
    assert s["share_ge_tau_abstain"] == 0.5 and s["n"] == 2
    p90 = cov.summarize([{"best_ce": x / 10, "best_cosine": 0.0} for x in range(11)], 0.35)["best_ce_p90"]
    assert abs(p90 - 0.9) < 1e-12                                   # 0.0..1.0 -> inclusive p90 = 0.9
    assert cov.summarize([{"best_ce": 0.3, "best_cosine": 0.0}], 0.35)["best_ce_p90"] == 0.3


def test_bench_logs_the_full_crag_trace_from_server_state():
    from eval.bench_turn_latency import phase5_fields

    full = {"policy": "crag_v2", "decision": "note", "verification": '{"claims": []}', "claims_kept": []}
    view = {"policy": "crag_v2", "decision": "note", "claim_counts": {"kept": 0}}
    f = phase5_fields({"retrieved_context": "ctx", "crag": full}, {"crag": view}, "final", "draft")
    assert f["crag"] == full                                     # audit_crag_rewrites reads crag.verification


def test_audit_docstring_matches_its_thresholds():
    from eval import audit_crag_rewrites as au

    doc = au.verdict_quotes_student.__doc__
    assert "> 0.8 " in doc and "> 0.85" in doc
    student = "the buffer pool keeps every page in memory forever"
    # a whole-verdict restatement just under 0.85 is not flagged
    assert not au.verdict_quotes_student("UNGROUNDED: the disk keeps every page somewhere else", student)
    assert au.verdict_quotes_student("UNGROUNDED: " + student, student)


def test_s7_is_fixed_no_api_code_deletes_the_whole_corpus():
    import re

    ledger = (REPO / "eval" / "KNOWN_DATA_ISSUES.md").read_text(encoding="utf-8")
    assert "### S7. A documents endpoint deletes the whole curriculum corpus (fixed 2026-12-15)" in ledger
    # An unscoped match of every chunk or document followed by a delete, anywhere in the API.
    unscoped = re.compile(r"MATCH \(\w+:(?:PDFChunk|PDFDocument)\)\s*(?:DETACH\s+)?DELETE")
    hits = [f"{path.relative_to(REPO)}:{i}" for path in sorted((REPO / "src" / "api").rglob("*.py"))
            for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1) if unscoped.search(line)]
    assert hits == []
