"""
Tests for the simulated-student mastery benchmark: eval/mastery_sim.py (simulator),
eval/bench_mastery_sim.py (CLI, artifacts, fail-loud abort) and eval/plot_mastery_sim.py (figure).
"""
from __future__ import annotations

import csv
import dataclasses
import json
import math
import os
import subprocess
import sys

import numpy as np
import pytest

import eval.mastery_sim as ms
from eval import bench_mastery_sim as bench
from eval import plot_mastery_sim as plot
from eval.config import REPO_ROOT

U = {name: i for i, name in enumerate(ms.U_COLUMNS)}
VOLATILE = ("ts", "latency_ms")


def _student(rows: list[dict[str, float]], archetype: str = "careless_slipper") -> ms.Student:
    """A student with hand-written draws. Unspecified columns default to 0.99: no review, no
    learning, a wrong answer unless the concept is known, and (with p_flag = 1) a flagged wrong
    answer at the most severe level of its cause."""
    u = np.full((len(rows), len(ms.U_COLUMNS)), 0.99)
    for t, row in enumerate(rows):
        for col, value in row.items():
            u[t, U[col]] = value
    u.setflags(write=False)
    return ms.Student(f"{archetype}-hand", archetype, 0, 0, u)


def _load_rows(run_dir):
    with open(run_dir / "samples.jsonl", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh]


def _stable(rows):
    return [{k: v for k, v in r.items() if k not in VOLATILE} for r in rows]


def _read(path):
    return path.read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# Simulator
# --------------------------------------------------------------------------- #

def test_student_seeds_are_deterministic_and_distinct():
    a = ms.make_student(42, "careless_slipper", 3, 20)
    b = ms.make_student(42, "careless_slipper", 3, 20)
    assert a.seed == b.seed and np.array_equal(a.uniforms, b.uniforms)
    others = [ms.make_student(43, "careless_slipper", 3, 20), ms.make_student(42, "careless_slipper", 4, 20),
              ms.make_student(42, "lucky_guesser", 3, 20)]
    assert len({a.seed, *(o.seed for o in others)}) == 4
    assert not a.uniforms.flags.writeable


def test_roster_is_round_robin_and_prefix_stable():
    full = ms.roster(500, 42, 20)
    counts = {a: sum(s.archetype == a for s in full) for a in ms.ARCHETYPE_ORDER}
    assert counts == dict.fromkeys(ms.ARCHETYPE_ORDER, 125)
    smoke = ms.roster(10, 42, 20)
    assert [s.student_id for s in smoke] == [s.student_id for s in full[:10]]
    assert [s.archetype for s in smoke].count("careless_slipper") == 3


def test_every_arm_shares_start_state_and_draws_and_keeps_invariants():
    for student in ms.roster(60, 7, 20):
        before = student.uniforms.copy()
        results = {arm: ms.simulate(student, arm) for arm in ms.ARMS}
        assert np.array_equal(student.uniforms, before)            # draws are read-only and shared
        first = results["hard_reset_v1"]
        for arm, r in results.items():
            assert r["input"]["initial_latent"] == first["input"]["initial_latent"]
            # Turn 1 has no scores in any arm, so every arm teaches c0 with the same draws.
            assert (r["turn_log"]["action"][0], r["turn_log"]["concept"][0]) == ("teach", "c0")
            assert r["turn_log"]["learned"][0] == first["turn_log"]["learned"][0]
            assert r["turn_log"]["correct"][0] == first["turn_log"]["correct"][0]
            prev = r["input"]["initial_latent"]
            for latent, scores in zip(r["turn_log"]["latent"], r["turn_log"]["scores"]):
                assert all(b >= a for a, b in zip(prev, latent))                       # no forgetting
                assert all(latent[j - 1] or not latent[j] for j in range(1, len(latent)))  # gating
                if arm == "hard_reset_v1":
                    assert set(scores) <= {0.0, 1.0}
                else:
                    assert all(s == 0.0 or 0.01 <= s <= 0.99 for s in scores)         # 0.0 = never observed
                prev = latent
            assert 0.0 <= r["rmse"] <= 1.0 and math.isfinite(r["rmse"])


