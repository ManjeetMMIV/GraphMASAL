"""Router eval infrastructure (Phase 4): split, metrics, calibration rule, trainer and bench aggregation.
Offline: no model or API calls (the trainer test uses a fake encoder)."""
from __future__ import annotations

import copy
import json
import math
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from eval import router_metrics as rm
from eval import router_splits as rs
from phase4_helpers import synthetic_artifact

CONTAMINATED = {"dl:26", "os:28", "os:29", "os:30", "os:31"}


# --------------------------------------------------------------------------- #
# Split
# --------------------------------------------------------------------------- #

@pytest.fixture(scope="module")
def split():
    return rs.load_router_split(42)


def test_split_is_deterministic_and_matches_the_committed_file(split):
    doc = rs.make_split(42)
    assert doc == rs.make_split(42)
    committed = json.loads(Path(split["_path"]).read_text(encoding="utf-8"))
    assert committed == doc
    assert rs.make_split(43)["domains"] != doc["domains"]


def test_split_sizes_and_stratification(split):
    totals = {s: sum(len(e[s]) for e in split["domains"].values()) for s in rs.SPLITS}
    assert totals == {"train": 100, "val": 110, "test": 140}
    for domain, e in split["domains"].items():
        for label, cell in e["cells"].items():
            assert cell["test"] == round(cell["n"] * 0.4) and cell["val"] == round(cell["n"] * 0.3)
            assert cell["train"] + cell["val"] + cell["test"] == cell["n"]
    items = rs.router_items(split, ("train", "val", "test"))
    assert len(items) == 350 and len({it.qid for it in items}) == 350
    test = rs.router_items(split, "test")
    assert sum(it.label == "diagnose" for it in test) == 5 * 10 + 2 * 8


def test_contaminated_items_are_detected_and_kept_out_of_val_and_test(split):
    found = {c["qid"] for c in split["contamination"]["items"]}
    assert found == CONTAMINATED
    held_out = {it.qid for it in rs.router_items(split, ("val", "test"))}
    assert not found & held_out
    ratios = sorted(c["ratio"] for c in split["contamination"]["items"])
    assert ratios[0] >= rs.CONTAMINATION_THRESHOLD


def test_contamination_detection_uses_the_given_few_shot_block(split):
    victim = rs.router_items(split, "val")[0]
    block = rs.v1_few_shot_block() + f'\nExample 99:\nStudent says: "{victim.text}"\n'
    doc = rs.make_split(42, few_shot_block=block)
    assert victim.qid in {c["qid"] for c in doc["contamination"]["items"]}
    d, i = victim.qid.split(":")
    assert int(i) in doc["domains"][d]["train"]


@pytest.mark.parametrize("corrupt, match", [
    (lambda d: d["domains"]["os"].__setitem__("sha256", "0" * 64), "changed since"),
    (lambda d: d["domains"]["os"]["test"].append(d["domains"]["os"]["val"][0]), "both"),
    (lambda d: d["domains"]["dl"]["train"].pop(), "exactly once"),
    (lambda d: d["contamination"].__setitem__("reference_sha256", "0" * 64), "few-shot block changed"),
])
def test_split_guard(split, corrupt, match):
    doc = copy.deepcopy({k: v for k, v in split.items() if not k.startswith("_")})
    corrupt(doc)
    with pytest.raises(ValueError, match=match):
        rs.verify_split(doc)


def test_moving_a_contaminated_item_out_of_train_is_refused(split):
    doc = copy.deepcopy({k: v for k, v in split.items() if not k.startswith("_")})
    doc["domains"]["dl"]["train"].remove(26)
    doc["domains"]["dl"]["test"].append(26)
    with pytest.raises(ValueError, match="contaminated item dl:26 is outside train"):
        rs.verify_split(doc, check_reference=False)


# --------------------------------------------------------------------------- #
# Metrics
# --------------------------------------------------------------------------- #

