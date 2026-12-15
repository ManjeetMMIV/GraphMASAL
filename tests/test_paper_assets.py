"""Tests for eval/paper_assets.py: provenance rules, JSON paths, arithmetic, formatting, macros, build/check."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from eval import paper_assets as pa
from eval.paper_assets import ProvenanceError, RunSpec, Source


# --------------------------------------------------------------------------- #
# fixtures: a fake artifacts root with one clean run
# --------------------------------------------------------------------------- #
RUN = "bench-20260101-000000-abc1234-s42"


def _write_run(root: Path, run_id: str = RUN, *, dirty=False, smoke=False, block_id=None,
               summary=None) -> None:
    d = root / run_id
    d.mkdir(parents=True, exist_ok=True)
    run = {"run_id": block_id or run_id, "git_sha": "abc1234", "git_dirty": dirty, "smoke_test": smoke,
           "created_at": "2026-01-01T00:00:00"}
    (d / "config.json").write_text(json.dumps({"run": run}), encoding="utf-8")
    summary = summary if summary is not None else {
        "metrics": {"acc": 0.97857, "n": 140, "p": 0.03125, "fam": 2,
                    "rows": [{"k": "a", "v": 1.0, "n": 1}, {"k": "a", "v": 3.0, "n": 3}, {"k": "b", "v": 10.0, "n": 1}]}}
    (d / "summary.json").write_text(json.dumps(summary), encoding="utf-8")


@pytest.fixture
def src(tmp_path: Path) -> Source:
    _write_run(tmp_path)
    return Source(root=tmp_path, label="test")


def _spec(**kw) -> RunSpec:
    base = dict(alias="r", run_id=RUN, files=("summary.json", "config.json"), label="Used for X")
    base.update(kw)
    return RunSpec(**base)


# --------------------------------------------------------------------------- #
# validate_run
# --------------------------------------------------------------------------- #
def test_validate_run_accepts_clean_run(src):
    info = pa.validate_run(_spec(), src)
    assert info.git_sha == "abc1234"
    assert set(info.file_sha256) == {"summary.json", "config.json"}


@pytest.mark.parametrize("kw, msg", [({"dirty": True}, "git_dirty"), ({"dirty": None}, "git_dirty"),
                                     ({"smoke": True}, "smoke"), ({"block_id": "other"}, "run block names")])
def test_validate_run_rejects_dirty_smoke_or_mislabelled(tmp_path, kw, msg):
    _write_run(tmp_path, **kw)
    with pytest.raises(ProvenanceError, match=msg):
        pa.validate_run(_spec(), Source(root=tmp_path, label="t"))


def test_validate_run_requires_matching_lock(src, tmp_path):
    locks = tmp_path / "locks"
    locks.mkdir()
    with pytest.raises(ProvenanceError, match="not found"):
        pa.validate_run(_spec(lock="l.json"), src, locks_dir=locks)
    (locks / "l.json").write_text(json.dumps({"first_run": {"run_id": "someone-else"}}), encoding="utf-8")
    with pytest.raises(ProvenanceError, match="first_run"):
        pa.validate_run(_spec(lock="l.json"), src, locks_dir=locks)
    (locks / "l.json").write_text(json.dumps({"first_run": {"run_id": RUN}}), encoding="utf-8")
    assert pa.validate_run(_spec(lock="l.json"), src, locks_dir=locks).lock_sha256


def test_lock_hash_ignores_line_endings(src, tmp_path):
    """A lock checked out with CRLF (core.autocrlf) or LF hashes the same, so provenance verifies on any OS."""
    shas = []
    for i, eol in enumerate(("\n", "\r\n")):
        locks = tmp_path / f"locks{i}"
        locks.mkdir()
        body = json.dumps({"first_run": {"run_id": RUN}, "ids": ["a", "b"]}, indent=2).replace("\n", eol)
        (locks / "l.json").write_bytes(body.encode("utf-8"))
        shas.append(pa.validate_run(_spec(lock="l.json"), src, locks_dir=locks).lock_sha256)
    assert shas[0] == shas[1]


def test_missing_file_is_an_error(src):
    with pytest.raises(ProvenanceError, match="missing"):
        pa.validate_run(_spec(files=("summary.json", "config.json", "nope.json")), src)


# --------------------------------------------------------------------------- #
# resolve_path
# --------------------------------------------------------------------------- #
DOC = {"a": {"b": [10, 20, 30]}, "rows": [{"k": "x", "v": 2, "n": 1}, {"k": "x", "v": 4, "n": 3},
                                          {"k": "y", "v": 9, "n": 1}]}


@pytest.mark.parametrize("path, want", [
    (["a", "b", 1], 20), (["a", "b", -1], 30), (["a", "b", "__len__"], 3),
    (["rows", {"match": {"k": "y"}}, "v"], 9),
    (["rows", {"where": {"k": "x"}, "field": "v", "agg": "mean"}], 3.0),
    (["rows", {"where": {"k": "x"}, "field": "v", "agg": "wmean", "weight": "n"}], 3.5),
    (["rows", {"where": {"k": "x"}, "field": "v", "agg": "sum"}], 6.0),
    (["rows", {"where": {"k": "x"}, "field": "v", "agg": "count"}], 2),
    (["rows", {"where": {"k": "x"}, "field": "v", "agg": "max"}], 4.0),
])
def test_resolve_path(path, want):
    assert pa.resolve_path(DOC, path) == want


@pytest.mark.parametrize("path, msg", [
    (["a", "zz"], "key not found"), (["a", "b", 5], "out of range"),
    (["rows", {"match": {"k": "x"}}], "2 elements match"), (["rows", {"match": {"k": "q"}}], "0 elements match"),
    (["rows", {"where": {"k": "q"}, "field": "v"}], "no rows"),
    (["rows", {"where": {"k": "x"}, "field": "v"}, "extra"], "last segment"),
    (["a", 1.5], "unsupported"),
])
def test_resolve_path_errors(path, msg):
    with pytest.raises(ProvenanceError, match=msg):
        pa.resolve_path(DOC, path)


# --------------------------------------------------------------------------- #
# eval_expr
# --------------------------------------------------------------------------- #
def test_eval_expr_arithmetic():
    assert pa.eval_expr("(b - a) / a", {"a": 2.0, "b": 3.0}) == 0.5
    assert pa.eval_expr("-a * 2", {"a": 1.5}) == -3.0


@pytest.mark.parametrize("expr", ["__import__('os')", "a ** 2", "abs(a)", "a if a else 0", "True + a"])
def test_eval_expr_rejects_anything_else(expr):
    with pytest.raises(ProvenanceError):
        pa.eval_expr(expr, {"a": 1.0})


def test_eval_expr_division_and_unknown_name():
    with pytest.raises(ProvenanceError, match="division by zero"):
        pa.eval_expr("a / b", {"a": 1.0, "b": 0.0})
    with pytest.raises(ProvenanceError, match="unknown input"):
        pa.eval_expr("a + c", {"a": 1.0})


# --------------------------------------------------------------------------- #
# formatting
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("v, fmt, want", [
    (140.0, "int", "140"), (4500.0, "int", "4,500"), (0.978571, "f4", "0.9786"),
    (0.725, "pct1", "72.5\\%"), (-0.05, "pp1", "\\ensuremath{-}5.0\\,pp"),
    (15302.0, "s2", "15.30\\,s"), (2189.7, "ms0", "2,190\\,ms"), (75.3, "x0", "75\\ensuremath{\\times}"),
    (0.13256, "usd4", "\\$0.1326"), (488.51, "+ms0", "+489\\,ms"), (-454.0, "+ms0", "\\ensuremath{-}454\\,ms"),
    (4.8312, "+f2", "+4.83"), (-0.0001, "f2", "0.00"), (0.0, "+f2", "0.00"),
])
def test_format_value(v, fmt, want):
    assert pa.format_value(v, fmt) == want


@pytest.mark.parametrize("p, want", [(0.03125, "0.031"), (0.36, "0.36"), (1.0, "1.0"), (0.0020, "0.0020"),
                                     (5.59e-8, "\\ensuremath{5.6\\times10^{-8}}"), (0.0, "0")])
def test_format_p(p, want):
    assert pa.format_p(p) == want


def test_format_rejects_bad_input():
    with pytest.raises(ProvenanceError, match="not an integer"):
        pa.format_value(2.5, "int")
    with pytest.raises(ProvenanceError, match="outside"):
        pa.format_p(1.2)
    with pytest.raises(ProvenanceError, match="unknown format"):
        pa.format_value(1.0, "bogus3")


# --------------------------------------------------------------------------- #
# macros
# --------------------------------------------------------------------------- #
def _resolver(src):
    return pa.Resolver(runs={"r": _spec()}, source=src)


def test_render_macros_and_provenance(src):
    macros = [{"name": "Acc", "fmt": "f4", "ref": {"run": "r", "path": ["metrics", "acc"]}},
              {"name": "Share", "fmt": "pct1", "expr": "a / b",
               "inputs": {"a": {"run": "r", "path": ["metrics", "n"]}, "b": {"run": "r", "path": ["metrics", "n"]}}},
              {"name": "P", "fmt": "p", "ref": {"run": "r", "path": ["metrics", "p"]},
               "holm": {"family": "toy", "family_size": {"run": "r", "path": ["metrics", "fam"]}}}]
    tex, prov = pa.render_macros(macros, _resolver(src))
    assert "\\newcommand{\\Acc}{0.9786\\xspace}" in tex
    assert "\\newcommand{\\Share}{100.0\\%\\xspace}" in tex
    assert prov["P"]["holm"] == {"family": "toy", "family_size": 2, "size_input": prov["P"]["holm"]["size_input"],
                                 "adjusted": True}
    assert prov["Acc"]["inputs"][0]["run_id"] == RUN


def test_p_macro_needs_holm_family(src):
    m = [{"name": "P", "fmt": "p", "ref": {"run": "r", "path": ["metrics", "p"]}}]
    with pytest.raises(ProvenanceError, match="Holm family"):
        pa.render_macros(m, _resolver(src))
    m[0]["holm"] = {"family": "x", "family_size": {"const": 2}}
    with pytest.raises(ProvenanceError, match="needs a 'why'"):
        pa.render_macros(m, _resolver(src))


def test_ref_errors(src):
    r = _resolver(src)
    with pytest.raises(ProvenanceError, match="unknown run alias"):
        r.ref({"run": "zz", "path": ["metrics", "acc"]})
    with pytest.raises(ProvenanceError, match="not in its registry"):
        r.ref({"run": "r", "file": "other.json", "path": ["x"]})
    with pytest.raises(ProvenanceError, match="finite number"):
        r.ref({"run": "r", "path": ["metrics", "rows"]})


def test_tab_runs_escapes_and_requires_label(src):
    tb = pa.tab_runs(_resolver(src))
    assert "\\texttt{bench-20260101-000000-abc1234-s42}" in tb.render()
    bad = pa.Resolver(runs={"r": _spec(label="")}, source=src)
    with pytest.raises(ProvenanceError, match="label"):
        pa.tab_runs(bad)
    assert pa._tex_escape("a_b&c%") == "a\\_b\\&c\\%"


# --------------------------------------------------------------------------- #
# build + check
# --------------------------------------------------------------------------- #
def _registry():
    return {"runs": {"r": _spec()}, "figures": [],
            "macros": [{"name": "Acc", "fmt": "f4", "ref": {"run": "r", "path": ["metrics", "acc"]}}]}


def test_build_write_check_roundtrip_and_drift(src, tmp_path):
    paper = tmp_path / "paper"
    b = pa.build(_registry(), src, tables={"runs": pa.tab_runs})
    pa.write_build(b, paper_dir=paper)
    assert (paper / "generated" / "numbers.tex").is_file()
    assert (paper / "evidence" / RUN / "summary.json").is_file()
    assert pa.check_build(b, paper_dir=paper, artifacts_root=tmp_path) == []
    # hand-edited generated file is caught
    (paper / "generated" / "numbers.tex").write_text("tampered", encoding="utf-8")
    assert any("numbers.tex" in p for p in pa.check_build(b, paper_dir=paper, artifacts_root=tmp_path))


def test_check_catches_evidence_differing_from_artifacts(src, tmp_path):
    paper = tmp_path / "paper"
    b = pa.build(_registry(), src, tables={})
    pa.write_build(b, paper_dir=paper)
    other = tmp_path / "other_artifacts"
    _write_run(other, summary={"metrics": {"acc": 0.5}})
    assert any(RUN in p for p in pa.check_build(b, paper_dir=paper, artifacts_root=other))


def test_build_rejects_dirty_run(tmp_path):
    _write_run(tmp_path, dirty=True)
    with pytest.raises(ProvenanceError, match="git_dirty"):
        pa.build(_registry(), Source(root=tmp_path, label="t"), tables={})


def test_derive_phase5_ood_misses():
    rows = [
        {"arm": "phase5_policy", "group": "ood", "qid": "b", "abstained": False, "route": "diagnose"},
        {"arm": "phase5_policy", "group": "ood", "qid": "a", "abstained": False, "route": "retrieve",
         "item_metrics": {"boundary": True}},
        {"arm": "phase5_policy", "group": "ood", "qid": "c", "abstained": True, "route": "retrieve"},
        {"arm": "phase4_policy", "group": "ood", "qid": "a", "abstained": False, "route": "diagnose"},
        {"arm": "phase5_policy", "group": "retrieve", "qid": "d", "abstained": False, "route": "retrieve"},
    ]
    out = pa.derive_phase5_ood_misses("\n".join(json.dumps(r) for r in rows) + "\n\n")
    assert (out["n_ood"], out["n_misses"]) == (3, 2)
    assert (out["n_misses_diagnose_routed"], out["n_misses_retrieve_routed"]) == (1, 1)
    assert [m["qid"] for m in out["misses"]] == ["a", "b"] and out["misses"][0]["boundary"] is True


def test_committed_registry_loads_and_every_run_has_a_label():
    reg = pa.load_registry()
    assert reg["runs"] and all(s.label for s in reg["runs"].values())
    assert all(s.run_id.endswith("-s42") for s in reg["runs"].values())
