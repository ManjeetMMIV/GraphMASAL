"""Unit tests for the RAG benchmark tooling: splits, threshold tuning/guards, timing proxies,
arm plumbing, RAGAS key hygiene and aggregation. Offline (no Neo4j, OpenAI or model download)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from eval import bench_rag, rag_configs, splits, tune_adaptive
from eval.ragas_scoring import add_usage, key_sample
from src.retrieval.adaptive_chrag import AdaptiveCHRAGConfig, AdaptiveResult


# --------------------------------------------------------------------------- #
# Splits
# --------------------------------------------------------------------------- #

def test_split_is_deterministic_disjoint_complete_and_stratified():
    a, b = splits.make_split(42), splits.make_split(42)
    assert a == b
    assert splits.make_split(7) != a
    for domain, e in a["domains"].items():
        assert set(e["val"]).isdisjoint(e["test"])
        assert sorted(e["val"] + e["test"]) == list(range(e["n"]))
        assert len(e["val"]) == round(e["n"] * splits.VAL_FRACTION)
        assert e["role"] == ("ood" if domain in splits.OOD else "in_domain")


def test_committed_split_matches_generator_and_datasets():
    doc = splits.load_split(42)                      # verifies dataset hashes
    stored = {k: v for k, v in doc.items() if not k.startswith("_")}
    assert stored == splits.make_split(42)
    val = splits.questions(doc, "val")
    assert sum(q.role == "in_domain" for q in val) == 20 and sum(q.role == "ood" for q in val) == 16
    assert {q.qid for q in val}.isdisjoint({q.qid for q in splits.questions(doc, "test")})


def test_split_refuses_changed_dataset(tmp_path):
    doc = splits.make_split(42)
    doc["domains"]["dl"]["sha256"] = "0" * 64
    path = tmp_path / "split.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(ValueError, match="changed"):
        splits.load_split(path=path)


def test_text_hash_ignores_line_endings(tmp_path):
    lf, crlf = tmp_path / "lf.json", tmp_path / "crlf.json"
    lf.write_bytes(b'[\n  {"q": 1}\n]\n')
    crlf.write_bytes(b'[\r\n  {"q": 1}\r\n]\r\n')
    assert splits.text_sha256(lf) == splits.text_sha256(crlf)


# --------------------------------------------------------------------------- #
# Threshold selection (val only)
# --------------------------------------------------------------------------- #

def _rec(qid, role, plain_top1, plain_q=None, exp_q=None, exp_top1=None, plain_r=None, exp_r=None):
    return {"qid": qid, "role": role, "plain_top1": plain_top1, "expanded_top1": exp_top1 or plain_top1,
            "plain_quality": plain_q, "expanded_quality": exp_q, "plain_recall": plain_r, "expanded_recall": exp_r}


def test_select_theta_maximises_quality_then_minimises_expansion():
    records = [
        _rec("a", "in_domain", 0.1, plain_q=0.2, exp_q=0.8),    # expansion helps
        _rec("b", "in_domain", 0.5, plain_q=0.6, exp_q=0.6),    # expansion neutral
        _rec("c", "in_domain", 0.9, plain_q=0.9, exp_q=0.5),    # expansion hurts
    ]
    theta, table = tune_adaptive.select_theta(records)
    assert theta == pytest.approx(0.3)                          # expand "a" only (ties -> fewer expansions)
    assert {round(t["theta"], 6) for t in table} == {0.0, 0.3, 0.7, 1.0}
    best = next(t for t in table if t["theta"] == theta)
    assert best["objective"] == pytest.approx((0.8 + 0.6 + 0.9) / 3)


def test_select_theta_requires_min_gain_over_no_expansion():
    records = [_rec("a", "in_domain", 0.1, plain_q=0.50, exp_q=0.505),     # expansion helps by only 0.005
               _rec("b", "in_domain", 0.9, plain_q=0.50, exp_q=0.50)]
    assert tune_adaptive.select_theta(records)[0] > 0.0                    # no gain bar: any gain wins
    theta, table = tune_adaptive.select_theta(records, min_gain=0.01)
    assert theta == 0.0 and not any(t["eligible"] for t in table if t["theta"] > 0.0)
    big = [_rec("a", "in_domain", 0.1, plain_q=0.5, exp_q=0.6), _rec("b", "in_domain", 0.9, plain_q=0.5, exp_q=0.5)]
    theta, table = tune_adaptive.select_theta(big, min_gain=0.01)          # +0.05 mean gain clears the bar
    assert theta > 0.0 and next(t for t in table if t["theta"] == theta)["gain_vs_no_expansion"] == pytest.approx(0.05)


def test_select_theta_ignores_ood_quality_and_needs_scores():
    with pytest.raises(ValueError):
        tune_adaptive.select_theta([_rec("o", "ood", 0.1)])


def test_select_tau_separates_ood_and_is_independent_of_theta():
    theta = 0.6
    records = [
        _rec("id1", "in_domain", 0.9, exp_top1=0.9, plain_r=1.0, exp_r=1.0),
        _rec("id2", "in_domain", 0.4, exp_top1=0.7, plain_r=0.2, exp_r=0.8),   # expanded, then sufficient
        _rec("ood1", "ood", 0.05, exp_top1=0.10),
        _rec("ood2", "ood", 0.08, exp_top1=0.20),
    ]
    tau, table = tune_adaptive.select_tau(records, theta)
    assert 0.20 < tau <= theta
    best = next(t for t in table if t["tau_abstain"] == tau)
    assert best["balanced_accuracy"] == pytest.approx(1.0)
    assert best["abstain_rate_ood"] == 1.0 and best["abstain_rate_in_domain"] == 0.0
    assert tau == min(t["tau_abstain"] for t in table if t["balanced_accuracy"] == 1.0)  # ties -> fewer abstentions


def test_select_tau_does_not_collapse_to_zero_when_theta_is_zero():
    records = [_rec("id1", "in_domain", 0.9, plain_r=1.0), _rec("id2", "in_domain", 0.7, plain_r=0.8),
               _rec("ood1", "ood", 0.02), _rec("ood2", "ood", 0.06)]
    tau, table = tune_adaptive.select_tau(records, theta=0.0)              # nothing expands
    assert 0.06 < tau <= 0.7                                               # separates OOD from in-domain
    best = next(t for t in table if t["tau_abstain"] == tau)
    assert best["balanced_accuracy"] == pytest.approx(1.0) and best["abstain_rate_ood"] == 1.0
    assert best["abstain_rate_in_domain"] == 0.0


def test_insufficient_label_uses_fixed_recall_rule_on_the_selected_branch():
    r = _rec("x", "in_domain", 0.3, exp_top1=0.6, plain_r=0.9, exp_r=0.1)
    assert tune_adaptive.insufficient_label(r, theta=0.5) is True       # expanded branch, recall 0.1
    assert tune_adaptive.insufficient_label(r, theta=0.2) is False      # plain branch, recall 0.9
    assert tune_adaptive.insufficient_label(_rec("o", "ood", 0.9), theta=0.5) is True


# --------------------------------------------------------------------------- #
# Threshold guards
# --------------------------------------------------------------------------- #

def _write_thresholds(root: Path, *, smoke: bool, model="m/x", split_sha="abc", tuned_on="val",
                      arm="adaptive_chrag_v2", theta=0.4, settings=None):
    path = tune_adaptive.thresholds_path(model, smoke=smoke, arm=arm, root=root)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = {"theta": theta, "tau_abstain": 0.1, "cross_encoder_model": model, "tuned_on": tuned_on,
           "smoke_test": smoke, "split": {"sha256": split_sha}, "run_id": "r"}
    if settings is not None:
        doc.update(arm=arm, adaptive_config=tune_adaptive.pipeline_settings(settings))
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def test_test_split_needs_full_val_tuned_thresholds(tmp_path):
    kw = dict(model_name="m/x", split_sha256="abc", root=tmp_path)
    with pytest.raises(FileNotFoundError):
        tune_adaptive.resolve_thresholds(split="test", smoke_test=False, **kw)
    _write_thresholds(tmp_path, smoke=True)
    with pytest.raises(FileNotFoundError):                     # smoke file is never even considered for test
        tune_adaptive.resolve_thresholds(split="test", smoke_test=False, **kw)
    assert tune_adaptive.resolve_thresholds(split="val", smoke_test=True, **kw)["smoke_test"] is True
    _write_thresholds(tmp_path, smoke=False)
    got = tune_adaptive.resolve_thresholds(split="test", smoke_test=False, **kw)
    assert (got["theta"], got["tau_abstain"], got["smoke_test"]) == (0.4, 0.1, False)


def test_threshold_guards_reject_mismatches_and_manual_values_on_test(tmp_path):
    _write_thresholds(tmp_path, smoke=False, split_sha="other")
    with pytest.raises(ValueError, match="different split"):
        tune_adaptive.resolve_thresholds(split="val", smoke_test=False, model_name="m/x", split_sha256="abc", root=tmp_path)
    with pytest.raises(ValueError, match="manual"):
        tune_adaptive.resolve_thresholds(split="test", smoke_test=False, model_name="m/x", split_sha256="abc",
                                         theta=0.5, tau_abstain=0.1, root=tmp_path)
    manual = tune_adaptive.resolve_thresholds(split="val", smoke_test=False, model_name="m/x", split_sha256="abc",
                                              theta=0.5, tau_abstain=0.1, root=tmp_path)
    assert manual["source"].startswith("manual")


def test_thresholds_tuned_under_other_pipeline_settings_are_flagged_on_val_and_refused_on_test(tmp_path):
    path = _write_thresholds(tmp_path, smoke=False)
    doc = json.loads(path.read_text(encoding="utf-8"))
    tuned_cfg = AdaptiveCHRAGConfig(cross_encoder_model="m/x")
    kw = dict(smoke_test=False, model_name="m/x", split_sha256="abc", root=tmp_path)
    with pytest.raises(ValueError, match="does not record"):        # legacy file without settings
        tune_adaptive.resolve_thresholds(split="test", adaptive_config=tuned_cfg, **kw)
    doc["adaptive_config"] = tune_adaptive.pipeline_settings(tuned_cfg)
    path.write_text(json.dumps(doc), encoding="utf-8")
    same = tune_adaptive.resolve_thresholds(split="test", adaptive_config=tuned_cfg, **kw)
    assert same["config_mismatch"] == []
    other = AdaptiveCHRAGConfig(cross_encoder_model="m/x", rerank_k=10)
    with pytest.raises(ValueError, match="rerank_k"):
        tune_adaptive.resolve_thresholds(split="test", adaptive_config=other, **kw)
    assert tune_adaptive.resolve_thresholds(split="val", adaptive_config=other, **kw)["config_mismatch"] == ["rerank_k"]
    assert "theta" not in doc["adaptive_config"] and "tau_abstain" not in doc["adaptive_config"]


def test_thresholds_path_naming(tmp_path):
    p = _write_thresholds(tmp_path, smoke=True)
    assert p.name == "adaptive_chrag_v2.m__x.smoke.json"
    assert tune_adaptive.thresholds_path("m/x", smoke=False, arm="adaptive_chrag_v2_nocomp", root=tmp_path).name \
        == "adaptive_chrag_v2_nocomp.m__x.json"


def test_each_adaptive_arm_resolves_its_own_thresholds_file(tmp_path):
    base = AdaptiveCHRAGConfig(cross_encoder_model="m/x")
    nocomp, comp = (rag_configs.arm_config(base, a) for a in ("adaptive_chrag_v2", "adaptive_chrag_v2_comp"))
    kw = dict(smoke_test=False, model_name="m/x", split_sha256="abc", root=tmp_path)
    _write_thresholds(tmp_path, smoke=False, settings=nocomp)
    with pytest.raises(FileNotFoundError, match="--arm adaptive_chrag_v2_comp"):     # never borrows v2's file
        tune_adaptive.resolve_thresholds(split="val", adaptive_config=comp, arm="adaptive_chrag_v2_comp", **kw)
    _write_thresholds(tmp_path, smoke=False, arm="adaptive_chrag_v2_comp", theta=0.6, settings=comp)
    got = tune_adaptive.resolve_thresholds(split="test", adaptive_config=comp, arm="adaptive_chrag_v2_comp", **kw)
    assert got["theta"] == 0.6 and got["config_mismatch"] == []
    assert tune_adaptive.resolve_thresholds(split="test", adaptive_config=nocomp, **kw)["theta"] == 0.4


def test_compression_setting_is_part_of_the_thresholds_guard(tmp_path):
    base = AdaptiveCHRAGConfig(cross_encoder_model="m/x")
    comp = rag_configs.arm_config(base, "adaptive_chrag_v2_comp")
    _write_thresholds(tmp_path, smoke=False, settings=base)          # tuned with compression off
    kw = dict(smoke_test=False, model_name="m/x", split_sha256="abc", root=tmp_path)
    with pytest.raises(ValueError, match="compress"):
        tune_adaptive.resolve_thresholds(split="test", adaptive_config=comp, **kw)
    assert tune_adaptive.resolve_thresholds(split="val", adaptive_config=comp, **kw)["config_mismatch"] == ["compress"]


def test_thresholds_file_recorded_for_another_arm_is_refused(tmp_path):
    base = AdaptiveCHRAGConfig(cross_encoder_model="m/x")
    path = _write_thresholds(tmp_path, smoke=False, settings=base)
    doc = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**doc, "arm": "adaptive_chrag_v2_comp"}), encoding="utf-8")
    with pytest.raises(ValueError, match="tuned for arm"):
        tune_adaptive.resolve_thresholds(split="val", smoke_test=False, model_name="m/x", split_sha256="abc",
                                         root=tmp_path)


def test_arm_config_applies_overrides_on_top_of_shared_settings():
    base = AdaptiveCHRAGConfig(cross_encoder_model="m/x", rerank_k=10)
    comp = rag_configs.arm_config(base, "adaptive_chrag_v2_comp")
    assert comp.compress is True and comp.rerank_k == 10 and comp.cross_encoder_model == "m/x"
    default = rag_configs.arm_config(AdaptiveCHRAGConfig(), "adaptive_chrag_v2")
    assert default.compress is False and default.rerank_k == 20 and AdaptiveCHRAGConfig().compress is False
    assert rag_configs.arm_config(base, "adaptive_chrag_v2") == base
    assert set(rag_configs.ADAPTIVE_ARMS) <= set(rag_configs.CONFIG_NAMES)
    assert set(rag_configs.ADAPTIVE_ARMS) <= set(rag_configs.RUNNERS)


# --------------------------------------------------------------------------- #
# Timing proxies around frozen v1 objects
# --------------------------------------------------------------------------- #

class FakeConn:
    def __init__(self):
        self.calls = []

    def query(self, query, parameters=None, db=None):
        self.calls.append(query)
        if "queryNodes" in query:
            return [{"name": "Paging"}]
        return []

    def close(self):
        pass


def test_timed_conn_splits_vector_and_graph_cypher():
    tc = rag_configs.TimedConn(FakeConn())
    tc.query("CALL db.index.vector.queryNodes('concept_embedding', 3, $e) YIELD node RETURN node.name AS name", {})
    tc.query("MATCH (c:Concept)<-[:IS_PREREQUISITE_FOR]-(p) RETURN p", {})
    tc.query("MATCH (n) RETURN n", {})
    assert (tc.n_vector, tc.n_graph) == (1, 2) and tc.last_vector_rows == [{"name": "Paging"}]
    tc.close()                                                  # passthrough
    tc.reset()
    assert (tc.vector_ms, tc.graph_ms, tc.n_vector) == (0.0, 0.0, 0)


def test_recording_retriever_and_timed_llm_are_transparent():
    class R:
        flag = "x"

        def retrieve(self, q, sid, top_k=3):
            return [{"concept_id": "c1"}]

    rr = rag_configs.RecordingRetriever(R())
    assert rr.retrieve("q", "s", top_k=3) == [{"concept_id": "c1"}] and rr.last_results == [{"concept_id": "c1"}]
    assert rr.flag == "x" and rr.ms >= 0

    class L:
        model_name = "m"

        def invoke(self, messages):
            return "out"

    tl = rag_configs.TimedLLM(L())
    assert tl.invoke([]) == "out" and tl.calls == 1 and tl.model_name == "m"


# --------------------------------------------------------------------------- #
# adaptive arm: abstention never calls the generator
# --------------------------------------------------------------------------- #

class FakeAdaptive:
    def __init__(self, insufficient):
        self.insufficient = insufficient

    def retrieve(self, q, prerequisite_gap=False):
        lat = {k: 1.0 for k in ("retrieval", "rerank", "hyde", "graph", "compression", "cross_encoder", "total")}
        return AdaptiveResult(["ctx"], ["c1"], [0.1], 0.1, 0.12, True, ["low_score"], 1, self.insufficient, lat)


def _res(insufficient, nocomp_insufficient=None):
    calls = []
    res = rag_configs.BenchResources(adaptive_config=AdaptiveCHRAGConfig(theta=0.5, tau_abstain=0.2))
    res.adaptive = {"adaptive_chrag_v2": FakeAdaptive(insufficient)}
    if nocomp_insufficient is not None:
        res.adaptive["adaptive_chrag_v2_comp"] = FakeAdaptive(nocomp_insufficient)
    res.llm = object()
    res.generate = lambda q, ctx, llm, use_crag: calls.append((q, ctx, use_crag)) or "generated answer"
    return res, calls


def test_abstention_returns_flag_and_fixed_text_without_llm_call():
    res, calls = _res(insufficient=True)
    rec = rag_configs.run_adaptive_chrag_v2(res, "q")
    assert calls == [] and rec["output"] == rag_configs.ABSTAIN_TEXT
    assert rec["insufficient_evidence"] is True and rec["latency_breakdown_ms"]["generation"] == 0.0
    assert rec["retries_used"] == 1 and rec["triggered_expansion"] is True


def test_sufficient_evidence_generates_once_without_crag():
    res, calls = _res(insufficient=False)
    rec = rag_configs.run_adaptive_chrag_v2(res, "q")
    assert calls == [("q", ["ctx"], False)] and rec["output"] == "generated answer"


def test_comp_arm_runs_its_own_pipeline():
    res, calls = _res(insufficient=False, nocomp_insufficient=True)
    rec = rag_configs.RUNNERS["adaptive_chrag_v2_comp"](res, "q")
    assert calls == [] and rec["insufficient_evidence"] is True          # the nocomp pipeline's verdict
    assert rag_configs.RUNNERS["adaptive_chrag_v2"](res, "q")["output"] == "generated answer"


# --------------------------------------------------------------------------- #
# RAGAS plumbing
# --------------------------------------------------------------------------- #

def test_ragas_cache_key_only_holds_fields_the_metric_reads():
    s = {"question": "q", "answer": "a", "contexts": ["c"], "ground_truth": "g"}
    assert key_sample("answer_relevancy", s) == {"question": "q", "answer": "a", "contexts": [], "ground_truth": None}
    assert key_sample("context_recall", s) == {"question": "q", "answer": None, "contexts": ["c"], "ground_truth": "g"}


def test_add_usage_propagates_unknown_cost():
    a = {"llm_calls": 1, "cost_usd": 0.1, "equivalent_cost_usd": 0.1, "unpriced_models": []}
    b = {"llm_calls": 2, "cost_usd": None, "equivalent_cost_usd": 0.2, "unpriced_models": ["x"]}
    out = add_usage(add_usage(None, a), b)
    assert out["llm_calls"] == 3 and out["cost_usd"] is None and out["equivalent_cost_usd"] == pytest.approx(0.3)


# --------------------------------------------------------------------------- #
# Aggregation and CLI
# --------------------------------------------------------------------------- #

def _sample(config, qid, domain, insufficient=None, faith=0.8, recall=0.5, total=100.0):
    return {"sample_id": f"{config}|{qid}", "config": config, "qid": qid, "domain": domain, "role": "in_domain",
            "insufficient_evidence": insufficient, "triggered_expansion": insufficient is not None,
            "latency_breakdown_ms": {"total": total}, "cost_usd": 0.001, "equivalent_cost_usd": 0.002,
            "tokens": {"total": 10}, "llm_calls": 1,
            "_scores": {"faithfulness": faith, "answer_relevancy": 0.9, "context_precision": 0.7, "context_recall": recall}}


def test_aggregate_reports_macro_micro_coverage_and_abstention_policy():
    samples = [
        _sample("adaptive_chrag_v2", "dl:0", "dl", insufficient=False, faith=1.0),
        _sample("adaptive_chrag_v2", "dl:1", "dl", insufficient=True),
        _sample("adaptive_chrag_v2", "qc:0", "qc", insufficient=False, faith=0.5, recall=1.0),
    ]
    ragas = {s["sample_id"]: {"scores": s["_scores"]} for s in samples}
    ragas["adaptive_chrag_v2|dl:1"]["scores"] = {"context_precision": 0.1, "context_recall": 0.0}
    m = bench_rag.aggregate(samples, ragas, ["adaptive_chrag_v2"])["adaptive_chrag_v2"]["in_domain"]
    assert m["coverage"] == pytest.approx(2 / 3) and m["expansion_rate"] == pytest.approx(1.0)
    f = m["ragas"]["faithfulness"]
    assert f["per_domain"] == {"dl": 1.0, "qc": 0.5} and f["macro"] == pytest.approx(0.75)   # answered only
    assert f["macro_abstain_as_zero"] == pytest.approx(((1.0 + 0.0) / 2 + 0.5) / 2)
    r = m["ragas"]["context_recall"]
    assert r["per_domain"] == {"dl": 0.25, "qc": 1.0} and r["micro"] == pytest.approx(0.5)  # abstained still scored
    assert m["latency_ms"]["total"]["p50"] == 100.0 and m["equivalent_cost_usd_per_query"] == pytest.approx(0.002)


def test_uncached_latency_excludes_samples_served_from_the_llm_cache():
    fast_cached = dict(_sample("bm25_dense_rerank", "net:0", "net", total=50.0), cache_hits=1)
    slow = dict(_sample("bm25_dense_rerank", "net:1", "net", total=900.0), cache_hits=0)
    m = bench_rag.aggregate([fast_cached, slow], {}, ["bm25_dense_rerank"])["bm25_dense_rerank"]["in_domain"]
    assert m["latency_ms"]["total"]["n"] == 2 and m["n_uncached"] == 1
    assert m["latency_ms_uncached"]["total"] == {"mean": 900.0, "p50": 900.0, "p95": 900.0, "n": 1}


def test_cli_flags_and_smoke_selection():
    args = bench_rag.build_parser().parse_args(["--smoke-test"])
    assert args.seed == 42 and args.smoke_test and args.config == ["all"] and args.split == "val"
    assert args.rerank_k is None and args.ragas_metrics == "all"
    more = bench_rag.build_parser().parse_args(["--split", "val", "--rerank-k", "10", "--ragas-metrics", "context"])
    assert (more.split, more.rerank_k, more.ragas_metrics) == ("val", 10, "context")
    assert bench_rag.resolve_configs(["all"]) == list(rag_configs.CONFIG_NAMES)
    assert bench_rag.resolve_configs(["adaptive_chrag_v2", "dense_only"]) == ["dense_only", "adaptive_chrag_v2"]
    nc = bench_rag.build_parser().parse_args(["--config", "adaptive_chrag_v2_comp", "adaptive_chrag_v2"])
    assert bench_rag.resolve_configs(nc.config) == ["adaptive_chrag_v2", "adaptive_chrag_v2_comp"]
    t = tune_adaptive.build_parser()
    assert t.parse_args([]).arm == "adaptive_chrag_v2" and t.parse_args([]).seed == 42
    assert t.parse_args([]).min_expand_gain == 0.01 and t.parse_args(["--min-expand-gain", "0"]).min_expand_gain == 0.0
    assert t.parse_args(["--arm", "adaptive_chrag_v2_comp", "--smoke-test"]).arm == "adaptive_chrag_v2_comp"
    with pytest.raises(SystemExit):
        t.parse_args(["--arm", "dense_only"])
    val = splits.questions(splits.load_split(42), "val")
    smoke = bench_rag.select_questions(val, smoke_test=True, max_samples=None, seed=42)
    assert len(smoke) == 5 and sorted(q.domain for q in smoke) == sorted(splits.IN_DOMAIN)
    assert smoke == bench_rag.select_questions(val, smoke_test=True, max_samples=None, seed=42)
    tune_args = tune_adaptive.smoke_subset(val, 42)
    assert len(tune_args) == 10 and sum(q.role == "ood" for q in tune_args) == 5


# --------------------------------------------------------------------------- #
# Fail-loud error handling and test-split protection
# --------------------------------------------------------------------------- #

class NoneConn:
    """Mimics ``Neo4jConnection.query`` after a failed Cypher call: it prints and returns None."""

    def query(self, query, parameters=None, db=None):
        return None


def test_timed_conn_raises_when_neo4j_query_returns_none():
    tc = rag_configs.TimedConn(NoneConn())
    with pytest.raises(RuntimeError, match="Neo4j query failed"):
        tc.query("CALL db.index.vector.queryNodes('concept_embedding', 3, $e) YIELD node RETURN node", {})
    assert (tc.n_vector, tc.n_graph) == (0, 0)                  # a failed query is not counted as a result
    ok = rag_configs.TimedConn(FakeConn())
    assert ok.query("MATCH (n) RETURN n") == [] and ok.n_graph == 1   # a real empty result still passes


def test_tuning_failures_flags_errored_samples_and_missing_ragas_scores():
    assert tune_adaptive.tuning_failures([], [{"sample_id": "a|plain", "scores": {"context_recall": 1.0}}]) == []
    out = tune_adaptive.tuning_failures(
        [("dl:1", "RuntimeError: Neo4j query failed")],
        [{"sample_id": "db:4|plain", "scores": {"context_recall": None}, "errors": {"context_recall": "Timeout: x"}},
         {"sample_id": "db:4|expanded", "scores": {"context_precision": None}, "notes": {"context_precision": "nan"}}])
    assert len(out) == 3
    assert "dl:1" in out[0] and "Timeout" in out[1] and "context_precision is None" in out[2]


def test_tune_main_refuses_to_write_thresholds_when_a_sample_errors(tmp_path, monkeypatch, capsys):
    import types

    from eval import cache as eval_cache
    from eval import logger as eval_logger
    from eval import ragas_scoring

    class BoomPipeline:
        def explore(self, question):
            raise RuntimeError("Neo4j query failed")

    class FakeScorer:
        def __init__(self, **kw):
            self.usage = None
            self.cache = types.SimpleNamespace(stats={})

        def score(self, sample, metrics):
            raise AssertionError("never reached: every sample errors before scoring")

    class TmpLogger(eval_logger.RunLogger):
        def __init__(self, *a, **kw):
            super().__init__(*a, root=tmp_path / "artifacts", **kw)

    out_path = tmp_path / "thresholds" / "t.json"
    monkeypatch.setattr(tune_adaptive, "thresholds_path", lambda *a, **kw: out_path)
    monkeypatch.setattr(tune_adaptive, "load_dotenv", lambda *a, **kw: None)
    monkeypatch.setattr(eval_logger, "RunLogger", TmpLogger)
    monkeypatch.setattr(eval_cache, "enable_llm_disk_cache",
                        lambda **kw: types.SimpleNamespace(stats={}))
    monkeypatch.setattr(ragas_scoring, "RagasScorer", FakeScorer)
    monkeypatch.setattr(rag_configs, "build_resources", lambda cfg, **kw: types.SimpleNamespace(
        adaptive={"adaptive_chrag_v2": BoomPipeline()}, setup={}, conn=None))

    rc = tune_adaptive.main(["--smoke-test", "--seed", "42", "--run-id", "refuse-test"])
    assert rc == 1
    assert not out_path.exists() and not out_path.parent.exists()      # no thresholds file written
    run_dir = tmp_path / "artifacts" / "refuse-test"
    assert not (run_dir / "tune_sweep.json").exists()
    assert "REFUSED" in capsys.readouterr().out


def test_bench_defaults_to_val_and_rejects_retest_flag_off_test():
    p = bench_rag.build_parser()
    assert p.parse_args([]).split == "val" and p.parse_args([]).allow_retest is False
    assert p.parse_args(["--split", "test", "--allow-retest"]).allow_retest is True


def test_second_test_run_on_same_split_hash_is_blocked_unless_allowed(tmp_path):
    kw = dict(locks_dir=tmp_path / "locks", argv=["--split", "test"], git_sha="abc")
    path = bench_rag.acquire_test_lock("a" * 64, allow_retest=False, run_id="run1", **kw)
    assert path.exists() and json.loads(path.read_text())["first_run"]["run_id"] == "run1"
    with pytest.raises(RuntimeError, match="already used by run run1"):
        bench_rag.acquire_test_lock("a" * 64, allow_retest=False, run_id="run2", **kw)
    bench_rag.acquire_test_lock("a" * 64, allow_retest=True, run_id="run3", **kw)
    doc = json.loads(path.read_text())
    assert doc["first_run"]["run_id"] == "run1" and [r["run_id"] for r in doc["retests"]] == ["run3"]
    other = bench_rag.acquire_test_lock("b" * 64, allow_retest=False, run_id="run4", **kw)   # new split hash
    assert other != path and other.exists()


def test_run_failed_and_aggregate_count_errors_missing_ragas_and_hyde_failures():
    assert bench_rag.run_failed(0, 0) is False
    assert bench_rag.run_failed(1, 0) and bench_rag.run_failed(0, 2)
    good = _sample("adaptive_chrag_v2", "dl:0", "dl", insufficient=False)
    bad = _sample("adaptive_chrag_v2", "dl:1", "dl", insufficient=False)
    bad["adaptive"] = {"expansion": {"hyde_failed": True}}
    ragas = {s["sample_id"]: {"scores": dict(s["_scores"])} for s in (good, bad)}
    ragas[bad["sample_id"]]["scores"]["faithfulness"] = None
    m = bench_rag.aggregate([good, bad], ragas, ["adaptive_chrag_v2"])["adaptive_chrag_v2"]["in_domain"]
    assert (m["n_errors"], m["n_ragas_missing"], m["hyde_failed"]) == (0, 1, 1)
    errored = dict(_sample("adaptive_chrag_v2", "dl:2", "dl", insufficient=False), error="RuntimeError: x")
    m2 = bench_rag.aggregate([good, errored], {good["sample_id"]: {"scores": good["_scores"]}},
                             ["adaptive_chrag_v2"])["adaptive_chrag_v2"]["in_domain"]
    assert m2["n_errors"] == 1 and m2["n_ragas_missing"] == 0
    assert "n_err" in bench_rag.format_table({"adaptive_chrag_v2": {"in_domain": m}})