def test_classification_metrics_match_scikit_learn():
    from sklearn.metrics import cohen_kappa_score, f1_score, precision_recall_fscore_support

    rng = np.random.default_rng(1)
    y = list(rng.choice(rm.LABELS, size=80))
    p = [t if rng.random() < 0.8 else ("retrieve" if t == "diagnose" else "diagnose") for t in y]
    assert rm.accuracy(y, p) == pytest.approx(np.mean(np.array(y) == np.array(p)))
    assert rm.macro_f1(y, p) == pytest.approx(f1_score(y, p, average="macro"))
    assert rm.cohen_kappa(y, p) == pytest.approx(cohen_kappa_score(y, p))
    prec, rec, f1, sup = precision_recall_fscore_support(y, p, labels=list(rm.LABELS), zero_division=0)
    pc = rm.per_class(y, p)
    for i, lab in enumerate(rm.LABELS):
        assert (pc[lab]["precision"], pc[lab]["recall"], pc[lab]["f1"], pc[lab]["support"]) == \
            pytest.approx((prec[i], rec[i], f1[i], sup[i]))
    assert rm.confusion(["diagnose", "retrieve"], ["retrieve", "retrieve"]) == \
        {"diagnose": {"diagnose": 0, "retrieve": 1, "invalid": 0}, "retrieve": {"diagnose": 0, "retrieve": 1, "invalid": 0}}
    with pytest.raises(ValueError):
        rm.confusion(["diagnose"], ["explain"])
    with pytest.raises(ValueError):
        rm.confusion([rm.INVALID], ["diagnose"])                                 # gold labels stay strict


def test_invalid_predictions_count_as_wrong_and_match_scikit_learn():
    """An INVALID prediction is a false negative for the true class and a false positive for none;
    accuracy, per-class, macro-F1 and kappa agree with scikit-learn treating it as a third label."""
    from sklearn.metrics import cohen_kappa_score, precision_recall_fscore_support

    rng = np.random.default_rng(7)
    y = list(rng.choice(rm.LABELS, size=90))
    p = [rm.INVALID if rng.random() < 0.15 else (t if rng.random() < 0.8 else
         ("retrieve" if t == "diagnose" else "diagnose")) for t in y]
    assert rm.n_invalid(p) > 0
    assert rm.accuracy(y, p) == pytest.approx(np.mean(np.array(y) == np.array(p)))
    prec, rec, f1, sup = precision_recall_fscore_support(y, p, labels=list(rm.LABELS), zero_division=0)
    pc = rm.per_class(y, p)
    for i, lab in enumerate(rm.LABELS):
        assert (pc[lab]["precision"], pc[lab]["recall"], pc[lab]["f1"], pc[lab]["support"]) == \
            pytest.approx((prec[i], rec[i], f1[i], sup[i]))
    assert rm.macro_f1(y, p) == pytest.approx(float(np.mean(f1)))
    assert rm.cohen_kappa(y, p) == pytest.approx(cohen_kappa_score(y, p, labels=[*rm.LABELS, rm.INVALID]))
    rep = rm.classification_report(y, p)
    assert rep["n"] == 90 and rep["n_invalid_predictions"] == rm.n_invalid(p)
    assert sum(rep["confusion"][t][rm.INVALID] for t in rm.LABELS) == rm.n_invalid(p)


def test_bootstrap_never_scores_an_invalid_prediction_as_the_negative_class():
    y = ["retrieve"] * 10
    a = ["retrieve"] * 10
    b = [rm.INVALID] * 10                     # would equal "not diagnose" under a boolean encoding
    out = rm.paired_bootstrap(y, a, b, B=200, seed=42)
    assert out["accuracy"]["diff"] == pytest.approx(-1.0)
    assert out["accuracy"]["ci95_lo"] == pytest.approx(-1.0) and out["accuracy"]["ci95_hi"] == pytest.approx(-1.0)
    with pytest.raises(ValueError, match="gold labels"):
        rm.paired_bootstrap([rm.INVALID], ["retrieve"], ["retrieve"], B=10)


def test_wilson_interval():
    lo, hi = rm.wilson_ci(8, 10)
    assert (round(lo, 4), round(hi, 4)) == (0.4902, 0.9433)
    assert rm.wilson_ci(0, 0) == (None, None)
    assert rm.wilson_ci(10, 10)[1] == pytest.approx(1.0)


def test_mcnemar_exact():
    a = [True] * 5 + [False] * 0 + [True] * 10
    b = [False] * 5 + [True] * 10
    res = rm.mcnemar_exact(a, b)
    assert (res["only_a_correct"], res["only_b_correct"]) == (5, 0) and res["p_value"] == pytest.approx(0.0625)
    assert rm.mcnemar_exact([True, False], [True, False])["p_value"] == 1.0
    from scipy.stats import binomtest
    a = [True] * 3 + [False] * 9 + [True] * 20
    b = [False] * 3 + [True] * 9 + [True] * 20
    assert rm.mcnemar_exact(a, b)["p_value"] == pytest.approx(binomtest(3, 12, 0.5).pvalue)


