"""
Answer hygiene for the Tutor's student-facing text (Phase 5).

Three deterministic helpers, no LLM:

- ``find_meta_language``: detects verifier/corrector vocabulary ("the CONTEXT does not provide…",
  "This explanation accurately reflects…", "unsupported claims") that must never reach a student.
  The Phase 4 test audit (KNOWN_DATA_ISSUES C1) found it in 62 of the 85 CRAG rewrites. Under the
  ``crag_v2`` policy a rewrite that trips the detector is *rejected* (the draft is kept); nothing is
  regex-edited, because deleting sentences from generated prose is fragile.
  Ordinary uses of the word "context" ("encapsulation in the context of network layers") are not
  flagged: every pattern needs a reference to *provided* material or to the verification itself.
- ``pick_video_concept``: chooses the topic for the YouTube suggestion block. v1 used the last
  ``### `` heading, which is often a generic section title ("### Example:", "### Quick Check:").
  It is behind its own flag, ``GRAPHMASAL_CONCEPT_VIDEO_LINKS`` (``off`` by default = Phase 4's
  last-heading rule), independent of the CRAG policy, so a crag_v1 vs crag_v2 ablation does not
  also change the video topic.
- ``strip_video_blocks``: removes "Suggested Videos" blocks. The Tutor appends one per lesson; earlier
  lessons in the chat history carried theirs into the prompt, and the model copied the block into its
  own answer, so students saw it twice. History and the model's own text are stripped before the
  system's block is appended.
- Fixed texts: ``GROUNDING_NOTE`` (appended when an answer goes beyond thin course notes but nothing
  in it is contradicted) and ``abstention_message`` (the out-of-curriculum reply; no LLM call).
"""
from __future__ import annotations

import os
import re
from typing import Iterable, Sequence

VIDEO_LINKS_ENV = "GRAPHMASAL_CONCEPT_VIDEO_LINKS"
VIDEO_LINK_POLICIES = ("off", "on")
DEFAULT_VIDEO_LINK_POLICY = "off"     # Phase 4 parity: the video topic is the last ### heading


def get_video_link_policy() -> str:
    """``on``: concept-anchored video topic (``pick_video_concept``); ``off``: Phase 4's last heading.
    An unknown value fails loud."""
    policy = (os.getenv(VIDEO_LINKS_ENV) or DEFAULT_VIDEO_LINK_POLICY).strip()
    if policy not in VIDEO_LINK_POLICIES:
        raise ValueError(f"{VIDEO_LINKS_ENV}={policy!r} is not one of {VIDEO_LINK_POLICIES}")
    return policy

# --------------------------------------------------------------------------- #
# Meta-language
# --------------------------------------------------------------------------- #

_REF = r"(?:provided|given|available|retrieved|supplied|above|following)"
_VERBS = (r"(?:does\s+not|doesn't|did\s+not|didn't|do\s+not|cannot|can't|only|focuses|focus|states|stated|"
          r"specifies|specified|mentions|mentioned|indicates|describes|discusses|includes|contains|lacks|"
          r"covers|addresses|says|suggests|supports|provides|explains)")

META_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    # The verifier's own label for the retrieved text, in capitals ("the CONTEXT", "CONTEXT provided").
    ("CONTEXT", re.compile(r"\bCONTEXT\b")),
    # "the provided context", "the given information", "the available material"
    ("provided_context", re.compile(rf"\b(?:the|this|that)\s+{_REF}\s+(?:context|information|material|text|sources?)\b", re.I)),
    # "the context does not mention…", "the context only covers…"
    ("context_verb", re.compile(rf"\b(?:the|this|that)\s+context\s+{_VERBS}\b", re.I)),
    # "not detailed in the context", "not covered in the provided context"
    ("not_in_context", re.compile(
        r"\b(?:not|isn't|aren't|wasn't|weren't)\s+(?:explicitly\s+|specifically\s+|directly\s+)?"
        r"(?:detailed|provided|mentioned|covered|included|addressed|discussed|stated|specified|described|found|present)"
        rf"\s+(?:in|by|within)\s+(?:the\s+)?(?:{_REF}\s+)?context\b", re.I)),
    ("based_on_context", re.compile(
        rf"\b(?:based|relying)\s+(?:solely\s+|only\s+)?on\s+the\s+(?:{_REF}\s+)?(?:context|information\s+(?:provided|given|available))\b",
        re.I)),
    ("accurately_reflects", re.compile(r"\baccurately\s+reflects\b", re.I)),
    ("unsupported_claims", re.compile(r"\b(?:unsupported|ungrounded)\s+(?:claims?|statements?|information)\b", re.I)),
    ("ungrounded", re.compile(r"\bungrounded\b", re.I)),
    ("verifier", re.compile(r"\bverifier\b|\bverification\s+feedback\b", re.I)),
    ("previous_answer", re.compile(r"\b(?:previous|original|earlier)\s+answer\b", re.I)),
    ("corrected_answer", re.compile(r"\bcorrected\s+(?:answer|response|version)\b", re.I)),
    ("cannot_based_on", re.compile(
        r"\bI\s+(?:cannot|can't|am\s+unable\s+to)\s+(?:provide|confirm|generate|give|offer|describe|explain|answer)\b"
        r"[^.\n]{0,120}\b(?:context|available\s+information|information\s+(?:provided|given))\b", re.I)),
)


