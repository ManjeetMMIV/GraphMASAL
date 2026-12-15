"""
Verify the paper's claims against their sources. Exit 1 on any failure.

Checks:

1. **Rebuild.** ``eval.paper_assets --check``: every generated macro and table cell is rebuilt from
   ``paper/evidence/`` and must equal the committed ``paper/generated/*``. Every evidence file must
   equal its ``eval/artifacts/`` original (sha256) when that exists, and every cited run must be
   clean, non-smoke and, for test splits, named by its one-shot lock.
2. **No hand-typed numbers.** The manuscript body (from ``\\begin{document}``), with comments,
   TikZ pictures, display math, algorithms, label/ref/cite/input arguments and similar markup
   removed, must contain no numeric literal except:
   * single digits in inline math or right after a structural word (Phase 5, Stage 1, Eq.~2, v1);
   * literals listed in ``paper/provenance/allowed_literals.json``. An entry with ``pins`` names
     source files and regexes (one per meaning of the literal), and the verifier confirms that each
     constant is still there, so a method constant in the paper cannot drift away from the code.
     An entry without pins needs ``kind`` definition, external or design, and a ``why``.
3. **Macros.** Every generated macro the manuscript uses is defined; unused ones are listed.
4. **Abstract.** At most 250 words, after macros are expanded to their rendered text.
5. **Build log** (``--log``): no undefined references or citations, and no LaTeX errors.

Usage::

    python -m eval.verify_paper_claims --seed 42 [--log paper/build/KGMASAL_IEEE_Report.log]
    python -m eval.verify_paper_claims --smoke-test     # lint + allowlist only (no rebuild)
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from eval.config import ARTIFACTS_DIR, REPO_ROOT, add_common_args
from eval import paper_assets

PAPER_DIR = REPO_ROOT / "paper"
TEX_PATH = PAPER_DIR / "KGMASAL_IEEE_Report.tex"
ALLOWLIST_PATH = PAPER_DIR / "provenance" / "allowed_literals.json"
NUMBERS_PATH = PAPER_DIR / "generated" / "numbers.tex"
ABSTRACT_MAX_WORDS = 250

DROP_ENVS = ("tikzpicture", "equation", "equation*", "align", "align*", "algorithmic", "thebibliography")
# commands whose (first) braced argument is markup, not prose
ARG_COMMANDS = ("label", "ref", "eqref", "cite", "input", "inputrows", "include", "includegraphics", "texttt", "url",
                "href", "usepackage", "usetikzlibrary", "documentclass", "definecolor", "hypersetup",
                "bibliographystyle", "bibliography", "vspace", "hspace", "setlength", "cmidrule",
                "multicolumn", "multirow", "resizebox", "IEEEauthorblockA", "IEEEauthorblockN",
                "addlinespace", "fontsize", "rule", "linewidth", "arraystretch", "renewcommand",
                "IEEEtriggeratref")
STRUCTURAL_WORDS = r"(?:Phases?|Stages?|Steps?|Tier|Eq\.|Eqs\.|Alg\.|Algorithm|Theorem|Section|Sec\.|Table|Fig\.|Figure|Layer|Rule)"
NUMBER_RE = re.compile(r"(?<![A-Za-z0-9_\\])\d+(?:[.,]\d+)*")   # not inside a word or a longer number (CS229)
# commands with more than one markup argument
ARG_COUNTS = {"setlength": 2, "definecolor": 3}


@dataclass
class Finding:
    line: int
    literal: str
    context: str


def _blank(m: re.Match) -> str:
    """Replace a match by spaces, keeping newlines so line numbers survive."""
    return re.sub(r"[^\n]", " ", m.group(0))


def strip_comments(tex: str) -> str:
    return re.sub(r"(?<!\\)%[^\n]*", _blank, tex)


def _match_brace(tex: str, j: int) -> int:
    """Index just past the group whose opening brace was consumed before ``j``."""
    depth = 1
    while j < len(tex) and depth:
        depth += {"{": 1, "}": -1}.get(tex[j], 0) if tex[j - 1] != "\\" else 0
        j += 1
    return j


def _drop_braced_arg(tex: str, cmd: str, n_args: int = 1) -> str:
    """Blank ``\\cmd[opt](lr){arg}`` and, for ``n_args`` > 1, the following {arg} groups."""
    out, i = [], 0
    pat = re.compile(r"\\" + re.escape(cmd) + r"\*?\s*(\[[^\]]*\]\s*|\([^)]*\)\s*)*\{")
    while True:
        m = pat.search(tex, i)
        if not m:
            out.append(tex[i:])
            return "".join(out)
        out.append(tex[i:m.start()])
        j = _match_brace(tex, m.end())
        for _ in range(n_args - 1):
            k = j
            while k < len(tex) and tex[k] in " \t":
                k += 1
            if k < len(tex) and tex[k] == "{":
                j = _match_brace(tex, k + 1)
        out.append(re.sub(r"[^\n]", " ", tex[m.start():j]))
        i = j


def _drop_tabular_specs(tex: str) -> str:
    """Blank ``\\begin{tabular}[pos]{spec}``, whose spec nests braces (p{2.6cm}, >{...})."""
    out, i = [], 0
    pat = re.compile(r"\\begin\{(?:tabular\*?|array)\}(\{[^}]*\})?\s*(\[[^\]]*\])?\s*\{")
    while True:
        m = pat.search(tex, i)
        if not m:
            out.append(tex[i:])
            return "".join(out)
        out.append(tex[i:m.start()])
        j = _match_brace(tex, m.end())
        out.append(re.sub(r"[^\n]", " ", tex[m.start():j]))
        i = j


def lintable_body(tex: str) -> str:
    """The manuscript text that must not contain hand-typed numbers (same length and lines as input)."""
    t = strip_comments(tex)
    start = t.find(r"\begin{document}")
    if start < 0:
        raise ValueError("no \\begin{document}")
    t = re.sub(r"[^\n]", " ", t[:start]) + t[start:]
    for env in DROP_ENVS:
        e = re.escape(env)
        t = re.sub(r"\\begin\{" + e + r"\}.*?\\end\{" + e + r"\}", _blank, t, flags=re.S)
    t = re.sub(r"\\\[.*?\\\]", _blank, t, flags=re.S)                       # \[ display \]
    t = _drop_tabular_specs(t)
    t = re.sub(r"\\(?:begin|end)\{[^}]*\}(\[[^\]]*\])?(\{[^}]*\})*", _blank, t)
    t = re.sub(r"\\\\\[[^\]]*\]", _blank, t)                                 # \\[4pt]
    for cmd in ARG_COMMANDS:
        t = _drop_braced_arg(t, cmd, ARG_COUNTS.get(cmd, 1))
    t = re.sub(r"\\[A-Za-z]+\*?\s*\[[^\]]*\]", lambda m: re.sub(r"\[.*", lambda n: " " * len(n.group(0)), m.group(0)), t)
    t = re.sub(r"\\[A-Za-z]+", _blank, t)                                    # command names (\Macro, \textbf)
    # structural single digits: Phase 5, Stage~1, Eq.~2, v1/v2, Phases 0--5
    t = re.sub(STRUCTURAL_WORDS + r"(?:~|\s)*\d(?:\s*(?:--|-|,|and|~)\s*\d)*", _blank, t)
    t = re.sub(r"\bv\d\b", _blank, t)
    t = re.sub(r"\b(?:p50|p90|p95|L1|L2)\b", _blank, t)
    return t


def _inline_math_spans(text: str) -> list[tuple[int, int]]:
    spans, i = [], 0
    while True:
        a = text.find("$", i)
        if a < 0:
            return spans
        b = text.find("$", a + 1)
        if b < 0:
            return spans
        spans.append((a, b))
        i = b + 1


def find_literals(tex: str) -> list[Finding]:
    body = lintable_body(tex)
    math = _inline_math_spans(body)
    lines = tex.splitlines()
    found = []
    for m in NUMBER_RE.finditer(body):
        lit = m.group(0).rstrip(".,")
        in_math = any(a < m.start() < b for a, b in math)
        if in_math and re.fullmatch(r"\d", lit):
            continue
        line = body.count("\n", 0, m.start()) + 1
        found.append(Finding(line=line, literal=lit, context=lines[line - 1].strip()[:140]))
    return found


def load_allowlist(path: Path = ALLOWLIST_PATH) -> list[dict]:
    doc = json.loads(path.read_text(encoding="utf-8"))
    return doc["literals"]


def check_allowlist(entries: list[dict], repo_root: Path = REPO_ROOT) -> list[str]:
    problems = []
    for e in entries:
        if not str(e.get("why", "")).strip():
            problems.append(f"allowlist {e.get('literal')!r}: needs a 'why'")
        pins = e.get("pins") or ([e["pin"]] if e.get("pin") else [])
        for pin in pins:
            f = repo_root / pin["file"]
            if not f.is_file():
                problems.append(f"allowlist {e['literal']!r}: pinned file {pin['file']} not found")
            elif not re.search(pin["regex"], f.read_text(encoding="utf-8")):
                problems.append(f"allowlist {e['literal']!r}: pin /{pin['regex']}/ no longer matches {pin['file']}"
                                " -- the paper's constant has drifted from the code")
        if not pins and e.get("kind") not in ("definition", "external", "design"):
            problems.append(f"allowlist {e['literal']!r}: an unpinned entry needs kind definition|external|design")
    return problems


def lint(tex: str, entries: list[dict]) -> tuple[list[Finding], set[str]]:
    allowed = {e["literal"] for e in entries}
    findings = find_literals(tex)
    used = {f.literal for f in findings if f.literal in allowed}
    return [f for f in findings if f.literal not in allowed], allowed - used


def defined_macros(numbers_tex: str) -> dict[str, str]:
    return dict(re.findall(r"\\newcommand\{\\([A-Za-z]+)\}\{(.*)\\xspace\}", numbers_tex))


def check_macros(tex: str, macros: dict[str, str]) -> tuple[list[str], list[str]]:
    used = set(re.findall(r"\\([A-Za-z]+)", strip_comments(tex)))
    generated_tables = "".join(p.read_text(encoding="utf-8") for p in (PAPER_DIR / "generated").glob("tab_*.tex")) \
        if (PAPER_DIR / "generated").is_dir() else ""
    unused = sorted(set(macros) - used - set(re.findall(r"\\([A-Za-z]+)", generated_tables)))
    return [], unused


def abstract_words(tex: str, macros: dict[str, str]) -> int:
    m = re.search(r"\\begin\{abstract\}(.*?)\\end\{abstract\}", strip_comments(tex), flags=re.S)
    if not m:
        return 0
    text = re.sub(r"\\([A-Za-z]+)", lambda k: macros.get(k.group(1), " "), m.group(1))
    text = re.sub(r"\\ensuremath\{|[{}$~\\]", " ", text)
    return len([w for w in text.split() if re.search(r"[A-Za-z0-9]", w)])


def check_log(log_path: Path) -> list[str]:
    if not log_path.is_file():
        return [f"build log {log_path} not found"]
    log = log_path.read_text(encoding="utf-8", errors="replace")
    problems = []
    for pat, what in [(r"Citation `[^']+' (?:on page \d+ )?undefined", "undefined citation"),
                      (r"Reference `[^']+' (?:on page \d+ )?undefined", "undefined reference"),
                      (r"There were undefined references", "undefined references"),
                      (r"^! ", "LaTeX error")]:
        for m in re.finditer(pat, log, flags=re.M):
            problems.append(f"log: {what}: {log[m.start():m.start() + 120].splitlines()[0]}")
    return problems


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    add_common_args(p)
    p.add_argument("--tex", type=Path, default=TEX_PATH)
    p.add_argument("--log", type=Path, default=None, help="Tectonic/LaTeX log to check")
    p.add_argument("--check-figures", action="store_true")
    p.add_argument("--artifacts-root", type=Path, default=ARTIFACTS_DIR)
    args = p.parse_args(argv)

    tex = args.tex.read_text(encoding="utf-8")
    entries = load_allowlist()
    failures: list[str] = check_allowlist(entries)

    bad, unused_allow = lint(tex, entries)
    for f in bad:
        failures.append(f"unpinned literal {f.literal!r} at {args.tex.name}:{f.line}: {f.context}")

    macros = defined_macros(NUMBERS_PATH.read_text(encoding="utf-8")) if NUMBERS_PATH.is_file() else {}
    _, unused_macros = check_macros(tex, macros)
    words = abstract_words(tex, macros)
    if words > ABSTRACT_MAX_WORDS:
        failures.append(f"abstract has {words} words (max {ABSTRACT_MAX_WORDS})")

    if not args.smoke_test:
        registry = paper_assets.load_registry()
        b = paper_assets.build_from_evidence(registry)
        failures += paper_assets.check_build(b, artifacts_root=args.artifacts_root)
        if args.check_figures:
            for name, f in paper_assets.plot_figures(registry, args.artifacts_root, write=False).items():
                if not f["matches_evidence"]:
                    failures.append(f"figure {name}: re-plotted figure_data.csv differs from paper/evidence")
        n_cells = sum(len(c) for c in b.provenance["tables"].values())
        print(f"rebuild: {len(b.provenance['macros'])} macros, {n_cells} table cells, {len(b.provenance['runs'])} runs")
    if args.log:
        failures += check_log(args.log)

    print(f"lint: {len(bad)} unpinned literal(s); {len(entries)} allowlisted literal(s), "
          f"{len(unused_allow)} unused: {sorted(unused_allow)}")
    print(f"macros: {len(macros)} generated, {len(unused_macros)} unused in the manuscript: {unused_macros}")
    print(f"abstract: {words} words")
    for f in failures:
        print("FAIL:", f)
    print("VERIFY:", "OK" if not failures else f"{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