def test_paired_bootstrap_is_seeded_and_paired():
    y = ["diagnose", "retrieve"] * 20
    a = list(y)
    b = ["retrieve" if i % 5 == 0 else t for i, t in enumerate(y)]
    r1 = rm.paired_bootstrap(y, a, b, B=500, seed=42)
    assert r1 == rm.paired_bootstrap(y, a, b, B=500, seed=42)
    assert r1["accuracy"]["diff"] == pytest.approx(-0.1)
    assert r1["accuracy"]["ci95_lo"] <= -0.1 <= r1["accuracy"]["ci95_hi"] <= 0
    same = rm.paired_bootstrap(y, a, a, latency_a=[10.0] * 40, latency_b=[10.0] * 40, B=200)
    assert same["accuracy"] == {"diff": 0.0, "ci95_lo": 0.0, "ci95_hi": 0.0}
    assert same["latency_p95_ms"]["diff"] == 0.0
    lat = rm.paired_latency_bootstrap([100.0] * 30, [40.0] * 30, B=200)
    assert lat["p50"] == {"diff": -60.0, "ci95_lo": -60.0, "ci95_hi": -60.0} and lat["direction"] == "B - A"


def test_wilcoxon_and_holm():
    res = rm.wilcoxon_paired([1.0, 2.0, 3.0, 4.0, 5.0, 6.0], [2.0, 3.0, 4.0, 5.0, 6.0, 7.5])
    assert res["n_nonzero"] == 6 and 0 < res["p_value"] < 0.05
    assert rm.wilcoxon_paired([1.0, 2.0], [1.0, 2.0])["p_value"] is None
    assert rm.holm([0.01, 0.04, None]) == [pytest.approx(0.02), pytest.approx(0.04), None]


# --------------------------------------------------------------------------- #
# Calibration rule
# --------------------------------------------------------------------------- #

def test_llm_parity_picks_the_smallest_safe_tau():
    from eval.calibrate_router import choose_tau, coverage_curve

    # 40 items. Confidence rises with the index. Tier 1 is wrong on the 10 least confident, the
    # LLM is wrong on items 30-31 only. Parity holds once the 10 wrong ones are excluded.
    conf = [0.5 + 0.0125 * i for i in range(40)]
    t1 = [i >= 10 for i in range(40)]
    llm = [i not in (30, 31) for i in range(40)]
    curve = coverage_curve(conf, t1, llm)
    tau = choose_tau(curve, min_accepted=10)
    at = next(r for r in curve if r["tau"] == tau)
    assert at["tier1_accuracy"] >= at["llm_accuracy"] and at["n_accepted"] >= 10
    assert all(r["parity"] for r in curve if r["tau"] >= tau and r["n_accepted"] >= 10)
    assert not next(r for r in curve if r["tau"] == round(tau - 0.01, 2))["parity"]


def test_llm_parity_needs_the_condition_at_every_larger_tau():
    from eval.calibrate_router import choose_tau

    rows = [{"tau": 0.5, "n_accepted": 50, "parity": True},
            {"tau": 0.6, "n_accepted": 40, "parity": False},
            {"tau": 0.7, "n_accepted": 30, "parity": True},
            {"tau": 0.8, "n_accepted": 5, "parity": False}]       # too few to judge: ignored
    assert choose_tau(rows, min_accepted=10) == 0.7
    rows[2]["parity"] = False
    assert choose_tau(rows, min_accepted=10) is None


def _val_run(tmp_path: Path, rows, *, artifact_run="synthetic", smoke=False, split_sha=None, max_samples=None,
             sample_qids=None):
    split = rs.load_router_split(42)
    run = tmp_path / "artifacts" / "router_bench_val-x"
    run.mkdir(parents=True)
    qids = sample_qids if sample_qids is not None else sorted({r["qid"] for r in rows})
    config = {"run": {"smoke_test": smoke, "max_samples": max_samples},
              "split": {"name": "val", "sha256": split_sha or split["_sha256"]}, "sample_qids": qids,
              "arms": ["router_v1_llm", "router_v2_tier1_only"], "tier1_artifact": {"training_run_id": artifact_run}}
    (run / "config.json").write_text(json.dumps(config), encoding="utf-8")
    with open(run / "samples.jsonl", "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")
    return run


