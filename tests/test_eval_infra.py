"""Unit tests for eval.config, eval.cache and eval.logger (offline; all files under tmp_path)."""
from __future__ import annotations

import argparse
import json
import random
import re

import pytest
from langchain_core.language_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage

from eval import cache as ec
from eval import config as cfg
from eval import logger as el


# --------------------------------------------------------------------------- #
# config
# --------------------------------------------------------------------------- #

def test_set_global_seed_is_reproducible():
    np = pytest.importorskip("numpy")
    cfg.set_global_seed(42)
    a = (random.random(), float(np.random.rand()))
    cfg.set_global_seed(42)
    b = (random.random(), float(np.random.rand()))
    assert a == b


def test_price_lookup_and_unknown_models():
    mini = cfg.PRICING_USD_PER_1M["gpt-4o-mini"]
    assert cfg.price_for("gpt-4o-mini") is mini
    assert cfg.price_for("gpt-4o-mini-2024-07-18") is mini          # dated snapshot -> base
    assert cfg.price_for("gpt-4o-2024-08-06") is cfg.PRICING_USD_PER_1M["gpt-4o"]
    assert cfg.price_for("gpt-3.5-turbo") is None                    # not verified -> no guess
    assert cfg.price_for("gpt-4o-minimal") is None
    assert cfg.estimate_cost_usd("gpt-3.5-turbo", 100, 100) is None
    expected = (800 * mini.input + 200 * mini.cached_input + 50 * mini.output) / 1e6
    assert cfg.estimate_cost_usd("gpt-4o-mini", 1000, 50, cached_input_tokens=200) == pytest.approx(expected)


def test_common_args_and_run_config(monkeypatch):
    monkeypatch.delenv("GRAPHMASAL_OPENAI_MODEL", raising=False)
    monkeypatch.setenv("OPENAI_CHAT_MODEL", "gpt-4o")
    args = cfg.add_common_args(argparse.ArgumentParser()).parse_args(["--smoke-test", "--max-samples", "50"])
    assert args.seed == 42 and args.smoke_test and not args.no_cache
    rc = cfg.make_run_config("unit", args)
    assert rc.sample_limit == cfg.SMOKE_TEST_MAX_SAMPLES          # smoke caps at 10
    assert rc.chat_model == "gpt-4o"                               # same precedence as src/agents/llm.py
    assert re.fullmatch(r"unit-\d{8}-\d{6}-([0-9a-f]{7}|nogit)-s42", rc.run_id)
    full = cfg.make_run_config("unit", cfg.add_common_args(argparse.ArgumentParser()).parse_args([]))
    assert full.sample_limit is None and full.use_cache


# --------------------------------------------------------------------------- #
# cache
# --------------------------------------------------------------------------- #

def test_stable_hash_is_order_invariant():
    assert ec.stable_hash({"a": 1, "b": [1, 2]}) == ec.stable_hash({"b": [1, 2], "a": 1})
    assert ec.stable_hash({"a": 1}) != ec.stable_hash({"a": 2})
    assert len(ec.stable_hash("x")) == 64


def test_json_disk_cache_round_trip_and_get_or_compute(tmp_path):
    c = ec.JSONDiskCache("unit", root=tmp_path)
    calls = []

    def compute():
        calls.append(1)
        return {"score": 0.5}

    v1, hit1 = c.get_or_compute({"q": "x"}, compute)
    v2, hit2 = c.get_or_compute({"q": "x"}, compute)
    assert (v1, hit1, v2, hit2) == ({"score": 0.5}, False, {"score": 0.5}, True)
    assert len(calls) == 1
    assert c.stats == {"hits": 1, "misses": 1, "writes": 1}
    key = ec.stable_hash({"q": "x"})
    stored = json.loads(c.path_for(key).read_text(encoding="utf-8"))
    assert stored["key"] == key and stored["request"] == {"q": "x"}


def test_disabled_cache_always_recomputes(tmp_path):
    c = ec.JSONDiskCache("unit", root=tmp_path, enabled=False)
    calls = []
    for _ in range(2):
        c.get_or_compute({"q": "x"}, lambda: calls.append(1) or 1)
    assert len(calls) == 2 and not any(tmp_path.rglob("*.json"))


def test_ragas_sample_key_depends_on_sample_and_judge():
    s = {"question": "q", "answer": "a", "contexts": ["c"], "ground_truth": "g"}
    k = ec.ragas_sample_key("faithfulness", s, judge_model="gpt-4o-mini", embedding_model="m", ragas_version="0.4.3")
    assert ec.stable_hash(k) == ec.stable_hash(dict(k))
    k2 = ec.ragas_sample_key("faithfulness", s, judge_model="gpt-4o", embedding_model="m", ragas_version="0.4.3")
    assert ec.stable_hash(k) != ec.stable_hash(k2)


@pytest.fixture
def llm_cache(tmp_path):
    cache = ec.enable_llm_disk_cache(root=tmp_path)
    yield cache
    ec.disable_llm_disk_cache()