def test_hand_built_false_reset_is_counted_and_retaught():
    # Careless slipper knows c0-c2. t1 correct on c0; t2 review c0 and slip (flagged minor);
    # t3 re-teach c0 (correct); t4 teach c1 (correct).
    s = _student([{"response": 0.5},
                  {"review": 0.1, "pick": 0.0, "response": 0.9, "flag": 0.0, "severity": 0.0},
                  {"response": 0.5},
                  {"response": 0.5}])
    v1 = ms.simulate(s, "hard_reset_v1")
    assert v1["turn_log"]["action"] == ["teach", "review", "teach", "teach"]
    assert v1["turn_log"]["concept"] == ["c0", "c0", "c0", "c1"]
    assert v1["turn_log"]["severity"] == [None, "minor", None, None]
    assert v1["turn_log"]["scores"] == [[1.0, 0, 0, 0], [0.0, 0, 0, 0], [1.0, 0, 0, 0], [1.0, 1.0, 0, 0]]
    assert v1["false_resets"] == 1
    assert v1["unnecessary_reteach_turns"] == 1                 # t3
    assert v1["teach_turns_while_known"] == 3                   # t1, t3, t4
    assert v1["premature_certification_turns"] == 0
    assert v1["turns_to_target"] is None and v1["turns_to_target_restricted"] == 5
    # squared errors per turn vs latent (1,1,1,0): 2, 3, 2, 1 -> sqrt(8 / 16)
    assert v1["rmse"] == pytest.approx(math.sqrt(0.5))

    v2 = ms.simulate(s, "bkt_severity_v2")
    assert v2["turn_log"]["scores"][0][0] == pytest.approx(0.6927, abs=1e-4)   # from p_init 0.3
    assert v2["turn_log"]["action"][1] == "teach"               # 0.69 < 0.8: nothing to review yet
    assert v2["false_resets"] == 0 and v2["unnecessary_reteach_turns"] == 0


def test_a_correct_reset_is_not_counted_as_a_false_one():
    # Lucky guesser: t1 guesses c0 right (v1 certifies it while unknown); t2 review c0, wrong ->
    # 0.0 (a correct reset); t3 teach c0, learns it, slips (score stays 0); t4 teach c0 again.
    s = _student([{"learn": 0.99, "response": 0.1},
                  {"review": 0.1, "pick": 0.0, "response": 0.9, "flag": 0.0, "severity": 0.5},
                  {"learn": 0.0, "response": 0.99, "flag": 0.0, "severity": 0.0},
                  {"response": 0.5}], archetype="lucky_guesser")
    v1 = ms.simulate(s, "hard_reset_v1")
    assert v1["turn_log"]["cause"] == [None, "unlearned", "slip", None]
    assert v1["turn_log"]["learned"] == [False, False, True, False]
    assert v1["premature_certification_turns"] == 1             # c0 at 1.0 after t1 while unknown
    assert v1["false_resets"] == 0                              # t2 reset an unknown concept
    assert v1["teach_turns_while_known"] == 1                   # t4
    assert v1["unnecessary_reteach_turns"] == 0                 # ...but not after a false reset


def test_propagation_is_logged_for_v2_only():
    # Fast learner: learn c0 and c1 with two correct checks each, then a severe misconception on c0.
    rows = [{"learn": 0.0, "response": 0.5}, {"response": 0.5}, {"learn": 0.0, "response": 0.5},
            {"response": 0.5}, {"review": 0.0, "pick": 0.0, "response": 0.99, "flag": 0.0, "severity": 0.99}]
    s = _student(rows, archetype="fast_learner")
    v2 = ms.simulate(s, "bkt_severity_v2")
    assert v2["turn_log"]["action"][4] == "review" and v2["turn_log"]["severity"][4] == "severe"
    ((cid, depth, before, after),) = v2["turn_log"]["propagated"][4]
    assert (cid, depth) == ("c1", 1) and before - after == pytest.approx(0.15)   # capped drop
    for arm in ("hard_reset_v1", "bkt_v2_noprop", "bkt_plain"):
        assert all(p == [] for p in ms.simulate(s, arm)["turn_log"]["propagated"])


def test_simulate_rejects_invalid_settings():
    s = ms.make_student(42, "fast_learner", 0, 5)
    with pytest.raises(ValueError, match="unknown arm"):
        ms.simulate(s, "bkt_magic")
    with pytest.raises(ValueError, match="severity channel"):
        ms.simulate(s, "bkt_severity_v2", channel="loud")
    for bad in (-0.1, 1.5, float("nan"), True):
        with pytest.raises(ValueError, match="p_flag"):
            ms.simulate(s, "bkt_severity_v2", p_flag=bad)
    with pytest.raises(ValueError):
        ms.roster(0, 42, 20)