def _rows(n=30):
    rows = []
    for i in range(n):
        q, exp = f"dl:{i}", "diagnose" if i % 2 else "retrieve"
        p = 0.55 + 0.014 * i if exp == "diagnose" else 0.45 - 0.014 * i
        t1_out = exp if i >= 6 else ("retrieve" if exp == "diagnose" else "diagnose")
        rows.append({"arm": "router_v2_tier1_only", "qid": q, "domain": "dl", "expected": exp, "output": t1_out,
                     "decided_by": "tier1", "p_diagnose": p, "error": None})
        rows.append({"arm": "router_v1_llm", "qid": q, "domain": "dl", "expected": exp, "output": exp, "error": None})
    rows.append({"arm": "router_v2_tier1_only", "qid": "dl:99", "domain": "dl", "expected": "retrieve",
                 "output": "retrieve", "decided_by": "rule", "p_diagnose": None, "error": None})
    rows.append({"arm": "router_v1_llm", "qid": "dl:99", "domain": "dl", "expected": "retrieve", "output": "retrieve",
                 "error": None})
    return rows


@pytest.fixture
def val_is_rows(monkeypatch):
    """Make the synthetic rows' qids the whole val split, so the coverage check can pass."""
    from eval import calibrate_router as cr

    qids = sorted({r["qid"] for r in _rows()})
    monkeypatch.setattr(cr, "router_items", lambda split, which: [SimpleNamespace(qid=q) for q in qids])
    return qids


def test_calibrate_writes_tau_into_the_artifact_once(tmp_path, val_is_rows):
    from eval import calibrate_router as cr
    from src.agents import router_v2 as r2

    art = tmp_path / "tier1.json"
    art.write_text(json.dumps(synthetic_artifact(calibrated=False)), encoding="utf-8")
    _val_run(tmp_path, _rows())
    args = ["--val-run", "router_bench_val-x", "--artifacts-root", str(tmp_path / "artifacts"),
            "--artifact", str(art), "--seed", "42"]
    assert cr.main(args) == 0
    cal = json.loads(art.read_text(encoding="utf-8"))["calibration"]
    assert cal["rule"] == "llm_parity" and cal["val_run_id"] == "router_bench_val-x"
    assert cal["n_val_classifier_items"] == 30 and cal["n_val_rule_items"] == 1
    assert cal["tau"] is not None and cal["val_at_tau"]["tier1_accuracy"] >= cal["val_at_tau"]["llm_accuracy"]
    r2.validate_artifact(json.loads(art.read_text(encoding="utf-8")))
    assert cr.main(args) == 2                                                     # already calibrated


@pytest.mark.parametrize("kwargs", [{"artifact_run": "other-training"}, {"smoke": True}, {"split_sha": "0" * 64}])
def test_calibrate_refuses_a_mismatched_val_run(tmp_path, kwargs, val_is_rows):
    from eval import calibrate_router as cr

    art = tmp_path / "tier1.json"
    art.write_text(json.dumps(synthetic_artifact(calibrated=False)), encoding="utf-8")
    _val_run(tmp_path, _rows(), **kwargs)
    assert cr.main(["--val-run", "router_bench_val-x", "--artifacts-root", str(tmp_path / "artifacts"),
                    "--artifact", str(art)]) == 2
    assert json.loads(art.read_text(encoding="utf-8"))["calibration"] is None


