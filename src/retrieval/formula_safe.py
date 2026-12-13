"""
Formula-safe extractive compression (Adaptive CH-RAG v2, Step C)
================================================================
v1 sent every context through an LLM sentence extractor (``min_chunk_len=50``),
which paraphrased or dropped equations. v2 compresses locally and conservatively:

1. A chunk shorter than ``min_chars`` (600) is returned unchanged, and the scorer is not called.
2. Math spans are protected as atomic units before sentence splitting, so a period inside a
   formula never splits it. Display blocks (``$$..$$``, ``\\[..\\]``, ``\\begin{env}..\\end{env}``)
   are always standalone units. Inline math (``$..$``, ``\\(..\\)``) stays inside its sentence.
3. Every *formula sentence* is kept verbatim. That means any sentence containing a protected
   math span, an ``=``, a common LaTeX command or a unicode math symbol.
4. The remaining sentences are scored against the query with the cross-encoder. The top
   ``keep_ratio`` of them (at least ``min_keep``) are kept. Output keeps the original order.

The scorer is any ``score_fn(query, texts) -> list[float]``. No LLM is involved.
"""
from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass, field
from typing import Callable, Sequence

_INLINE_PH = "\x00MATH{}\x00"
_BLOCK_PH = "\x00BLOCK{}\x00"
_PLACEHOLDER_RE = re.compile(r"\x00(?:MATH|BLOCK)(\d+)\x00")
_BLOCK_SPLIT_RE = re.compile(r"(\x00BLOCK\d+\x00)")

# Display blocks: standalone units. Each alternative is non-greedy and may span lines.
_BLOCK_RE = re.compile(
    r"\$\$.+?\$\$"                                   # $$ ... $$
    r"|\\\[.+?\\\]"                                  # \[ ... \]
    r"|\\begin\{([A-Za-z*]+)\}.+?\\end\{\1\}",       # \begin{env} ... \end{env}
    re.S,
)
# Inline math: stays inside its sentence.
_INLINE_RE = re.compile(
    r"(?<![\\$])\$(?!\$)[^$\n]+?(?<!\\)\$"           # $ ... $ (single line)
    r"|\\\(.+?\\\)",                                 # \( ... \)
    re.S,
)
_LATEX_CMD_RE = re.compile(
    r"\\(?:frac|dfrac|sum|int|prod|sqrt|partial|nabla|alpha|beta|gamma|delta|epsilon|theta|lambda|mu|"
    r"sigma|pi|phi|psi|omega|cdot|times|leq|geq|neq|approx|infty|mathbf|mathrm|mathcal|log|exp|ket|bra|"
    r"langle|rangle|otimes|oplus|dagger|hat|vec|left|right)\b"
)
_MATH_SYMBOL_RE = re.compile(r"[=≤≥≠≈≡∑∏∫∂∇√∞±×÷⊗⊕†⟨⟩∈∉⊂⊆∀∃]")
_SENTENCE_BOUNDARY_RE = re.compile(r"(?<=[.!?])\s+|\n\s*\n")


def _protect(text: str) -> tuple[str, list[str]]:
    spans: list[str] = []

    def repl(template: str):
        def _r(m: re.Match) -> str:
            spans.append(m.group(0))
            return template.format(len(spans) - 1)
        return _r

    text = _BLOCK_RE.sub(repl(_BLOCK_PH), text)
    return _INLINE_RE.sub(repl(_INLINE_PH), text), spans


def _restore(text: str, spans: Sequence[str]) -> str:
    return _PLACEHOLDER_RE.sub(lambda m: spans[int(m.group(1))], text)


def has_math_span(text: str) -> bool:
    return bool(_BLOCK_RE.search(text) or _INLINE_RE.search(text))


def is_formula_sentence(sentence: str) -> bool:
    """True for sentences that must be preserved verbatim (LaTeX, math spans, ``=``, math symbols)."""
    return bool(
        has_math_span(sentence)
        or _MATH_SYMBOL_RE.search(sentence)
        or _LATEX_CMD_RE.search(sentence)
    )


def split_sentences(text: str) -> list[str]:
    """Split into sentences without breaking inside protected math spans. Each returned
    sentence is a stripped, verbatim substring of ``text``."""
    protected, spans = _protect(text)
    parts: list[str] = []
    for segment in _BLOCK_SPLIT_RE.split(protected):
        if _BLOCK_SPLIT_RE.fullmatch(segment):
            parts.append(segment)
        else:
            parts.extend(p.strip() for p in _SENTENCE_BOUNDARY_RE.split(segment) if p and p.strip())
    return [_restore(p, spans) for p in parts if p.strip()]


@dataclass
class CompressionResult:
    text: str
    skipped: bool
    reason: str
    n_sentences: int = 0
    kept_indices: list[int] = field(default_factory=list)
    formula_indices: list[int] = field(default_factory=list)
    scorer_calls: int = 0
    latency_ms: float = 0.0

    def to_dict(self) -> dict:
        return {"skipped": self.skipped, "reason": self.reason, "n_sentences": self.n_sentences,
                "kept_indices": self.kept_indices, "formula_indices": self.formula_indices,
                "scorer_calls": self.scorer_calls, "latency_ms": round(self.latency_ms, 3),
                "chars_out": len(self.text)}


def compress_chunk(
    query: str,
    text: str,
    score_fn: Callable[[str, Sequence[str]], Sequence[float]],
    *,
    min_chars: int = 600,
    keep_ratio: float = 0.5,
    min_keep: int = 3,
) -> CompressionResult:
    """Formula-safe extractive compression of one chunk (see module docstring)."""
    t0 = time.perf_counter()
    if len(text.strip()) < min_chars:
        return CompressionResult(text, True, f"shorter_than_{min_chars}", latency_ms=(time.perf_counter() - t0) * 1000)

    sentences = split_sentences(text)
    n = len(sentences)
    formula = [i for i, s in enumerate(sentences) if is_formula_sentence(s)]
    formula_set = set(formula)
    prose = [i for i in range(n) if i not in formula_set]
    n_keep = max(min_keep, math.ceil(keep_ratio * len(prose)))
    if n_keep >= len(prose):
        return CompressionResult(text, True, "nothing_to_drop", n, list(range(n)), formula,
                                 latency_ms=(time.perf_counter() - t0) * 1000)

    scores = list(score_fn(query, [sentences[i] for i in prose]))
    if len(scores) != len(prose):
        raise ValueError(f"score_fn returned {len(scores)} scores for {len(prose)} sentences")
    best = sorted(zip(prose, scores), key=lambda p: (-p[1], p[0]))[:n_keep]
    kept = sorted(formula_set | {i for i, _ in best})
    return CompressionResult(
        " ".join(sentences[i] for i in kept), False, "compressed", n, kept, formula,
        scorer_calls=1, latency_ms=(time.perf_counter() - t0) * 1000,
    )