def _fake_model(*contents):
    msgs = [
        AIMessage(content=c, usage_metadata={"input_tokens": 1000, "output_tokens": 100, "total_tokens": 1100},
                  response_metadata={"model_name": "gpt-4o-mini-2024-07-18"})
        for c in contents
    ]
    return GenericFakeChatModel(messages=iter(msgs))


def test_langchain_disk_cache_miss_then_hit(llm_cache):
    model = _fake_model("first", "second")
    prompt = [HumanMessage(content="hello")]
    a = model.invoke(prompt)
    b = model.invoke(prompt)  # identical prompt -> served from disk, fake iterator not advanced
    assert a.content == b.content == "first"
    assert not a.response_metadata.get(ec.CACHE_HIT_FLAG)
    assert b.response_metadata.get(ec.CACHE_HIT_FLAG) is True
    assert llm_cache.stats == {"hits": 1, "misses": 1, "writes": 1}
    c = model.invoke([HumanMessage(content="different")])
    assert c.content == "second"


# --------------------------------------------------------------------------- #
# logger
# --------------------------------------------------------------------------- #

def test_track_usage_counts_tokens_and_zero_cost_cache_hits(llm_cache):
    model = _fake_model("x", "y")
    with el.track_usage() as tracker:
        model.invoke([HumanMessage(content="p")])
        model.invoke([HumanMessage(content="p")])  # cache hit
    stats = tracker.snapshot()["gpt-4o-mini-2024-07-18"]
    assert stats["calls"] == 2 and stats["cache_hits"] == 1
    assert stats["input_tokens"] == 1000 and stats["output_tokens"] == 100   # billed once
    assert stats["cost_usd"] == pytest.approx(cfg.estimate_cost_usd("gpt-4o-mini", 1000, 100))
    model.invoke([HumanMessage(content="outside")])  # outside the block: not tracked
    assert tracker.snapshot()["gpt-4o-mini-2024-07-18"]["calls"] == 2


def test_equivalent_cost_prices_cache_hits_but_billed_cost_does_not(llm_cache):
    model = _fake_model("x")
    with el.track_usage() as tracker:
        model.invoke([HumanMessage(content="p")])
        model.invoke([HumanMessage(content="p")])  # cache hit: $0 billed, same tokens as the original
    totals = tracker.totals()
    one_call = cfg.estimate_cost_usd("gpt-4o-mini", 1000, 100)
    assert totals["cost_usd"] == pytest.approx(one_call)
    assert totals["equivalent_cost_usd"] == pytest.approx(2 * one_call)
    assert (totals["hit_input_tokens"], totals["hit_output_tokens"]) == (1000, 100)


def test_unpriced_model_reports_none_cost():
    t = el.UsageTracker()
    t._record("gpt-3.5-turbo", 10, 5, 0, hit=False)
    assert el.usage_totals(t.snapshot())["cost_usd"] is None
    assert el.usage_totals(t.snapshot())["unpriced_models"] == ["gpt-3.5-turbo"]
    assert el.usage_totals(t.snapshot())["equivalent_cost_usd"] is None


def test_run_logger_writes_artifacts(tmp_path, llm_cache):
    data = tmp_path / "ds.json"
    data.write_text("[]", encoding="utf-8")
    rc = cfg.RunConfig(name="unit", run_id="unit-run", smoke_test=True)
    log = el.RunLogger(rc, root=tmp_path / "artifacts", dataset_path=data)
    model = _fake_model("answer")

    with log.sample("s1", input="q", expected="answer") as rec:
        rec["output"] = model.invoke([HumanMessage(content="q")]).content
        rec["retrieved_ids"] = ["c1", "c2"]
    with log.sample("s2", input="q2"):
        raise RuntimeError("boom")
    summary = log.finalize({"accuracy": 1.0}, cache_stats=llm_cache.stats, quiet=True)

    run_dir = tmp_path / "artifacts" / "unit-run"
    config = json.loads((run_dir / "config.json").read_text(encoding="utf-8"))
    assert config["run"]["run_id"] == "unit-run" and len(config["dataset"]["sha256"]) == 64
    rows = [json.loads(line) for line in (run_dir / "samples.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [r["sample_id"] for r in rows] == ["s1", "s2"]
    assert rows[0]["tokens"] == {"input": 1000, "output": 100, "total": 1100}
    assert rows[0]["llm_calls"] == 1 and rows[0]["retrieved_ids"] == ["c1", "c2"] and rows[0]["latency_ms"] >= 0
    assert rows[1]["error"] == "RuntimeError: boom" and rows[1]["llm_calls"] == 0
    saved = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
    assert saved == json.loads(json.dumps(summary, default=str))
    assert saved["n_samples"] == 2 and saved["n_errors"] == 1 and saved["metrics"] == {"accuracy": 1.0}
    assert saved["usage"]["input_tokens"] == 1000

    with pytest.raises(FileExistsError):  # never overwrite an existing run
        el.RunLogger(rc, root=tmp_path / "artifacts")