@pytest.mark.parametrize("case", ["max_samples", "subset_qids", "extra_qid", "arm_missing_items", "no_qids"])
def test_calibrate_refuses_a_partial_val_run(tmp_path, val_is_rows, case, capsys):
    from eval import calibrate_router as cr

    rows, kwargs = _rows(), {}
    if case == "max_samples":
        kwargs["max_samples"] = 31
    elif case == "subset_qids":
        kwargs["sample_qids"] = val_is_rows[:-5]
    elif case == "extra_qid":
        kwargs["sample_qids"] = [*val_is_rows, "dl:500"]
    elif case == "arm_missing_items":
        rows = [r for r in rows if not (r["arm"] == "router_v1_llm" and r["qid"] in val_is_rows[:3])]
        kwargs["sample_qids"] = val_is_rows
    art = tmp_path / "tier1.json"
    art.write_text(json.dumps(synthetic_artifact(calibrated=False)), encoding="utf-8")
    run = _val_run(tmp_path, rows, **kwargs)
    if case == "no_qids":
        cfg = json.loads((run / "config.json").read_text(encoding="utf-8"))
        del cfg["sample_qids"]
        (run / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    assert cr.main(["--val-run", "router_bench_val-x", "--artifacts-root", str(tmp_path / "artifacts"),
                    "--artifact", str(art)]) == 2
    assert "Refusing to calibrate" in capsys.readouterr().err
    assert json.loads(art.read_text(encoding="utf-8"))["calibration"] is None


def test_calibrate_coverage_uses_the_real_110_item_val_split(split):
    from eval.calibrate_router import coverage_problems

    val = [it.qid for it in rs.router_items(split, "val")]
    assert len(val) == 110
    full = [{"arm": a, "qid": q} for q in val for a in ("router_v1_llm", "router_v2_tier1_only")]
    assert coverage_problems({"run": {"max_samples": None}, "sample_qids": val}, full, val) == []
    part = [r for r in full if r["qid"] in val[:50]]
    probs = coverage_problems({"run": {"max_samples": 50}, "sample_qids": val[:50]}, part, val)
    assert len(probs) == 4 and "--max-samples 50" in probs[0] and "50 val items, not the full split of 110" in probs[1]


def test_calibrate_refuses_incomplete_runs():
    from eval.calibrate_router import pair_items

    rows = _rows(4)
    with pytest.raises(ValueError, match="missing from one arm"):
        pair_items(rows[:-1])
    rows[0]["error"] = "TimeoutError"
    with pytest.raises(ValueError, match="errored"):
        pair_items(rows)


# --------------------------------------------------------------------------- #
# Trainer
# --------------------------------------------------------------------------- #

def test_embedding_cache_avoids_reencoding(tmp_path):
    from eval.cache import JSONDiskCache
    from eval.train_router_tier1 import embed_with_cache

    calls = []

    def enc(texts):
        calls.append(list(texts))
        return np.array([[float(len(t))] * 384 for t in texts])

    cache = JSONDiskCache("minilm_router", root=tmp_path)
    m1, hits1 = embed_with_cache(["a", "bb"], enc, cache)
    m2, hits2 = embed_with_cache(["bb", "ccc"], enc, cache)
    assert calls == [["a", "bb"], ["ccc"]] and (hits1, hits2) == (0, 1)
    assert m2[0][0] == 2.0 and m2.shape == (2, 384)


def test_c_selection_is_seeded_and_prefers_low_log_loss():
    from eval.train_router_tier1 import select_C

    rng = np.random.default_rng(0)
    X = rng.normal(size=(60, 8))
    y = (X[:, 0] > 0).astype(int)
    c1, res1, oof1 = select_C(X, y, 42, folds=3)
    c2, res2, oof2 = select_C(X, y, 42, folds=3)
    assert c1 == c2 and np.array_equal(oof1, oof2)
    assert res1[str(c1)]["mean_log_loss"] == min(r["mean_log_loss"] for r in res1.values())


# --------------------------------------------------------------------------- #
# Bench aggregation
# --------------------------------------------------------------------------- #

def test_smoke_selection_and_interleaving(split):
    from eval.bench_router import arm_order, select_items

    val = rs.router_items(split, "val")
    sm = select_items(val, smoke=True, max_samples=None, seed=42)
    assert len(sm) == 10 and sum(it.label == "diagnose" for it in sm) == 5
    assert sm == select_items(val, smoke=True, max_samples=None, seed=42)
    assert len(select_items(val, smoke=True, max_samples=50, seed=42)) == 10
    assert [arm_order(["a", "b", "c"], k) for k in range(4)] == \
        [["a", "b", "c"], ["b", "c", "a"], ["c", "a", "b"], ["a", "b", "c"]]


def test_bench_refuses_smoke_on_test():
    from eval.bench_router import main

    assert main(["--split", "test", "--smoke-test"]) == 2


def _rec(arm, qid, expected, output, *, tier=1, latency=10.0, hits=0, error=None, p=0.9, cost=0.0, domain="dl"):
    return {"arm": arm, "qid": qid, "domain": domain, "expected": expected, "output": output, "tier": tier,
            "decided_by": "tier1" if tier == 1 else "tier2", "latency_ms": latency, "cache_hits": hits, "error": error,
            "p_diagnose": p, "tier1_ms": 5.0, "equivalent_cost_usd": cost, "llm_calls": int(tier == 2)}


def test_arm_summary():
    from eval.bench_router import summarize_arm

    recs = [_rec("x", "dl:1", "diagnose", "diagnose"), _rec("x", "dl:2", "retrieve", "diagnose", tier=2, cost=1e-4),
            _rec("x", "os:1", "retrieve", "retrieve", hits=1, domain="os"),
            _rec("x", "os:2", "retrieve", None, error="Boom", domain="os")]
    s = summarize_arm(recs)
    # Every sample is scored: the errored one counts as an incorrect INVALID prediction.
    assert (s["n_samples"], s["n"], s["n_errors"], s["n_invalid"]) == (4, 4, 1, 0)
    assert s["accuracy"] == pytest.approx(2 / 4) and s["n_invalid_predictions"] == 1
    assert s["fallback_rate"] == pytest.approx(1 / 4) and s["n_fallback"] == 1
    assert s["latency_ms_uncached"]["n"] == 2 and s["n_cached_samples_excluded_from_latency"] == 1
    assert s["tier1_ms"]["p95_within_target"] is True and s["equivalent_cost_usd_total"] == pytest.approx(1e-4)
    assert set(s["per_domain"]) == {"dl", "os"}


def test_comparison_with_v1_is_paired_and_holm_corrected():
    from eval.bench_router import compare_to_v1

    v1 = [_rec("router_v1_llm", f"q{i}", "diagnose", "diagnose" if i % 4 else "retrieve", tier=2, latency=2000.0)
          for i in range(20)]
    hy = [_rec("router_v2_hybrid", f"q{i}", "diagnose", "diagnose", latency=20.0) for i in range(20)]
    t1 = [_rec("router_v2_tier1_only", f"q{i}", "diagnose", "diagnose", latency=15.0, hits=int(i == 0))
          for i in range(20)]
    out = compare_to_v1({"router_v1_llm": v1, "router_v2_hybrid": hy, "router_v2_tier1_only": t1}, seed=42, B=300)
    assert out["router_v2_hybrid"]["mcnemar"]["only_b_correct"] == 5
    assert out["router_v2_hybrid"]["mcnemar"]["holm_family_size"] == 2
    assert out["router_v2_hybrid"]["bootstrap"]["accuracy"]["diff"] == pytest.approx(0.25)
    assert out["router_v2_tier1_only"]["n_uncached_pairs"] == 19
    assert out["router_v2_hybrid"]["latency_bootstrap"]["latency_p50_ms"]["diff"] == pytest.approx(-1980.0)


# --------------------------------------------------------------------------- #
# Audit fixes #1-#4, #8, #9: test-split guards, invalid outputs, STEM-5 slice, partial training
# --------------------------------------------------------------------------- #

@pytest.fixture
def bench_env(monkeypatch, tmp_path):
    """bench_router.main with fake arms (no LLM, no Neo4j, no MiniLM) and a controllable git_dirty."""
    import dataclasses

    from eval import bench_router as br
    from phase4_helpers import zero_encoder
    from src.agents import router_v2 as r2

    art = tmp_path / "tier1.json"
    art.write_text(json.dumps(synthetic_artifact(calibrated=True)), encoding="utf-8")
    box = SimpleNamespace(dirty=False, route=lambda arm, text: "diagnose", locks=tmp_path / "locks",
                          root=tmp_path / "artifacts")
    real_cfg = br.make_run_config
    monkeypatch.setattr(br, "make_run_config",
                        lambda *a, **k: dataclasses.replace(real_cfg(*a, **k), git_dirty=box.dirty))
    monkeypatch.setattr(br, "load_dotenv", lambda *a, **k: None)
    monkeypatch.setattr(r2, "default_encoder", lambda: zero_encoder)

    def runners(arms, *, model, encode):
        meta = {"tier": 1, "decided_by": "tier1", "p_diagnose": 0.7, "tier1_ms": 1.0}
        return {arm: (lambda text, arm=arm: {"route": box.route(arm, text), "route_reason": "r", "route_meta": meta})
                for arm in arms}

    monkeypatch.setattr(br, "make_arm_runners", runners)
    box.argv = lambda *extra: ["--artifact", str(art), "--artifacts-root", str(box.root), "--locks-dir",
                               str(box.locks), "--cache-root", str(tmp_path / "cache"), "--bootstrap-b", "50",
                               "--seed", "42", *extra]
    box.main = br.main
    yield box
    r2.clear_model_cache()


@pytest.mark.parametrize("extra, reason", [
    (["--max-samples", "5"], "--max-samples is not allowed"),
    (["--arms", "router_v2_tier1_only"], "evaluated once with every arm"),
    (["--arms", "router_v1_llm", "router_v2_hybrid"], "evaluated once with every arm"),
    (["--smoke-test"], "runs on val only"),
])
def test_a_partial_test_run_is_refused_before_the_lock(bench_env, capsys, extra, reason):
    assert bench_env.main(bench_env.argv("--split", "test", *extra)) == 2
    assert reason in capsys.readouterr().err
    assert not bench_env.locks.exists() and not bench_env.root.exists()


@pytest.mark.parametrize("dirty", [True, None])
def test_a_test_run_from_a_dirty_or_unknown_tree_is_refused(bench_env, capsys, dirty):
    bench_env.dirty = dirty
    assert bench_env.main(bench_env.argv("--split", "test")) == 2
    assert "clean git tree" in capsys.readouterr().err
    assert not bench_env.locks.exists()


def test_allow_dirty_runs_the_full_test_split_once_and_records_it(bench_env, split):
    from eval.bench_rag import lock_path

    bench_env.dirty = True
    assert bench_env.main(bench_env.argv("--split", "test", "--allow-dirty")) == 0
    (run_dir,) = list(bench_env.root.iterdir())
    config = json.loads((run_dir / "config.json").read_text(encoding="utf-8"))
    assert config["allow_dirty"] is True and len(config["sample_qids"]) == 140
    assert lock_path(split["_sha256"], bench_env.locks).exists()
    with pytest.raises(RuntimeError, match="already used"):
        bench_env.main(bench_env.argv("--split", "test", "--allow-dirty"))


def test_a_clean_test_run_takes_the_lock(bench_env, split):
    from eval.bench_rag import lock_path

    assert bench_env.main(bench_env.argv("--split", "test")) == 0
    lock = json.loads(lock_path(split["_sha256"], bench_env.locks).read_text(encoding="utf-8"))
    assert lock["retests"] == []


def test_invalid_outputs_stay_in_the_denominator_and_fail_the_run(bench_env, capsys):
    """A non-label route is scored as an incorrect INVALID prediction, reported, and exits 1."""
    bench_env.route = lambda arm, text: "explain" if arm == "router_v2_hybrid" else "diagnose"
    assert bench_env.main(bench_env.argv("--split", "val", "--max-samples", "30")) == 1
    (run_dir,) = list(bench_env.root.iterdir())
    m = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))["metrics"]
    hy, t1 = m["arms"]["router_v2_hybrid"], m["arms"]["router_v2_tier1_only"]
    assert (hy["n_samples"], hy["n"], hy["n_invalid"], hy["n_errors"]) == (30, 30, 30, 0)
    assert hy["accuracy"] == 0.0 and hy["n_invalid_predictions"] == 30
    assert t1["n_invalid"] == 0 and t1["n"] == 30
    assert m["vs_v1"]["router_v2_hybrid"]["mcnemar"]["only_a_correct"] == \
        sum(1 for q in json.loads((run_dir / "config.json").read_text(encoding="utf-8"))["sample_qids"]
            if q in {it.qid for it in rs.router_items(rs.load_router_split(42), "val") if it.label == "diagnose"})
    assert "invalid=30" in capsys.readouterr().out