def find_meta_language(text: str | None) -> list[str]:
    """Names of the meta-language patterns found in ``text`` (empty: clean). Order follows META_PATTERNS."""
    if not text:
        return []
    return [name for name, pattern in META_PATTERNS if pattern.search(text)]


def has_meta_language(text: str | None) -> bool:
    return bool(find_meta_language(text))


# --------------------------------------------------------------------------- #
# Quick Check / headings
# --------------------------------------------------------------------------- #

QUICK_CHECK_RE = re.compile(r"quick\s*check", re.I)


def has_quick_check(text: str | None) -> bool:
    return bool(text and QUICK_CHECK_RE.search(text))


GENERIC_HEADINGS = frozenset({
    "example", "examples", "real example", "quick check", "quick checks", "summary", "conclusion", "recap",
    "explanation", "overview", "key points", "key point", "key takeaways", "takeaway", "takeaways",
    "how it works", "what it is", "why it matters", "introduction", "background", "answer", "solution",
    "clarification", "correction", "note", "notes", "next steps", "practice", "check your understanding",
    "understanding", "details", "definition", "definitions",
})
_PREFIXES = re.compile(r"^(?:(?:next|new|current)\s+(?:concept|topic)|concept|topic|lesson|section|subtopic|sub-topic)"
                       r"\s*\d*\s*[:\-–—]\s*", re.I)
# Only the "Next Concept:" family, for the flag-off (Phase 4) video topic: everything else in that
# heading stays verbatim, generic-title quirk included, so flag-off ablations keep their behaviour.
_NEXT_CONCEPT_PREFIX = re.compile(r"^\s*(?:[*_]{1,3})?(?:next|new|current)\s+(?:concept|topic)\s*[:\-–—]\s*", re.I)


def strip_next_concept_prefix(heading: str) -> str:
    """``"Next Concept: Multimodal RAG"`` -> ``"Multimodal RAG"``; any other heading unchanged."""
    out = _NEXT_CONCEPT_PREFIX.sub("", heading or "", count=1)
    return out if out.strip() else heading

# A "Suggested Videos" block: an optional ``---`` rule, the bold title line, then YouTube link bullets.
VIDEO_BLOCK_RE = re.compile(
    r"\n*(?:[ \t]*-{3,}[ \t]*\n)?[ \t]*\*\*(?:\U0001f4fa\s*)?Suggested Videos\*\*[^\n]*"
    r"(?:\n[ \t]*[-*][ \t]+\[[^\n]*\]\(https?://(?:www\.)?youtube\.com/[^\n]*)*", re.I)


def strip_video_blocks(text: str | None) -> str:
    """``text`` without any "Suggested Videos" block (the system appends its own after the answer)."""
    if not text:
        return text or ""
    out = VIDEO_BLOCK_RE.sub("", text)
    return out.rstrip() if out != text else text


def h3_headings(text: str | None) -> list[str]:
    """``### `` heading texts in order, as written (v1's extraction)."""
    return [line.strip()[4:].strip() for line in (text or "").splitlines() if line.strip().startswith("### ")]


def clean_heading(heading: str | None) -> str:
    """Strip markdown emphasis, a ``Concept:``-style prefix and trailing punctuation."""
    h = (heading or "").strip()
    h = re.sub(r"[*_`#]+", "", h).strip()
    h = _PREFIXES.sub("", h).strip()
    return h.rstrip(":.!?-–— ").strip()


def is_generic_heading(heading: str | None) -> bool:
    """True for section titles that name no topic ("Example:", "Quick Check", "Summary", empty)."""
    h = clean_heading(heading).lower()
    h = re.sub(r"^\d+[.)]\s*", "", h)
    return not h or h in GENERIC_HEADINGS


def pick_video_concept(final_text: str | None, *, plan_concept: str | None = None,
                       retrieved_concepts: Sequence[str] | None = None) -> str | None:
    """Topic for the YouTube block, or None (no block).

    Kept v1 trigger: a block is added only when the answer has at least one ``### `` heading (the
    Tutor's marker for introducing a concept). Topic order:
      1. ``plan_concept``: the concept the Tutor was told to teach (pass it only when the turn
         follows the active plan; for a free question the planner's paths may be unrelated);
      2. the last heading that names a topic (v1's choice, minus generic titles);
      3. the top retrieved concept.
    """
    headings = h3_headings(final_text)
    if not headings:
        return None
    if plan_concept and str(plan_concept).strip():
        return str(plan_concept).strip()
    for heading in reversed(headings):
        if not is_generic_heading(heading):
            return clean_heading(heading)
    for name in list(retrieved_concepts or [])[:1]:
        if name and str(name).strip():
            return str(name).strip()
    return None


# --------------------------------------------------------------------------- #
# Fixed student-facing texts (never generated)
# --------------------------------------------------------------------------- #

GROUNDING_NOTE = "\n\n*Parts of this explanation go beyond your course notes.*"


def abstention_message(subjects: Iterable[str]) -> str:
    """The out-of-curriculum reply. ``subjects`` are the seeded curricula (e.g. "Database Systems")."""
    names = sorted({str(s).strip() for s in subjects if s and str(s).strip()})
    listing = ", ".join(names) if names else "your enrolled subjects"
    return ("This question is outside the course material I can teach from right now, so I won't guess at an "
            f"answer.\n\nYour current course covers: {listing}. Ask me about any of those topics and I'll "
            "teach it step by step.")
