"""eval/bench_turn_latency.py, offline: throwaway-student cleanup with a fake Neo4j driver, per-turn
timing for both arms with scripted graphs, aggregation, and main() end to end with fakes."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessageChunk

import eval.bench_turn_latency as btl

# --------------------------------------------------------------------------- #
# Fake Neo4j driver (only the three bench queries)
# --------------------------------------------------------------------------- #


class FakeDB:
    def __init__(self, delete_works=True):
        self.students: set[str] = set()
        self.memories: dict[str, set[str]] = {}
        self.delete_works = delete_works
        self.queries: list[str] = []


class _Result:
    def __init__(self, record=None):
        self.record = record

    def consume(self):
        return None

    def single(self):
        return self.record


class _Tx:
    def __init__(self, db):
        self.db = db

    def run(self, query, **params):
        q = " ".join(query.split())
        self.db.queries.append(q)
        if q.startswith("MERGE (s:Student"):
            self.db.students.add(params["sid"])
            return _Result()
        if "DETACH DELETE" in q:
            if self.db.delete_works:
                self.db.students.discard(params["sid"])
                self.db.memories.pop(params["sid"], None)
            return _Result()
        if "count(DISTINCT s)" in q:
            ids = set(params["ids"])
            return _Result({"students": len(self.db.students & ids),
                            "memories": sum(len(self.db.memories.get(s, ())) for s in ids & self.db.students)})
        raise AssertionError(f"unexpected query {q}")


class _Session:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute_write(self, fn):
        return fn(_Tx(self.db))

    def execute_read(self, fn):
        return fn(_Tx(self.db))


class FakeDriver:
    def __init__(self, db):
        self.db = db

    def session(self):
        return _Session(self.db)


def test_ids_and_namespaces_are_per_arm_and_prefixed():
    ids = {arm: btl.student_id_for("run1", arm) for arm in btl.ARMS}
    assert all(s.startswith(btl.STUDENT_PREFIX) for s in ids.values()) and len(set(ids.values())) == 2
    spaces = {btl.cache_namespace(arm) for arm in btl.ARMS}
    assert len(spaces) == 2 and not any(s.startswith("llm_router_") for s in spaces)


def test_cleanup_removes_only_the_throwaway_students_and_their_memories():
    db = FakeDB()
    driver = FakeDriver(db)
    ids = [btl.student_id_for("r", a) for a in btl.ARMS]
    btl.create_students(driver, ids)
    db.students.add("real_student")
    db.memories = {ids[0]: {"m1", "m2"}, "real_student": {"m3"}}
    assert btl.cleanup(driver, ids) == {"students": 0, "memories": 0}
    assert db.students == {"real_student"} and db.memories == {"real_student": {"m3"}}


def test_cleanup_refuses_ids_without_the_throwaway_prefix():
    db = FakeDB()
    db.students = {"alice", "eval_latency_x_pipeline_v1"}
    with pytest.raises(ValueError, match="non-throwaway"):
        btl.cleanup(FakeDriver(db), ["eval_latency_x_pipeline_v1", "alice"])
    assert db.students == {"alice", "eval_latency_x_pipeline_v1"} and db.queries == []


def test_cleanup_fails_loud_on_leftovers():
    db = FakeDB(delete_works=False)
    sid = btl.student_id_for("r", "pipeline_v2")
    db.students, db.memories = {sid}, {sid: {"m"}}
    with pytest.raises(RuntimeError, match="cleanup left"):
        btl.cleanup(FakeDriver(db), [sid])


def test_delete_query_is_scoped_to_one_student_id():
    q = " ".join(btl.Q_DELETE_STUDENT.split())
    assert q.startswith("MATCH (s:Student {id: $sid})") and "DETACH DELETE m, s" in q


# --------------------------------------------------------------------------- #
# One turn per arm
# --------------------------------------------------------------------------- #

class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class V1Graph:
    def __init__(self, clock, script):
        self.clock, self.script, self.calls = clock, script, []

    def stream(self, state, stream_mode=None):
        self.calls.append(stream_mode)
        for t, event in self.script:
            self.clock.now = t
            yield event


def test_v1_time_to_first_text_is_the_tutor_update():
    clock = Clock()
    graph = V1Graph(clock, [(0.5, {"Router": {"route": "diagnose"}}), (0.9, {"Diagnoser": {"affected_concepts": []}}),
                            (1.2, {"Planner": None}), (2.0, {"Tutor": {"final_response": "Answer"}})])
    out = btl.run_v1_turn(graph, {}, clock=clock)
    assert graph.calls == ["updates"]
    assert out["ttft_ms"] == pytest.approx(2000) and out["final_message_ms"] == out["ttft_ms"]
    assert out["total_ms"] == pytest.approx(2000) and out["node_done_ms"]["Planner"] == pytest.approx(1200)
    assert (out["route"], out["tier"], out["streamed_tokens"], out["final_chars"]) == ("diagnose", None, 0, 6)
    # v1 streams no draft: no swap classification, only the final text.
    assert (out["swap_kind"], out["draft_text"], out["final_text"]) == (None, None, "Answer")


class V2Graph:
    def __init__(self, clock, script):
        self.clock, self.script = clock, script

    async def astream(self, state, config=None, stream_mode=None):
        for item in self.script:
            if isinstance(item, BaseException):
                raise item
            t, mode, chunk = item
            self.clock.now = t
            yield mode, chunk


TAGGED = {"langgraph_node": "Tutor", "tags": ["tutor_answer"]}
V2_SCRIPT = [
    (0.05, "updates", {"Router": {"route": "retrieve", "route_meta": {"tier": 1, "decided_by": "tier1"}}}),
    (0.10, "updates", {"MemoryRecall": {"long_term_memory": "m"}}),
    (0.20, "updates", {"Planner": {"learning_paths": []}}),
    (0.40, "messages", (AIMessageChunk(content="An"), TAGGED)),
    (0.45, "messages", (AIMessageChunk(content="swer"), TAGGED)),
    (0.80, "updates", {"Tutor": {"final_response": "Answer", "pipeline_warnings": [{"stage": "crag", "error": "e"}]}}),
    (0.95, "updates", {"MemoryWriter": None}),
]


def test_v2_turn_reports_streamed_timing():
    clock = Clock()
    out = asyncio.run(btl.run_v2_turn(V2Graph(clock, V2_SCRIPT), {}, clock=clock))
    assert out["ttft_ms"] == pytest.approx(400) and out["final_message_ms"] == pytest.approx(800)
    assert out["total_ms"] == pytest.approx(950) and out["streamed_tokens"] == 2
    assert out["node_done_ms"]["MemoryWriter"] == pytest.approx(950)
    assert (out["route"], out["tier"], out["decided_by"], out["final_chars"]) == ("retrieve", 1, "tier1", 6)
    assert out["pipeline_warnings"] == [{"stage": "crag", "error": "e"}]
    # Streamed "Answer" equals the final message: no swap, and no CRAG correction in this script.
    assert (out["crag_corrected"], out["replaces_draft"]) == (False, False)
    assert (out["swap_kind"], out["draft_text"], out["final_text"]) == ("none", "Answer", "Answer")


def test_v2_turn_records_a_crag_corrected_swap():
    clock = Clock()
    script = V2_SCRIPT[:5] + [(0.80, "updates", {"Tutor": {"final_response": "Corrected answer",
                                                           "crag": {"corrected": True}}})] + V2_SCRIPT[6:]
    out = asyncio.run(btl.run_v2_turn(V2Graph(clock, script), {}, clock=clock))
    assert (out["crag_corrected"], out["replaces_draft"]) == (True, True)
    assert (out["swap_kind"], out["draft_text"], out["final_text"]) == ("crag_rewrite", "Answer", "Corrected answer")


def test_v2_turn_classifies_an_appended_video_block():
    from src.agents.tutor_agent import _make_youtube_links

    clock = Clock()
    final = "Answer" + _make_youtube_links("Answer")
    script = V2_SCRIPT[:5] + [(0.80, "updates", {"Tutor": {"final_response": final}})] + V2_SCRIPT[6:]
    out = asyncio.run(btl.run_v2_turn(V2Graph(clock, script), {}, clock=clock))
    assert (out["swap_kind"], out["replaces_draft"], out["crag_corrected"]) == ("video_suffix", True, False)
    assert out["final_text"] == final and out["draft_text"] == "Answer"


@pytest.mark.parametrize("concept", ["Learning Rate in Gradient Descent", "Example:", "TCP/IP & DNS (\u03b1)", "x"])
def test_video_suffix_pattern_matches_the_real_tutor_helper(concept):
    # Pins VIDEO_SUFFIX_RE to src.agents.tutor_agent._make_youtube_links, so a change there fails here.
    from src.agents.tutor_agent import _make_youtube_links

    assert btl.VIDEO_SUFFIX_RE.fullmatch(_make_youtube_links(concept))


def test_classify_swap_rules():
    from src.agents.tutor_agent import _make_youtube_links

    video = _make_youtube_links("Topic")
    assert btl.classify_swap(None, "Final", None) is None  # arm without a streamed draft (v1)
    assert btl.classify_swap("", "Final", False) == "none"  # nothing was shown before the message
    assert btl.classify_swap("Same", "Same", False) == "none"
    assert btl.classify_swap("Draft", None, False) == "none"  # no final message arrived
    assert btl.classify_swap("Body", "Body" + video, False) == "video_suffix"
    # A CRAG correction is a rewrite even when it keeps the draft as a prefix or ends in videos.
    assert btl.classify_swap("Body", "Body" + video, True) == "crag_rewrite"
    assert btl.classify_swap("Body", "Rewritten body", True) == "crag_rewrite"
    # Anything else that changed is "other": a body change, a non-video suffix, or videos plus more.
    assert btl.classify_swap("Body", "Rewritten body", False) == "other"
    assert btl.classify_swap("Body", "Body and more", False) == "other"
    assert btl.classify_swap("Body", "Body" + video + "\nextra", False) == "other"
    assert btl.classify_swap("Body", "Changed" + video, False) == "other"


def test_summarize_reports_flag_rates_and_warning_stages():
    a, b, c = _rec("a", 1, 2), _rec("b", 1, 2), _rec("c", 1, 2)
    a.update(crag_corrected=True, replaces_draft=True, pipeline_warnings=[{"stage": "compression", "error": "x"}])
    b.update(crag_corrected=False, replaces_draft=False)
    s = btl.summarize({"pipeline_v2": [a, b, c]})["pipeline_v2"]
    assert s["crag_corrected_rate"] == {"n": 2, "n_true": 1, "rate": 0.5}
    assert s["replaces_draft_rate"] == {"n": 2, "n_true": 1, "rate": 0.5}
    assert s["pipeline_warnings"] == 1 and s["pipeline_warning_stages"] == {"compression": 1}
    v1 = btl.summarize({"pipeline_v1": [_rec("a", 1, 2)]})["pipeline_v1"]
    assert v1["crag_corrected_rate"] == {"n": 0, "n_true": 0, "rate": None}
    assert v1["swap_kind_counts"] == {}


def test_summarize_counts_swap_kinds_over_successful_turns():
    recs = [_rec(q, 1, 2) for q in "abcde"] + [_rec("f", 1, 2, error="X: y")]
    for r, kind in zip(recs, ["none", "video_suffix", "video_suffix", "crag_rewrite", "other", "other"]):
        r["swap_kind"] = kind
    s = btl.summarize({"pipeline_v2": recs})["pipeline_v2"]
    assert s["swap_kind_counts"] == {"none": 1, "video_suffix": 2, "grounding_note": 0, "crag_rewrite": 1, "other": 1}


def test_v2_turn_failure_raises_instead_of_reporting_a_time():
    clock = Clock()
    graph = V2Graph(clock, [V2_SCRIPT[0], ConnectionError("neo4j down")])
    with pytest.raises(RuntimeError, match="ConnectionError: neo4j down"):
        asyncio.run(btl.run_v2_turn(graph, {}, clock=clock))


# --------------------------------------------------------------------------- #
# Aggregation
# --------------------------------------------------------------------------- #

def _rec(qid, ttft, total, cache_hits=0, error=None, route="retrieve"):
    return {"qid": qid, "ttft_ms": ttft, "final_message_ms": total - 1, "total_ms": total, "cache_hits": cache_hits,
            "error": error, "route": route, "tier": 1, "llm_calls": 2, "equivalent_cost_usd": 0.001,
            "node_done_ms": {"Tutor": total - 1}}


def test_summarize_uses_only_uncached_successful_turns_for_latency():
    recs = {"pipeline_v1": [_rec("a", 100, 200), _rec("b", 300, 400, cache_hits=1), _rec("c", 1, 1, error="X: y")]}
    s = btl.summarize(recs)["pipeline_v1"]
    assert (s["n"], s["n_errors"], s["n_uncached"], s["n_cached_excluded"]) == (3, 1, 1, 1)
    assert s["ttft_ms"] == {"n": 1, "mean": 100.0, "p50": 100.0, "p95": 100.0}
    assert s["llm_calls_mean"] == 2 and s["equivalent_cost_usd_total"] == pytest.approx(0.002)
    assert "note" not in s


def test_a_fully_cached_run_reports_no_latency():
    s = btl.summarize({"pipeline_v2": [_rec("a", 100, 200, cache_hits=3)]})["pipeline_v2"]
    assert s["ttft_ms"]["n"] == 0 and s["ttft_ms"]["p50"] is None and "no uncached turns" in s["note"]
    assert btl.compare({"pipeline_v1": [_rec("a", 1, 2)], "pipeline_v2": [_rec("a", 1, 2, cache_hits=1)]},
                       seed=42, B=100) == {"direction": "pipeline_v2 - pipeline_v1",
                                           "ttft_ms": {"n_pairs": 0}, "total_ms": {"n_pairs": 0}}


def test_compare_pairs_uncached_items_by_qid():
    v1 = [_rec(q, 1000 + i, 3000 + i) for i, q in enumerate("abcdef")] + [_rec("g", 5, 5, cache_hits=1)]
    v2 = [_rec(q, 300 + i, 2000 + 2 * i) for i, q in enumerate("fedcba")] + [_rec("g", 1, 1)]
    out = btl.compare({"pipeline_v1": v1, "pipeline_v2": v2}, seed=42, B=500)
    assert out["ttft_ms"]["n_pairs"] == 6 and out["total_ms"]["n_pairs"] == 6
    assert out["ttft_ms"]["bootstrap"]["mean"]["diff"] < 0 and out["ttft_ms"]["bootstrap"]["direction"] == "B - A"
    assert btl.compare({"pipeline_v1": v1}, seed=42) is None


# --------------------------------------------------------------------------- #
# main() with fakes
# --------------------------------------------------------------------------- #

@pytest.fixture
def fake_env(monkeypatch, tmp_path):
    import baseline_v1.api as v1
    import src.agents.tools as tools
    import src.agents.workflow as workflow
    import src.retrieval.search as search

    db = FakeDB()
    state = SimpleNamespace(db=db, v1_inputs=[], v2_inputs=[], fail_v2=False)

    class V1:
        def stream(self, s, stream_mode=None):
            state.v1_inputs.append(s["student_id"])
            yield {"Router": {"route": "retrieve"}}
            yield {"Tutor": {"final_response": "v1 answer"}}

    class V2:
        async def astream(self, s, config=None, stream_mode=None):
            state.v2_inputs.append(s["student_id"])
            if state.fail_v2:
                raise TimeoutError("llm timeout")
            for _, mode, chunk in V2_SCRIPT:
                yield mode, chunk

    monkeypatch.setattr(btl, "load_dotenv", lambda *a, **k: None)
    monkeypatch.setenv("GRAPHMASAL_ROUTER_POLICY", "llm_v1")
    monkeypatch.setattr(v1, "build_graph", lambda: V1())
    monkeypatch.setattr(workflow, "build_graph", lambda: V2())
    monkeypatch.setattr(tools, "get_connection", lambda: SimpleNamespace(driver=FakeDriver(db)))
    monkeypatch.setattr(search, "_get_sentence_transformer", lambda name: None)
    state.argv = ["--smoke-test", "--seed", "42", "--router-policy", "llm_v1", "--artifacts-root",
                  str(tmp_path / "artifacts"), "--cache-root", str(tmp_path / "cache"), "--bootstrap-b", "200"]
    state.root = tmp_path / "artifacts"
    return state


def _samples(root):
    (run_dir,) = list(root.iterdir())
    return run_dir, [json.loads(line) for line in (run_dir / "samples.jsonl").read_text(encoding="utf-8").splitlines()]


def test_main_runs_interleaved_turns_and_removes_the_students(fake_env):
    assert btl.main(fake_env.argv) == 0
    run_dir, samples = _samples(fake_env.root)
    assert len(samples) == 20 and {s["arm"] for s in samples} == set(btl.ARMS)
    assert [s["arm"] for s in samples[:4]] == ["pipeline_v1", "pipeline_v2", "pipeline_v2", "pipeline_v1"]
    assert all(s["student_id"].startswith(btl.STUDENT_PREFIX) for s in samples)
    assert set(fake_env.v1_inputs) == {samples[0]["student_id"]} != set(fake_env.v2_inputs)
    assert fake_env.db.students == set()                                         # created, then deleted
    summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["metrics"]["cleanup_leftovers"] == {"students": 0, "memories": 0}
    assert summary["metrics"]["arms"]["pipeline_v2"]["tiers"] == {"1": 10}
    assert summary["notes"] == "smoke test: not a benchmark result"
    config = json.loads((run_dir / "config.json").read_text(encoding="utf-8"))
    assert config["split"]["name"] == "val" and len(config["sample_qids"]) == 10


def test_main_cleans_up_even_when_turns_fail(fake_env):
    fake_env.fail_v2 = True
    assert btl.main(fake_env.argv) == 1
    _, samples = _samples(fake_env.root)
    errors = [s["error"] for s in samples if s["arm"] == "pipeline_v2"]
    assert len(errors) == 10 and all(e == "RuntimeError: TimeoutError: llm timeout" for e in errors)
    assert fake_env.db.students == set()


def test_main_refuses_an_unreachable_neo4j_before_any_write(fake_env, monkeypatch):
    import src.agents.tools as tools

    monkeypatch.setattr(tools, "get_connection", lambda: SimpleNamespace(driver=None))
    assert btl.main(fake_env.argv) == 2
    assert not fake_env.root.exists() and fake_env.v1_inputs == fake_env.v2_inputs == []


def test_main_refuses_an_uncalibrated_hybrid_router(fake_env, monkeypatch):
    import src.agents.router_v2 as r2
    from phase4_helpers import synthetic_model

    monkeypatch.setattr(r2, "load_tier1_model", lambda: synthetic_model(tau=None, calibrated=False))
    argv = [a if a != "llm_v1" else "hybrid_v2" for a in fake_env.argv]
    with pytest.raises(r2.RouterUncalibratedError):
        btl.main(argv)
    assert fake_env.db.students == set() and not fake_env.root.exists()


# --------------------------------------------------------------------------- #
# Audit fix #1: --split test (complete, clean tree, its own one-shot lock)
# --------------------------------------------------------------------------- #

@pytest.fixture
def test_split_env(fake_env, monkeypatch, tmp_path):
    import dataclasses

    real_cfg = btl.make_run_config
    fake_env.dirty = False
    monkeypatch.setattr(btl, "make_run_config",
                        lambda *a, **k: dataclasses.replace(real_cfg(*a, **k), git_dirty=fake_env.dirty))
    fake_env.locks = tmp_path / "locks"
    base = [a for a in fake_env.argv if a != "--smoke-test"]
    fake_env.test_argv = lambda *extra: [*base, "--split", "test", "--locks-dir", str(fake_env.locks), *extra]
    return fake_env


def _nothing_ran(env):
    return (not env.root.exists() and env.v1_inputs == env.v2_inputs == [] and env.db.students == set()
            and not env.locks.exists())


def test_default_split_is_val():
    assert btl.parse_args([]).split == "val"


@pytest.mark.parametrize("extra, reason", [
    (["--smoke-test"], "runs on val only"),
    (["--max-samples", "5"], "--max-samples is not allowed"),
    (["--arms", "pipeline_v2"], "both arms"),
])
def test_a_partial_test_measurement_is_refused(test_split_env, capsys, extra, reason):
    assert btl.main(test_split_env.test_argv(*extra)) == 2
    assert reason in capsys.readouterr().err and _nothing_ran(test_split_env)


def test_a_dirty_tree_is_refused_before_any_student_is_created(test_split_env, capsys):
    test_split_env.dirty = True
    assert btl.main(test_split_env.test_argv()) == 2
    assert "clean git tree" in capsys.readouterr().err and _nothing_ran(test_split_env)


def test_the_test_measurement_runs_every_test_item_once_under_its_own_lock(test_split_env):
    from eval.bench_rag import lock_path
    from eval.router_splits import load_router_split, router_items

    split = load_router_split(42)
    assert btl.main(test_split_env.test_argv()) == 0
    run_dir, samples = _samples(test_split_env.root)
    config = json.loads((run_dir / "config.json").read_text(encoding="utf-8"))
    test_qids = [it.qid for it in router_items(split, "test")]
    assert config["split"]["name"] == "test" and config["sample_qids"] == test_qids and len(test_qids) == 140
    assert len(samples) == 280 and test_split_env.db.students == set()
    assert lock_path(split["_sha256"], test_split_env.locks, btl.LOCK_SCOPE).exists()
    assert not lock_path(split["_sha256"], test_split_env.locks).exists()       # the router-accuracy lock is untouched
    with pytest.raises(RuntimeError, match="already used"):
        btl.main(test_split_env.test_argv())