def test_errored_samples_count_as_wrong_in_the_comparison():
    from eval.bench_router import compare_to_v1, run_exit_code, summarize_arm

    v1 = [_rec("router_v1_llm", f"q{i}", "diagnose", "diagnose", tier=2) for i in range(10)]
    hy = [_rec("router_v2_hybrid", f"q{i}", "diagnose", None if i < 4 else "diagnose", error="Boom" if i < 4 else None)
          for i in range(10)]
    out = compare_to_v1({"router_v1_llm": v1, "router_v2_hybrid": hy}, seed=42, B=100)
    assert out["router_v2_hybrid"]["n_paired"] == 10
    assert out["router_v2_hybrid"]["mcnemar"]["only_a_correct"] == 4
    assert out["router_v2_hybrid"]["bootstrap"]["accuracy"]["diff"] == pytest.approx(-0.4)
    arms = {"router_v1_llm": summarize_arm(v1), "router_v2_hybrid": summarize_arm(hy)}
    assert run_exit_code(0, arms) == 1 and run_exit_code(0, {"router_v1_llm": arms["router_v1_llm"]}) == 0


def test_stem5_slice_leaves_out_os_and_api():
    from eval.bench_router import summarize_arm

    assert rs.STEM_DOMAINS == ("dl", "db", "bio", "net", "qc") and set(rs.STEM_DOMAINS) | {"os", "api"} == set(rs.DOMAINS)
    recs = [_rec("x", "os:1", "retrieve", "diagnose", domain="os"), _rec("x", "api:1", "retrieve", "diagnose", domain="api"),
            _rec("x", "dl:1", "diagnose", "diagnose"), _rec("x", "qc:1", "retrieve", "retrieve", tier=2, domain="qc")]
    s = summarize_arm(recs)["slices"]
    assert (s["all7"]["n"], s["all7"]["accuracy"]) == (4, 0.5)
    assert (s["stem5"]["n"], s["stem5"]["accuracy"], s["stem5"]["fallback_rate"]) == (2, 1.0, 0.5)


