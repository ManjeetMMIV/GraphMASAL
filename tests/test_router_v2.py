"""Hybrid router (src.agents.router_v2) and the router policy switch: offline, stubbed LLM."""
from __future__ import annotations

import ast
import copy
import hashlib
import json
import math
from types import SimpleNamespace

import numpy as np
import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from phase4_helpers import REPO_ROOT, FakeLLM, synthetic_artifact, synthetic_model, zero_encoder
from src.agents import router_agent as v1r
from src.agents import router_v2 as r2

GOOD = '{"route": "retrieve", "reason": "concept question", "confidence": 0.95}'


@pytest.fixture
def env(monkeypatch):
    """Stubbed memory recall and LLM; ``recalls`` counts memory reads."""
    box = SimpleNamespace(llm=FakeLLM([]), recalls=[])

    def recall(args):
        box.recalls.append(args)
        return "No relevant long-term memory found."

    monkeypatch.setattr(v1r, "recall_memory_tool", SimpleNamespace(invoke=recall))
    monkeypatch.setattr(v1r, "get_chat_model", lambda **kw: box.llm)

    def set_llm(responses):
        box.llm = FakeLLM(responses)
        return box.llm

    box.set_llm = set_llm
    return box


def route(text, *, p=0.9, tau=0.8, history=None, **kw):
    return r2.hybrid_route(text, "stu", history or [], model=kw.pop("model", None) or synthetic_model(p=p, tau=tau),
                           encode=zero_encoder, **kw)


# --------------------------------------------------------------------------- #
# Tier-1 rules
# --------------------------------------------------------------------------- #