def test_arm_parameters_are_the_documented_ablations():
    assert ms.make_tracker("bkt_severity_v2").params == ms.BKTParams()
    noprop = ms.make_tracker("bkt_v2_noprop").params
    assert noprop.propagation_max_depth == 0 and noprop.weight_severe == 2.0
    plain = ms.make_tracker("bkt_plain").params
    assert (plain.weight_minor, plain.weight_moderate, plain.weight_severe, plain.propagation_max_depth) == (1, 1, 1, 0)
    assert ms.make_tracker("hard_reset_v1").params is None


# --------------------------------------------------------------------------- #
# Bench
# --------------------------------------------------------------------------- #

@pytest.fixture(scope="module")
def smoke_run(tmp_path_factory):
    root = tmp_path_factory.mktemp("mastery_sim_artifacts")
    rc = bench.main(["--smoke-test", "--seed", "42", "--artifacts-root", str(root), "--run-id", "smoke-a",
                     "--progress-every", "0"])
    assert rc == 0
    return root / "smoke-a"


def test_smoke_run_writes_complete_artifacts(smoke_run):
    rows = _load_rows(smoke_run)
    assert len(rows) == 40
    assert {r["arm"] for r in rows} == set(ms.ARMS)
    per_arm = {a: sum(r["arm"] == "bkt_severity_v2" and r["archetype"] == a for r in rows) for a in ms.ARCHETYPE_ORDER}
    assert per_arm == {"fast_learner": 3, "careless_slipper": 3, "lucky_guesser": 2, "persistent_misconception": 2}
    for r in rows:
        assert r["error"] is None and r["latency_ms"] is not None and r["tokens"]["total"] == 0
        assert len(r["turn_log"]["scores"]) == 20 and len(r["turn_log"]["latent"]) == 20
        assert set(bench.PRIMARY_METRICS) <= set(r) and set(r["scores"]) == set(bench.PRIMARY_METRICS)

    config = json.loads(_read(smoke_run / "config.json"))
    assert config["run"]["smoke_test"] is True and config["run"]["seed"] == 42
    assert config["simulator"]["sim_version"] == ms.SIM_VERSION
    assert config["simulator"]["severity_channel"]["name"] == "informative"
    assert config["arms"]["bkt_severity_v2"]["params"]["p_init"] == 0.3
    assert config["arms"]["hard_reset_v1"]["params"] is None

    summary = json.loads(_read(smoke_run / "summary.json"))
    assert summary["n_samples"] == 40 and summary["n_errors"] == 0
    assert summary["notes"] == "smoke test: not a benchmark result"
    assert summary["metrics"]["invariants"] == {"student_turns_checked": 800, "violations": 0}

    with open(smoke_run / "mastery_sim_paired.csv", encoding="utf-8") as fh:
        paired = list(csv.DictReader(fh))
    assert len(paired) == len(bench.COMPARISONS) * 4 * len(bench.PRIMARY_METRICS)   # pairs x archetypes x metrics
    assert {(p["primary"], p["vs"]) for p in paired} == set(bench.COMPARISONS)
    assert ("bkt_v2_noprop", "bkt_plain") in bench.COMPARISONS                      # severity weighting alone
    assert config["paired_comparisons"] == [list(c) for c in bench.COMPARISONS]
    with open(smoke_run / "mastery_sim_agg.csv", encoding="utf-8") as fh:
        agg = list(csv.DictReader(fh))
    assert len(agg) == 5 * 4 * len(bench.AGG_METRICS)            # (4 archetypes + all) x 4 arms x metrics
    with open(smoke_run / "mastery_sim_reach.csv", encoding="utf-8") as fh:
        assert len(list(csv.DictReader(fh))) == 5 * 4 * 2


def test_aggregates_match_the_rows(smoke_run):
    rows = _load_rows(smoke_run)
    with open(smoke_run / "mastery_sim_agg.csv", encoding="utf-8") as fh:
        agg = {(r["archetype"], r["arm"], r["metric"]): r for r in csv.DictReader(fh)}
    vals = [r["rmse"] for r in rows if r["arm"] == "hard_reset_v1" and r["archetype"] == "careless_slipper"]
    assert float(agg[("careless_slipper", "hard_reset_v1", "rmse")]["mean"]) == pytest.approx(sum(vals) / len(vals))
    pooled = [r["unnecessary_reteach_turns"] for r in rows if r["arm"] == "bkt_plain"]
    assert float(agg[("all", "bkt_plain", "unnecessary_reteach_turns")]["mean"]) == pytest.approx(
        sum(pooled) / len(pooled))