def test_compare_reports_a_stem5_bootstrap():
    from eval.bench_router import compare_to_v1

    v1 = [_rec("router_v1_llm", f"os:{i}", "retrieve", "retrieve", domain="os") for i in range(5)] + \
         [_rec("router_v1_llm", f"dl:{i}", "diagnose", "retrieve") for i in range(5)]
    hy = [_rec("router_v2_hybrid", f"os:{i}", "retrieve", "diagnose", domain="os") for i in range(5)] + \
         [_rec("router_v2_hybrid", f"dl:{i}", "diagnose", "diagnose") for i in range(5)]
    out = compare_to_v1({"router_v1_llm": v1, "router_v2_hybrid": hy}, seed=42, B=100)["router_v2_hybrid"]
    assert out["bootstrap"]["accuracy"]["diff"] == pytest.approx(0.0)
    assert out["stem5_bootstrap"]["n"] == 5 and out["stem5_bootstrap"]["accuracy"]["diff"] == pytest.approx(1.0)


def test_scoped_test_locks_are_independent(tmp_path):
    from eval.bench_rag import acquire_test_lock, lock_path

    sha = "ab" * 32
    assert lock_path(sha, tmp_path).name == "test_split_abababababababab.json"
    assert lock_path(sha, tmp_path, "turn_latency").name == "test_split_abababababababab_turn_latency.json"
    with pytest.raises(ValueError):
        lock_path(sha, tmp_path, "../x")
    acquire_test_lock(sha, allow_retest=False, run_id="r1", argv=[], locks_dir=tmp_path)
    acquire_test_lock(sha, allow_retest=False, run_id="t1", argv=[], locks_dir=tmp_path, scope="turn_latency")
    with pytest.raises(RuntimeError):
        acquire_test_lock(sha, allow_retest=False, run_id="t2", argv=[], locks_dir=tmp_path, scope="turn_latency")