def test_continuation_signals_are_exactly_v1s_tutor_start_signals():
    src = (REPO_ROOT / "baseline_v1" / "agents" / "tutor_agent.py").read_text(encoding="utf-8")
    node = next(n for n in ast.walk(ast.parse(src))
                if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", None) == "START_SIGNALS")
    assert r2.CONTINUATION_SIGNALS == frozenset(ast.literal_eval(node.value))
    import src.agents.tutor_agent as tutor
    assert tutor.CONTINUATION_SIGNALS is r2.CONTINUATION_SIGNALS


DEFINITION_CASES = ["What is paging?", "what are B+ trees", "Define entanglement", "What is my grade?",
                    "What is a segmentation fault error?", "What is the difference between TCP and UDP in detail now",
                    "Explain paging", "  WHAT IS DMA  ", "What is me", "define code smell"]


@pytest.mark.parametrize("text", DEFINITION_CASES)
def test_definition_shortcut_matches_frozen_v1(monkeypatch, env, text):
    import baseline_v1.agents.router_agent as frozen

    monkeypatch.setattr(frozen, "recall_memory_tool", SimpleNamespace(invoke=lambda a: ""))
    monkeypatch.setattr(frozen, "get_chat_model", lambda **kw: FakeLLM([GOOD]))
    v1_short = frozen.router_node({"student_id": "s", "user_input": text, "chat_history": []})["route_reason"] \
        == v1r.DEFINITION_SHORTCUT_REASON
    assert v1r.is_pure_definition(text.strip().lower()) == v1_short
    assert (r2.tier1_rule(text) == "definition_shortcut") == v1_short


@pytest.mark.parametrize("text, rule", [("next", "continuation"), ("  Let's start ", "continuation"),
                                         ("What is paging?", "definition_shortcut"), ("next please", None)])
def test_rules_route_to_retrieve_without_the_classifier_or_the_llm(env, text, rule):
    def no_encoder(texts):
        raise AssertionError("the classifier must not run when a rule decides")

    out = r2.hybrid_route(text, "stu", [], model=synthetic_model(p=0.99, tau=0.5), encode=no_encoder) if rule \
        else None
    if rule is None:
        assert r2.tier1_rule(text) is None
        return
    assert out["route"] == "retrieve" and out["route_meta"]["rule"] == rule
    assert out["route_meta"]["decided_by"] == "rule" and env.recalls == [] and env.llm.calls == []


def test_lexical_features():
    f = dict(zip(r2.LEXICAL_FEATURES, r2.lexical_features("Why did I get my exam answer wrong?")))
    assert f == {"has_question_mark": 1, "leading_question_or_imperative": 1, "first_person": 1,
                 "diagnosis_cue": 1, "retrieve_cue": 0, "declarative": 0}
    f = dict(zip(r2.LEXICAL_FEATURES, r2.lexical_features("Paging suffers from external fragmentation.")))
    assert f == {"has_question_mark": 0, "leading_question_or_imperative": 0, "first_person": 0,
                 "diagnosis_cue": 0, "retrieve_cue": 0, "declarative": 1}
    assert r2.build_features(["a", "b"], np.zeros((2, 384))).shape == (2, r2.N_FEATURES)
    with pytest.raises(ValueError):
        r2.build_features(["a"], np.zeros((1, 10)))


# --------------------------------------------------------------------------- #
# Tier logic
# --------------------------------------------------------------------------- #

def test_confident_tier1_decides_without_memory_or_llm(env):
    out = route("My paging code keeps crashing", p=0.9, tau=0.8)
    meta = out["route_meta"]
    assert out["route"] == "diagnose"
    assert (meta["tier"], meta["decided_by"], meta["fallback_reason"]) == (1, "tier1", None)
    assert meta["p_diagnose"] == pytest.approx(0.9) and meta["confidence"] == pytest.approx(0.9)
    assert meta["tau"] == 0.8 and meta["llm_calls"] == 0 and meta["tier1_ms"] >= 0
    assert env.recalls == [] and env.llm.calls == []


def test_low_confidence_goes_to_tier2_with_memory_and_v1s_prompt(env):
    llm = env.set_llm([GOOD])
    out = route("How do page tables work in my lab?", p=0.6, tau=0.8)
    meta = out["route_meta"]
    assert out["route"] == "retrieve" and out["route_reason"] == "concept question"
    assert (meta["tier"], meta["decided_by"], meta["fallback_reason"]) == (2, "tier2", "below_tau")
    assert meta["llm_confidence"] == 0.95 and meta["p_diagnose"] == pytest.approx(0.6)
    assert len(env.recalls) == 1 and len(llm.calls) == 1
    want = v1r.build_v1_messages("How do page tables work in my lab?", "stu", [], "No relevant long-term memory found.")
    assert [(type(m), m.content) for m in llm.calls[0]] == [(type(m), m.content) for m in want]


def test_short_multi_turn_messages_always_use_tier2(env):
    history = [{"role": "user", "content": "explain paging"}, {"role": "assistant", "content": "Paging is..."}]
    env.set_llm([GOOD])
    out = route("why though?", p=0.99, tau=0.5, history=history)
    assert out["route_meta"]["fallback_reason"] == "short_multi_turn" and out["route_meta"]["tier"] == 2
    out = route("why though?", p=0.99, tau=0.5)                                  # no history: Tier 1 decides
    assert out["route_meta"]["decided_by"] == "tier1"
    out = route("ok", p=0.99, tau=0.5, history=history)                           # continuation rule first
    assert out["route_meta"]["rule"] == "continuation"


def test_tier1_disabled_by_calibration_sends_every_non_rule_message_to_tier2(env):
    env.set_llm([GOOD])
    out = route("My code fails", model=synthetic_model(p=0.999, tau=None))
    assert out["route_meta"]["fallback_reason"] == "tier1_disabled" and out["route_meta"]["decided_by"] == "tier2"
    assert route("What is paging?", model=synthetic_model(p=0.999, tau=None))["route_meta"]["rule"] \
        == "definition_shortcut"


def test_tier1_only_ablation_never_calls_the_llm_and_runs_uncalibrated(env):
    model = synthetic_model(p=0.55, calibrated=False)
    out = r2.hybrid_route("my code fails", "stu", [], model=model, encode=zero_encoder, tier1_only=True)
    assert out["route"] == "diagnose" and out["route_meta"]["decided_by"] == "tier1"
    assert out["route_meta"]["policy"] == "hybrid_v2_tier1_only" and env.llm.calls == []


def test_ties_go_to_diagnose():
    out = route("my code fails", p=0.5, tau=0.5)
    assert out["route"] == "diagnose"


def test_route_meta_has_the_same_keys_on_every_path(env):
    keys = set(v1r.new_route_meta("x"))
    env.set_llm([GOOD, "bad", GOOD])
    metas = [route("next")["route_meta"], route("my code", p=0.95)["route_meta"],
             route("my code", p=0.6)["route_meta"], route("my code", p=0.6)["route_meta"],
             v1r.llm_v1_route("my code fails", "stu", [])["route_meta"]]
    assert all(set(m) == keys for m in metas)
    json.dumps(metas, allow_nan=False)                                            # SSE-safe


# --------------------------------------------------------------------------- #
# Artifact validation and loading
# --------------------------------------------------------------------------- #

def _corrupt(path, value):
    def f(d):
        target = d
        for k in path[:-1]:
            target = target[k]
        target[path[-1]] = value
        return d
    return f


@pytest.mark.parametrize("mutate", [
    _corrupt(["kind"], "other"),
    _corrupt(["schema_version"], 2),
    _corrupt(["feature_spec"], "minilm384"),
    _corrupt(["embedding", "model"], "all-mpnet-base-v2"),
    _corrupt(["embedding", "dim"], 768),
    _corrupt(["embedding", "normalize"], False),
    _corrupt(["lexical_features"], list(reversed(r2.LEXICAL_FEATURES))),
    _corrupt(["positive_label"], "retrieve"),
    _corrupt(["coef"], [0.0] * 384),
    _corrupt(["coef"], [float("nan")] * r2.N_FEATURES),
    _corrupt(["scaler", "scale"], [0.0] * r2.N_FEATURES),
    _corrupt(["scaler", "mean"], None),
    _corrupt(["intercept"], float("inf")),
    _corrupt(["intercept"], True),
    _corrupt(["C"], 0),
    _corrupt(["training", "run_id"], ""),
    _corrupt(["calibration", "rule"], "max_accuracy"),
    _corrupt(["calibration", "tau"], 0.3),
    _corrupt(["calibration", "tau"], 1.5),
    _corrupt(["calibration", "tau"], True),
    _corrupt(["calibration", "tau"], "0.9"),
    _corrupt(["calibration", "val_run_id"], ""),
    _corrupt(["calibration"], "yes"),
])
def test_artifact_validation_rejects_mismatches(mutate):
    with pytest.raises(r2.RouterArtifactError):
        r2.validate_artifact(mutate(copy.deepcopy(synthetic_artifact())))


def test_valid_artifacts_load(tmp_path):
    for art in (synthetic_artifact(), synthetic_artifact(tau=None), synthetic_artifact(calibrated=False)):
        r2.validate_artifact(art)
    p = tmp_path / "a.json"
    p.write_text(json.dumps(synthetic_artifact(p=0.8, tau=0.75)), encoding="utf-8")
    r2.clear_model_cache()
    m = r2.load_tier1_model(p)
    assert m.tau == 0.75 and m.calibrated and r2.load_tier1_model(p) is m and len(m.meta["artifact_sha256"]) == 64


def test_artifact_hash_ignores_checkout_line_endings(tmp_path):
    text = json.dumps(synthetic_artifact(), indent=2)
    hashes = []
    for name, nl in (("lf.json", b"\n"), ("crlf.json", b"\r\n")):
        p = tmp_path / name
        p.write_bytes(text.encode("utf-8").replace(b"\n", nl))
        r2.clear_model_cache()
        hashes.append(r2.load_tier1_model(p).meta["artifact_sha256"])
    assert hashes[0] == hashes[1] == hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_a_missing_or_corrupt_artifact_fails_loud(tmp_path, env):
    r2.clear_model_cache()
    with pytest.raises(r2.RouterArtifactError, match="llm_v1"):
        r2.load_tier1_model(tmp_path / "missing.json")
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(r2.RouterArtifactError, match="not valid JSON"):
        r2.load_tier1_model(bad)


def test_an_uncalibrated_artifact_raises_on_the_first_routing_call(env):
    with pytest.raises(r2.RouterUncalibratedError, match="llm_v1"):
        route("next", model=synthetic_model(calibrated=False))                   # even a rule message
    assert env.llm.calls == []


def test_the_committed_artifact_matches_the_committed_split():
    from eval.router_splits import load_router_split

    if not r2.ARTIFACT_PATH.exists():
        pytest.skip("Tier-1 artifact not trained yet")
    r2.clear_model_cache()
    model = r2.load_tier1_model()
    split = load_router_split(42)
    assert model.meta["training"]["split_sha256"] == split["_sha256"]
    assert model.meta["training"]["n_train"] == sum(len(e["train"]) for e in split["domains"].values())


# --------------------------------------------------------------------------- #
# Inference parity and the shared encoder
# --------------------------------------------------------------------------- #

def test_numpy_inference_matches_scikit_learn():
    from eval.train_router_tier1 import artifact_from_pipeline, make_pipeline

    rng = np.random.default_rng(0)
    X = rng.normal(size=(60, r2.N_FEATURES))
    X[:, 384:] = rng.integers(0, 2, size=(60, 6))
    X[:, 390 - 1] = 1.0                                                          # a constant column (scale 1)
    y = (X[:, 0] + 0.5 * X[:, 385] + rng.normal(scale=0.3, size=60) > 0).astype(int)
    pipe = make_pipeline(1.0, 42).fit(X, y)
    art = artifact_from_pipeline(pipe, C=1.0, cv={}, training={"split_sha256": "x", "run_id": "r", "n_train": 60})
    model = r2.validate_artifact(json.loads(json.dumps(art)))
    assert np.max(np.abs(model.p_diagnose(X) - pipe.predict_proba(X)[:, 1])) < 1e-12


def test_default_encoder_uses_the_shared_model_under_its_lock(monkeypatch):
    import src.retrieval.search as search

    seen = []

    class Model:
        def encode(self, texts, normalize_embeddings=False):
            seen.append((list(texts), normalize_embeddings, search.ENCODE_LOCK.locked()))
            return np.ones((len(texts), 384))

    monkeypatch.setattr(search, "_get_sentence_transformer", lambda name: Model())
    out = r2.default_encoder()(["a", "b"])
    assert out.shape == (2, 384) and seen == [(["a", "b"], True, True)]


# --------------------------------------------------------------------------- #
# Policy switch and the router node
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("raw, want", [(None, "hybrid_v2"), ("", "hybrid_v2"), ("llm_v1", "llm_v1"),
                                        (" LLM_V1 ", "llm_v1"), ("hybrid_v2", "hybrid_v2")])
def test_policy_flag(monkeypatch, raw, want):
    if raw is None:
        monkeypatch.delenv(r2.ROUTER_POLICY_ENV, raising=False)
    else:
        monkeypatch.setenv(r2.ROUTER_POLICY_ENV, raw)
    assert r2.router_policy() == want


def test_unknown_policy_raises(monkeypatch):
    monkeypatch.setenv(r2.ROUTER_POLICY_ENV, "llm_v2")
    with pytest.raises(r2.RouterConfigError):
        r2.router_policy()
    with pytest.raises(r2.RouterConfigError):
        r2.route_message("x", "stu", [], policy="fastest")


def test_router_node_dispatches_on_the_policy_and_never_writes_memory(monkeypatch, env):
    monkeypatch.setenv(r2.ROUTER_POLICY_ENV, "llm_v1")
    env.set_llm([GOOD])
    out = v1r.router_node({"student_id": "stu", "user_input": "my code fails", "chat_history": []})
    assert set(out) == {"route", "route_reason", "route_meta"} and out["route_meta"]["policy"] == "llm_v1"

    monkeypatch.setenv(r2.ROUTER_POLICY_ENV, "hybrid_v2")
    monkeypatch.setattr(r2, "load_tier1_model", lambda *a, **k: synthetic_model(p=0.9, tau=0.8))
    monkeypatch.setattr(r2, "default_encoder", lambda: zero_encoder)
    out = v1r.router_node({"student_id": "stu", "user_input": "my code fails", "chat_history": []})
    assert out["route_meta"]["policy"] == "hybrid_v2" and "long_term_memory" not in out


def test_llm_v1_policy_matches_frozen_v1_prompts_and_decisions(monkeypatch, env):
    import baseline_v1.agents.router_agent as frozen

    history = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]
    frozen_llm = FakeLLM(['{"route": "diagnose", "reason": "own bug", "confidence": 0.55}'])
    monkeypatch.setattr(frozen, "recall_memory_tool", SimpleNamespace(invoke=lambda a: "No relevant long-term memory found."))
    monkeypatch.setattr(frozen, "get_chat_model", lambda **kw: frozen_llm)
    text = "I'm stuck: my mutex code deadlocks"
    v1 = frozen.router_node({"student_id": "stu", "user_input": text, "chat_history": history})
    llm = env.set_llm(['{"route": "diagnose", "reason": "own bug", "confidence": 0.55}'])
    out = v1r.llm_v1_route(text, "stu", history)
    assert (out["route"], out["route_reason"]) == (v1["route"], v1["route_reason"])
    assert [(type(m), m.content) for m in llm.calls[0]] == [(type(m), m.content) for m in frozen_llm.calls[0]]
    assert isinstance(llm.calls[0][0], SystemMessage) and isinstance(llm.calls[0][-1], HumanMessage)


def test_v1_parse_records_every_problem_without_changing_the_decision():
    cases = {
        '{"route": "diagnose", "reason": "r", "confidence": 0.8}': ("diagnose", 0.8, None),
        '{"route": "Explain", "reason": "r", "confidence": 0.8}': ("retrieve", 0.8, "invalid route"),
        '{"route": "diagnose", "reason": "r"}': ("diagnose", 0.5, "missing confidence"),
        '{"route": "diagnose", "reason": "r", "confidence": "0.8"}': ("diagnose", 0.8, "not a JSON number"),
        '{"route": "diagnose", "reason": "r", "confidence": 7}': ("diagnose", 7.0, "outside [0, 1]"),
        "ROUTE: diagnose": ("diagnose", 0.5, "unparseable"),
        "": ("retrieve", 0.5, "unparseable"),
    }
    for raw, (route_, conf, err) in cases.items():
        r, _, c, e = v1r.parse_v1_lenient(raw)
        assert (r, c) == (route_, conf), raw
        assert (e is None) if err is None else (err in e), raw
    r, _, c, e = v1r.parse_v1_lenient('{"route": "diagnose", "reason": "r", "confidence": NaN}')
    assert r == "diagnose" and math.isnan(c) and "non-finite" in e