def test_both_reteach_metrics_are_primary_paired_and_labelled(smoke_run):
    primary = bench.PRIMARY_METRICS
    assert primary.index("teach_turns_while_known") == primary.index("unnecessary_reteach_turns") + 1
    assert len(set(bench.AGG_METRICS)) == len(bench.AGG_METRICS)               # no metric aggregated twice
    m = json.loads(_read(smoke_run / "summary.json"))["metrics"]
    for pair in bench.COMPARISONS:
        family = [p for p in m["paired"] if (p["primary"], p["vs"]) == pair]
        assert len(family) == 4 * len(primary)
        assert sum(p["metric"] == "teach_turns_while_known" for p in family) == 4
        assert all(p["holm_family_size"] == sum(x["wilcoxon_p"] is not None for x in family) for p in family)
    config = json.loads(_read(smoke_run / "config.json"))
    assert config["statistics"]["multiplicity"].endswith(f"4 archetypes x {len(primary)} primary metrics")
    table = bench.format_tables(m["aggregates"], m["reach"], m["paired"], m["arms"], 20)
    assert "False-reset re-teaching turns (mean ± 95% CI)" in table
    assert "Total teaching turns on known concepts (reset + slow certification) (mean ± 95% CI)" in table
    assert "Paired bkt_v2_noprop vs bkt_plain:" in table and "severity weighting alone" in table
    paired_rows = [line.split() for line in table.splitlines() if len(line.split()) > 1]
    blocks = len({first for first, _ in bench.COMPARISONS})                     # one table block per first arm
    for short in ("fr_reteach", "teach_known"):
        assert sum(r[0] in ms.ARCHETYPE_ORDER and r[1] == short for r in paired_rows) == 4 * blocks


def test_severity_only_pair_is_its_own_holm_family(smoke_run, monkeypatch):
    from eval.graph_metrics import holm_adjust

    rows = _load_rows(smoke_run)
    pairs = json.loads(_read(smoke_run / "summary.json"))["metrics"]["paired"]
    sev = [p for p in pairs if (p["primary"], p["vs"]) == ("bkt_v2_noprop", "bkt_plain")]
    assert len(sev) == 4 * len(bench.PRIMARY_METRICS)
    by = {(r["arm"], r["student_id"]): r for r in rows}
    for p in sev:
        ids = [r["student_id"] for r in rows if r["arm"] == "bkt_v2_noprop" and r["archetype"] == p["archetype"]]
        diffs = [by[("bkt_v2_noprop", s)][p["metric"]] - by[("bkt_plain", s)][p["metric"]] for s in ids]
        assert p["n"] == len(ids) and p["mean_diff"] == pytest.approx(sum(diffs) / len(diffs))
    assert [p["wilcoxon_p_holm"] for p in sev] == holm_adjust([p["wilcoxon_p"] for p in sev])
    # Adding the pair leaves the bkt_severity_v2 families exactly as they were.
    monkeypatch.setattr(bench, "COMPARISONS", tuple(c for c in bench.COMPARISONS if c[0] == "bkt_severity_v2"))
    assert bench.paired(rows, list(ms.ARMS)) == [p for p in pairs if p["primary"] == "bkt_severity_v2"]


def test_paired_diff_counts_and_ties():
    out = bench.paired_diff([1.0, 2.0, 3.0, 4.0], [2.0, 2.0, 1.0, 5.0])
    assert (out["wins"], out["ties"], out["losses"]) == (2, 1, 1)
    assert out["mean_diff"] == pytest.approx(0.0)
    assert bench.paired_diff([1.0, 1.0], [1.0, 1.0])["wilcoxon_p"] is None
    with pytest.raises(ValueError):
        bench.paired_diff([1.0], [1.0, 2.0])


def test_smoke_run_is_reproducible_in_process(smoke_run, tmp_path):
    assert bench.main(["--smoke-test", "--seed", "42", "--artifacts-root", str(tmp_path), "--run-id", "smoke-b",
                       "--progress-every", "0"]) == 0
    again = tmp_path / "smoke-b"
    assert _stable(_load_rows(again)) == _stable(_load_rows(smoke_run))
    for name in ("mastery_sim_agg.csv", "mastery_sim_reach.csv", "mastery_sim_paired.csv"):
        assert _read(again / name) == _read(smoke_run / name)
    assert bench.main(["--smoke-test", "--seed", "43", "--artifacts-root", str(tmp_path), "--run-id", "smoke-c",
                       "--progress-every", "0"]) == 0
    assert _read(tmp_path / "smoke-c" / "mastery_sim_agg.csv") != _read(smoke_run / "mastery_sim_agg.csv")


