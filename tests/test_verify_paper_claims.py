"""Tests for eval/verify_paper_claims.py: the hand-typed-number lint, allowlist pins, abstract, build log."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from eval import verify_paper_claims as v

PRE = "\\documentclass{IEEEtran}\n\\usepackage{xspace} % 2024\n\\definecolor{indigo}{RGB}{75,0,130}\n"


def _doc(body: str) -> str:
    return PRE + "\\begin{document}\n" + body + "\n\\end{document}\n"


def _lits(body: str) -> list[str]:
    return [f.literal for f in v.find_literals(_doc(body))]


def test_hand_typed_numbers_are_found():
    assert _lits("Accuracy was 0.9786 on 140 items, a 75x speedup.") == ["0.9786", "140", "75"]


def test_macros_and_markup_are_not_numbers():
    body = r"""Accuracy \RouterAccVone\ (Table~\ref{tab:x2}, Fig.~\ref{fig:a1}, Eq.~\eqref{eq:3}) \cite{holm1979simple}.
\setlength{\tabcolsep}{3pt}
\begin{tabular}{@{}>{\raggedright\arraybackslash}p{2.6cm}cc@{}}
\cmidrule(lr){2-3} \multicolumn{2}{c}{x} \\[4pt]
\end{tabular}
\includegraphics[width=0.72\textwidth]{figures/fig_1.pdf}
\texttt{run-20261214-112955-7c75802-s42} and \texttt{gpt-4o-mini}"""
    assert _lits(body) == []


def test_structural_numbers_and_math_digits_are_allowed():
    body = r"Phase~5 and Phases 0--5, Stage~3, Stages 1--2, Tier~1, Algorithm~2, v1 vs v2, p50/p95, L1, $w_1 = 2$."
    assert _lits(body) == []


def test_numbers_inside_words_and_identifiers_are_ignored():
    assert _lits("Stanford CS229 notes, Neo4j and MiniLM") == []


def test_math_with_multi_digit_number_is_flagged():
    assert _lits(r"weights $w_{\text{sem}} = 0.75$ and $\mathbb{R}^{384}$") == ["0.75", "384"]


def test_dropped_environments_and_comments():
    body = r"""% 123 in a comment
\begin{equation} c = 0.5 \end{equation}
\begin{tikzpicture}\node at (5.1, 1.8) {x};\end{tikzpicture}
\begin{algorithmic}[1] \State 42 \end{algorithmic}
\[ 7.5 \]"""
    assert _lits(body) == []


def test_preamble_is_ignored():
    assert v.find_literals(_doc("text")) == []


def test_line_numbers_point_at_the_literal():
    tex = _doc("line one\nline two has 17 apples")
    f = v.find_literals(tex)
    assert len(f) == 1 and tex.splitlines()[f[0].line - 1].endswith("17 apples")


# --------------------------------------------------------------------------- #
# allowlist
# --------------------------------------------------------------------------- #
@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "c.py").write_text("THRESHOLD = 0.8\nLAMBDAS = (0.5, 0.3, 0.2)\n", encoding="utf-8")
    return tmp_path


def test_allowlist_pins_hold(repo):
    entries = [{"literal": "0.8", "why": "threshold", "pins": [{"file": "src/c.py", "regex": r"THRESHOLD = 0\.8\b"}]},
               {"literal": "0.5", "why": "lambda", "pin": {"file": "src/c.py", "regex": r"\(0\.5, 0\.3"}},
               {"literal": "95", "why": "CI level", "kind": "definition"}]
    assert v.check_allowlist(entries, repo_root=repo) == []


def test_drifted_pin_is_caught(repo):
    (repo / "src" / "c.py").write_text("THRESHOLD = 0.75\n", encoding="utf-8")
    entries = [{"literal": "0.8", "why": "threshold", "pins": [{"file": "src/c.py", "regex": r"THRESHOLD = 0\.8\b"}]}]
    assert any("drifted" in p for p in v.check_allowlist(entries, repo_root=repo))


@pytest.mark.parametrize("entry, msg", [
    ({"literal": "7", "why": ""}, "needs a 'why'"),
    ({"literal": "7", "why": "x"}, "unpinned entry"),
    ({"literal": "7", "why": "x", "pins": [{"file": "src/missing.py", "regex": "7"}]}, "not found"),
])
def test_bad_allowlist_entries(repo, entry, msg):
    assert any(msg in p for p in v.check_allowlist([entry], repo_root=repo))


def test_lint_reports_unallowed_and_unused():
    entries = [{"literal": "0.8", "why": "t", "kind": "design"}, {"literal": "384", "why": "d", "kind": "design"}]
    bad, unused = v.lint(_doc("mastery at $\\mu \\ge 0.8$ with 12 students"), entries)
    assert [f.literal for f in bad] == ["12"] and unused == {"384"}


# --------------------------------------------------------------------------- #
# macros, abstract, log
# --------------------------------------------------------------------------- #
NUMBERS = "\\providecommand{\\xspace}{}\n\\newcommand{\\Acc}{0.9786\\xspace}\n\\newcommand{\\Unused}{1\\xspace}\n"


def test_defined_macros_and_abstract_words():
    macros = v.defined_macros(NUMBERS)
    assert macros == {"Acc": "0.9786", "Unused": "1"}
    tex = _doc("\\begin{abstract}Accuracy was \\Acc on held-out data.\\end{abstract}")
    assert v.abstract_words(tex, macros) == 6


def test_check_log(tmp_path):
    log = tmp_path / "x.log"
    log.write_text("LaTeX Warning: Citation `foo' on page 2 undefined on input line 9.\n"
                   "! Undefined control sequence.\nok\n", encoding="utf-8")
    problems = v.check_log(log)
    assert any("undefined citation" in p for p in problems) and any("LaTeX error" in p for p in problems)
    log.write_text("Output written on x.pdf (8 pages).\n", encoding="utf-8")
    assert v.check_log(log) == []
    assert v.check_log(tmp_path / "missing.log")


def test_committed_manuscript_passes_the_lint():
    """The real paper: no hand-typed numbers, every pin still matches src, abstract within limit."""
    tex = v.TEX_PATH.read_text(encoding="utf-8")
    entries = v.load_allowlist()
    assert v.check_allowlist(entries) == []
    bad, _ = v.lint(tex, entries)
    assert bad == [], [f"{f.literal} at line {f.line}" for f in bad]
    macros = v.defined_macros(v.NUMBERS_PATH.read_text(encoding="utf-8"))
    used = set(__import__("re").findall(r"\\([A-Z][A-Za-z]+)", v.strip_comments(tex)))
    generated = {m for m in used if m in macros}
    assert generated, "the manuscript should use generated macros"
    assert v.abstract_words(tex, macros) <= v.ABSTRACT_MAX_WORDS