def test_a_max_samples_training_run_never_writes_the_artifact(monkeypatch, tmp_path):
    from eval import train_router_tier1 as tr
    from src.agents import router_v2 as r2

    def encoder():
        def enc(texts):
            rng = np.random.default_rng(abs(hash(tuple(texts))) % 2**32)
            v = rng.normal(size=(len(texts), 384))
            return v / np.linalg.norm(v, axis=1, keepdims=True)
        return enc

    monkeypatch.setattr(r2, "default_encoder", encoder)
    out = tmp_path / "router_tier1_v2.json"
    rc = tr.main(["--max-samples", "40", "--seed", "42", "--output", str(out), "--artifacts-root",
                  str(tmp_path / "artifacts"), "--cache-root", str(tmp_path / "cache")])
    assert rc == 0 and not out.exists()
    (run_dir,) = list((tmp_path / "artifacts").iterdir())
    summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["metrics"]["artifact_written_to"] is None and "--max-samples 40" in summary["notes"]
    assert summary["metrics"]["lodo_diagnostic_train_plus_val"] is None
    assert (run_dir / "tier1_artifact.json").exists()


def test_the_trainer_docstring_states_where_val_is_used():
    from eval import train_router_tier1 as tr

    doc = tr.__doc__
    assert "train + val" in doc and "never used for any choice" in doc and "test split is never read" in doc
    assert "Val and test are never touched" not in doc