def test_smoke_run_does_not_depend_on_the_hash_seed(smoke_run, tmp_path):
    env = {**os.environ, "PYTHONHASHSEED": "987"}
    proc = subprocess.run([sys.executable, "-m", "eval.bench_mastery_sim", "--smoke-test", "--seed", "42",
                           "--artifacts-root", str(tmp_path), "--run-id", "smoke-hs", "--progress-every", "0"],
                          cwd=REPO_ROOT, env=env, capture_output=True, text=True, encoding="utf-8")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    other = tmp_path / "smoke-hs"
    assert json.loads(_read(other / "config.json"))["python_hash_seed_at_start"] == "987"
    assert _stable(_load_rows(other)) == _stable(_load_rows(smoke_run))
    for name in ("mastery_sim_agg.csv", "mastery_sim_reach.csv", "mastery_sim_paired.csv"):
        assert _read(other / name) == _read(smoke_run / name)


class _CorruptTracker:
    """Wraps a real tracker and corrupts every new score, to prove the bench fails loud."""

    def __init__(self, real: ms.MasteryTracker, bad: float):
        self._real, self._bad = real, bad
        self.policy, self.params = real.policy, real.params

    def describe(self):
        return self._real.describe()

    def update(self, scores, concept_id, observation, dependents=None):
        return dataclasses.replace(self._real.update(scores, concept_id, observation, dependents),
                                   new_score=self._bad)


@pytest.mark.parametrize("arm,bad,match", [("bkt_severity_v2", 1.5, "outside"),
                                           ("bkt_severity_v2", 0.0, "outside"),
                                           ("hard_reset_v1", 0.5, "not 0.0 or 1.0")])
def test_out_of_bounds_score_aborts_the_run(monkeypatch, tmp_path, capsys, arm, bad, match):
    real = ms.make_tracker

    def corrupt(name):
        tracker = real(name)
        return _CorruptTracker(tracker, bad) if name == arm else tracker

    monkeypatch.setattr(ms, "make_tracker", corrupt)
    rc = bench.main(["--smoke-test", "--seed", "42", "--artifacts-root", str(tmp_path), "--run-id", "bad",
                     "--progress-every", "0"])
    assert rc == 1
    run = tmp_path / "bad"
    rows = _load_rows(run)
    assert rows[-1]["arm"] == arm and "SimulationInvariantError" in rows[-1]["error"] and match in rows[-1]["error"]
    assert rows[-1]["partial"]["turn"] == 1 and rows[-1]["partial"]["scores_after"]["c0"] == bad
    assert all(r["error"] is None for r in rows[:-1])
    summary = json.loads(_read(run / "summary.json"))
    assert "aborted" in summary["metrics"] and summary["notes"].startswith("ABORTED")
    assert not any((run / n).exists() for n in ("mastery_sim_agg.csv", "mastery_sim_paired.csv",
                                                 "mastery_sim_reach.csv"))
    assert "FAILED RUN (SimulationInvariantError)" in capsys.readouterr().out


def test_cli_rejects_invalid_probabilities_and_counts():
    for argv in (["--p-flag", "1.5"], ["--p-review", "-0.1"], ["--p-flag", "nan"], ["--n-students", "0"],
                 ["--turns", "0"], ["--severity-channel", "loud"], ["--arms", "bkt_magic"]):
        with pytest.raises(SystemExit):
            bench.build_parser().parse_args(argv)


def test_run_name_and_student_cap():
    assert bench.run_name("informative") == "mastery_sim"
    assert bench.run_name("uninformative") == "mastery_sim_uninformative"
    args = bench.build_parser().parse_args(["--smoke-test"])
    assert bench.select_n_students(args) == 10
    args = bench.build_parser().parse_args(["--max-samples", "37"])
    assert bench.select_n_students(args) == 37
    assert bench.select_n_students(bench.build_parser().parse_args([])) == 500


# --------------------------------------------------------------------------- #
# Plot
# --------------------------------------------------------------------------- #

def test_plot_writes_pdf_png_and_figure_data(smoke_run, tmp_path):
    from PIL import Image

    out = tmp_path / "figs"
    assert plot.main(["--run-dir", str(smoke_run), "--out-dir", str(out)]) == 0
    pdf, png, data = out / "fig_mastery_sim.pdf", out / "fig_mastery_sim.png", out / "figure_data.csv"
    assert pdf.read_bytes()[:5] == b"%PDF-"
    with Image.open(png) as im:
        assert [round(d) for d in im.info["dpi"]] == [300, 300]
    with open(data, encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert {r["panel"] for r in rows} == {"a", "b", "c"}
    sid, _, _ = plot.pick_representative(_load_rows(smoke_run))
    assert {r["student_id"] for r in rows if r["panel"] == "a"} == {sid}
    assert {r["arm"] for r in rows if r["panel"] == "c"} == set(ms.ARMS)
    assert sum(r["panel"] == "c" for r in rows) == 16


def test_representative_student_rule():
    def rows_for(gaps):
        out = []
        for i, gap in enumerate(gaps):
            sid = f"careless_slipper-{i:03d}"
            out.append({"arm": "bkt_severity_v2", "archetype": "careless_slipper", "student_id": sid,
                        "student_index": i, "rmse": 0.3})
            out.append({"arm": "hard_reset_v1", "archetype": "careless_slipper", "student_id": sid,
                        "student_index": i, "rmse": 0.3 + gap})
        return out

    assert plot.pick_representative(rows_for([0.3, 0.1, 0.2]))[0] == "careless_slipper-002"   # median 0.2
    assert plot.pick_representative(rows_for([0.4, 0.1, 0.2, 0.3]))[0] == "careless_slipper-002"  # lower median
    assert plot.pick_representative(rows_for([0.5, 0.2, 0.0, 0.2]))[0] == "careless_slipper-001"  # tie -> lowest


def test_plot_refuses_aborted_and_errored_runs(monkeypatch, tmp_path, smoke_run):
    real = ms.make_tracker
    monkeypatch.setattr(ms, "make_tracker",
                        lambda name: _CorruptTracker(real(name), 2.0) if name == "bkt_plain" else real(name))
    assert bench.main(["--smoke-test", "--seed", "42", "--artifacts-root", str(tmp_path), "--run-id", "bad",
                       "--progress-every", "0"]) == 1
    with pytest.raises(RuntimeError, match="aborted"):
        plot.main(["--run-dir", str(tmp_path / "bad")])

    errored = tmp_path / "errored"
    errored.mkdir()
    for name in ("config.json", "summary.json"):
        (errored / name).write_text(_read(smoke_run / name), encoding="utf-8")
    rows = _load_rows(smoke_run)
    rows[5]["error"] = "ValueError: injected"
    (errored / "samples.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    with pytest.raises(RuntimeError, match="errored row"):
        plot.main(["--run-dir", str(errored)])

    truncated = tmp_path / "truncated"
    truncated.mkdir()
    for name in ("config.json", "summary.json"):
        (truncated / name).write_text(_read(smoke_run / name), encoding="utf-8")
    (truncated / "samples.jsonl").write_text("".join(json.dumps(r) + "\n" for r in _load_rows(smoke_run)[:-1]),
                                             encoding="utf-8")
    with pytest.raises(RuntimeError, match="samples.jsonl has 39"):
        plot.main(["--run-dir", str(truncated)])


def test_find_latest_run_skips_smoke_and_other_runs(smoke_run, tmp_path):
    def copy_run(name: str, *, smoke: bool, created_at: str, run_name: str = "mastery_sim"):
        d = tmp_path / name
        d.mkdir()
        cfg = json.loads(_read(smoke_run / "config.json"))
        cfg["run"].update(smoke_test=smoke, created_at=created_at, name=run_name)
        (d / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        (d / "summary.json").write_text(_read(smoke_run / "summary.json"), encoding="utf-8")
        return d

    copy_run("mastery_sim-20261213-090000-abc1234-s42", smoke=True, created_at="2026-12-13T09:00:00+00:00")
    with pytest.raises(FileNotFoundError):
        plot.find_latest_run(tmp_path)
    full = copy_run("mastery_sim-20261213-080000-abc1234-s42", smoke=False, created_at="2026-12-13T08:00:00+00:00")
    copy_run("mastery_sim_uninformative-20261213-100000-abc1234-s42", smoke=False,
             created_at="2026-12-13T10:00:00+00:00", run_name="mastery_sim_uninformative")
    assert plot.find_latest_run(tmp_path) == full
    assert plot.find_latest_run(tmp_path, "mastery_sim_uninformative").name.startswith("mastery_sim_uninformative-")
