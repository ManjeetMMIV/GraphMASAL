"""
Concepts the student marked "I already know this" when choosing a learning plan, and a check on the
Tutor's reply that it stayed on track.

Live bug (2026-12-15): the student marked Text Splitters as known and the planner correctly left it out
of the plan, but the marks were never saved, so the Tutor never saw them. After a detour to Retrieval
Pipeline the Tutor followed the graph's "Unlocks" line and started teaching Text Splitters, although the
CHECK RESULT had told it to stay on the concept being checked. Then, when the student said "but i know
text splitters", it taught the lesson again.

A live replay of those turns showed the prompt rules alone were not enough (the model jumped to the
other "Unlocks" concept instead, and still quizzed on Text Splitters). With gated teaching on, the Tutor
therefore also gets a short reminder after the student's message (``turn_reminder``), and a reply that
breaks the rules (``off_track_warnings``) is rewritten once.

The marks are now stored on the chat (``sessions.known_concepts``, concept ids) and reach the Tutor as
``AgentState.known_concepts``. They steer teaching only: they are not mastery evidence and are never
written to the BKT store.
"""
from __future__ import annotations

import re
from typing import Iterable, Mapping, Sequence

from src.agents.answer_hygiene import strip_next_concept_prefix
from src.agents.concepts import normalize_concept_key

# A chat stores at most this many marks (the plan modal lists one student's concepts).
MAX_KNOWN_CONCEPTS = 500

_HEADING = re.compile(r"^[ \t]*#{2,4}[ \t]+(.+?)[ \t]*#*[ \t]*$", re.M)
# "Recap of Text Splitters", "Review: X", "Concept: X": the concept is what follows.
_LEAD_IN = re.compile(r"^(?:quick\s+)?(?:recap|review|refresher)(?:\s+(?:of|on))?\s*[:\-–—]?\s*|^concept\s*[:\-–—]\s*",
                      re.I)


def clean_known_ids(raw: Iterable | None) -> list[str]:
    """The marks as stored: non-empty strings, first occurrence kept, at most ``MAX_KNOWN_CONCEPTS``."""
    out: list[str] = []
    for cid in raw or []:
        if isinstance(cid, str) and cid.strip() and cid.strip() not in out:
            out.append(cid.strip())
    return out[:MAX_KNOWN_CONCEPTS]


def known_concept_names(known_ids: Sequence[str], names: Mapping[str, str]) -> list[str]:
    """Display names of the known concepts (the id itself when the concept is not in ``names``)."""
    return [names.get(cid) or cid for cid in clean_known_ids(known_ids)]


def drop_known(learning_paths: Sequence[str], known_names: Sequence[str],
               concept_id_map: Mapping[str, str] | None = None, known_ids: Sequence[str] = ()) -> list[str]:
    """``learning_paths`` without the concepts the student marked as known (by name or id)."""
    keys = {normalize_concept_key(n) for n in known_names} | {normalize_concept_key(i) for i in known_ids}
    ids = set(known_ids)
    return [n for n in learning_paths
            if normalize_concept_key(n) not in keys and (concept_id_map or {}).get(n) not in ids]


def known_block(known_names: Sequence[str]) -> str:
    """The Tutor-prompt block that lists the known concepts ('' when there are none)."""
    if not known_names:
        return ""
    listed = "\n".join(f"  - {n}" for n in known_names)
    return f"""
CONCEPTS THE STUDENT ALREADY KNOWS (they marked these when choosing their plan):
{listed}
Never teach any of these as a new or next concept, never start a lesson or a Quick Check on them, and do not
recap them. If one is needed to explain something, mention it in at most one sentence as something the
student already knows.
"""


# "i know text splitters", "I already know X", "i'm familiar with X", "I've learned X".
_KNOW_CLAIM = re.compile(r"\b(?:i\s+(?:already\s+|do\s+)?know|already\s+know|i\s*(?:'?ve|\s+have)\s+(?:already\s+)?"
                         r"(?:learn(?:ed|t)|studied|covered|done)|i\s*(?:'?m|\s+am)\s+(?:already\s+)?familiar\s+with)\b",
                         re.I)


def says_knows(user_input: str | None) -> bool:
    """True when the message has an "I (already) know" phrase."""
    return bool(user_input and _KNOW_CLAIM.search(user_input))


def _stem(name: str) -> str:
    """Normalized key with plural "s" dropped, so "text splitter" also finds "Text Splitters"."""
    return normalize_concept_key(name).rstrip("s")


def claimed_known(user_input: str | None, candidate_names: Iterable[str]) -> list[str]:
    """The concepts the student's message says they already know ("but i know text splitters nah").

    A concept counts when the message has a "know" phrase and contains the concept's name (normalized,
    plural-insensitive). Longer names win: "Semantic Chunking" is not also reported as "Chunking".
    """
    if not says_knows(user_input):
        return []
    text = "-" + normalize_concept_key(user_input) + "-"
    hits = []
    for name in dict.fromkeys(n for n in candidate_names if n):
        stem = _stem(name)
        if len(stem) >= 3 and re.search(rf"-{re.escape(stem)}s?-", text):
            hits.append(name)
    hits.sort(key=lambda n: -len(_stem(n)))
    out: list[str] = []
    for n in hits:
        if not any(_stem(n) in _stem(longer) for longer in out):
            out.append(n)
    return out


def claim_block(claimed: Sequence[str], known_names: Sequence[str], current_concept: str | None) -> str:
    """Tutor-prompt directive for a student who says they already know ``claimed`` ('' when empty)."""
    if not claimed:
        return ""
    known = {normalize_concept_key(n) for n in known_names}
    back = f"continue with the CURRENT concept **{current_concept}**" if current_concept else "continue the lesson"
    lines = []
    for name in claimed:
        if normalize_concept_key(name) in known:
            lines.append(f"The student says they already know **{name}**, and they marked it as known. Do NOT "
                         f"explain, recap or ask a Quick Check about {name}. Agree in one sentence, then {back} "
                         "with ONE Quick Check on it.")
        else:
            lines.append(f"The student says they already know **{name}**. Do not re-teach or recap it: agree in one "
                         f"sentence and ask ONE short Quick Check on {name} so the system can confirm.")
    return "STUDENT SAYS THEY ALREADY KNOW (this overrides the CHECK RESULT's next step):\n" + "\n".join(lines)


def turn_reminder(*, stay_on: str | None, next_concept: str | None, known_names: Sequence[str],
                  claim: str = "", back_from: str | None = None, misconception: bool = False) -> str:
    """The short reminder placed after the student's message (gated teaching; '' when nothing applies).

    ``back_from``: the Quick Check was on that concept, not on the plan's current one (``stay_on``), so the
    Tutor returns to ``stay_on``. ``misconception``: the student's message holds a misconception about
    ``stay_on``, which the Tutor corrects without leaving the concept.
    """
    lines = []
    never_other = "Do NOT start or quiz any other concept, including any listed under \"Unlocks\" or \"Prerequisites\"."
    if claim:
        lines.append(claim)
    elif stay_on and misconception:
        lines.append(f"The student's message has a misconception about **{stay_on}**. Correct the specific error, "
                     f"re-explain just that part of **{stay_on}**, and end with ONE Quick Check on **{stay_on}**. "
                     + never_other)
    elif stay_on and back_from:
        lines.append(f"Do not continue with **{back_from}**. Return to the plan's current concept **{stay_on}** and "
                     f"end with ONE Quick Check on **{stay_on}**. " + never_other)
    elif stay_on:
        lines.append(f"Stay on **{stay_on}**: confirm what was right and ask ONE new Quick Check on it. Do NOT start "
                     "any other concept, including any listed under \"Unlocks\" or \"Prerequisites\".")
    elif next_concept:
        lines.append(f"If you move to a new concept, it is **{next_concept}** (from the plan), never one listed "
                     "under \"Unlocks\".")
    if known_names:
        lines.append("Never teach, recap or quiz the student on: " + ", ".join(known_names) + ".")
    if not lines:
        return ""
    return "REMINDER before you reply (from the system, follow it exactly):\n" + "\n".join(f"- {l}" for l in lines)


def quick_check_text(text: str | None) -> str:
    """The question after the reply's last "Quick Check" marker ('' when there is none)."""
    matches = list(re.finditer(r"quick\s*check", text or "", re.I))
    if not matches:
        return ""
    tail = (text or "")[matches[-1].end():].lstrip(" \t*_:-")
    lines = [l for l in tail.splitlines() if l.strip()]
    return lines[0] if lines else ""


def taught_concepts(text: str | None) -> list[str]:
    """The concept names in the reply's ``##``-``####`` headings, without "Next Concept:" or "Recap of"."""
    out = []
    for raw in _HEADING.findall(text or ""):
        name = strip_next_concept_prefix(raw.strip().strip("*_ "))
        name = _LEAD_IN.sub("", name).strip().strip("*_ ")
        if name:
            out.append(name)
    return out


def _names_in(text_key: str, names: Iterable[str]) -> list[str]:
    """The names whose (plural-insensitive) normalized form occurs as whole words in ``text_key``
    ("-"-delimited, as built by ``off_track_warnings``); longer names win over names they contain."""
    hits = [n for n in dict.fromkeys(n for n in names if n)
            if len(_stem(n)) >= 3 and re.search(rf"-{re.escape(_stem(n))}s?-", text_key)]
    hits.sort(key=lambda n: -len(_stem(n)))
    out: list[str] = []
    for n in hits:
        if not any(_stem(n) in _stem(longer) for longer in out):
            out.append(n)
    return out


def off_track_warnings(text: str | None, *, known_names: Sequence[str], catalog_names: Iterable[str],
                       current_concept: str | None, must_stay: bool,
                       check_names: Iterable[str] = (), require_quick_check: bool = False,
                       earlier_checks: Sequence[str] = (), earlier_lessons: Sequence[str] = ()) -> list[dict]:
    """Pipeline warnings for a reply that teaches a known concept, or that starts a concept other than
    ``current_concept`` while the CHECK RESULT said to stay on it (``must_stay``).

    Only headings that name a concept of the catalog count, so "### Example" never triggers a warning.
    With ``must_stay``, a Quick Check that names one of ``check_names`` (the plan's and this turn's
    concepts) other than ``current_concept``, and not the current one, is also a warning: the 2026-12-24
    live bug drifted only in the Quick Check ("...how quantum parallelism benefits..." while the plan was
    on Quantum Bits), with no heading. ``check_names`` is kept to the plan, not the whole catalog, so
    generic names of other courses ("Processes") cannot flag an on-topic check.
    ``require_quick_check`` (gated plan chats): a reply without a Quick Check is a warning too; live
    2026-12-25 a CRAG rewrite dropped the Quick Check and the next turn had nothing to grade or guard.
    ``earlier_checks`` / ``earlier_lessons`` (gated plan chats): the Quick Checks the Tutor already asked
    and its earlier replies. A Quick Check that repeats an earlier one, or a lesson that nearly duplicates an
    earlier one, is a warning (scenario bench 2026-12-25: "ok next" re-sent the identical lesson and the
    same unanswered Quick Check). A short recap under the same heading is not a repeat.
    The reply is not changed: the warnings go into the turn log for review.
    """
    known = {normalize_concept_key(n) for n in known_names}
    catalog = {normalize_concept_key(n) for n in catalog_names} | known
    current = normalize_concept_key(current_concept) if current_concept else None
    warnings, seen = [], set()
    for name in taught_concepts(text):
        key = normalize_concept_key(name)
        if key not in catalog or key in seen:
            continue
        seen.add(key)
        if key in known:
            warnings.append({"stage": "tutor_on_track",
                             "error": f"the reply teaches {name!r}, which the student marked as already known"})
        elif must_stay and current and key != current:
            warnings.append({"stage": "tutor_on_track",
                             "error": f"the reply starts {name!r} while the CHECK RESULT said to stay on "
                                      f"{current_concept!r}"})
    check = "-" + normalize_concept_key(quick_check_text(text)) + "-"
    for name in known_names:
        stem = _stem(name)
        if normalize_concept_key(name) not in seen and len(stem) >= 3 and re.search(rf"-{re.escape(stem)}s?-", check):
            warnings.append({"stage": "tutor_on_track",
                             "error": f"the Quick Check asks about {name!r}, which the student marked as already known"})
    if must_stay and current:
        named = _names_in(check, [*check_names, current_concept])
        named_keys = {normalize_concept_key(n) for n in named}
        if current not in named_keys:
            for name in named:
                key = normalize_concept_key(name)
                if key in known or key in seen:
                    continue  # already reported above (known concept / heading)
                warnings.append({"stage": "tutor_on_track",
                                 "error": f"the Quick Check asks about {name!r} while the current concept is "
                                          f"{current_concept!r}"})
    asked = quick_check_text(text)
    if require_quick_check and not asked:
        target = f" on {current_concept!r}" if current_concept else ""
        warnings.append({"stage": "tutor_on_track",
                         "error": f"the reply does not end with a Quick Check{target}"})
    if asked and any(is_repeated_check(asked, earlier) for earlier in earlier_checks):
        warnings.append({"stage": "tutor_on_track",
                         "error": "the Quick Check repeats an earlier one; ask a new question"})
    if any(is_repeated_lesson(text, earlier) for earlier in earlier_lessons):
        what = f" on {current_concept!r}" if current_concept else ""
        warnings.append({"stage": "tutor_on_track",
                         "error": f"the reply repeats an earlier lesson{what}; give a two-sentence recap instead"})
    return warnings


REPEAT_RATIO = 0.85  # difflib ratio of two normalised Quick Check questions at which one repeats the other


def is_repeated_check(question: str | None, earlier: str | None) -> bool:
    """True when ``question`` is the same Quick Check as ``earlier`` (case, punctuation and spacing ignored)."""
    import difflib

    a, b = normalize_concept_key(question or ""), normalize_concept_key(earlier or "")
    if len(a) < 12 or len(b) < 12:
        return False
    return a == b or difflib.SequenceMatcher(None, a, b).ratio() >= REPEAT_RATIO


LESSON_MIN_CHARS = 80  # a lesson body shorter than this (normalised) is a recap or a one-liner, never a repeat


def lesson_body(text: str | None) -> str:
    """The reply before its last "Quick Check" marker (the whole reply when there is none)."""
    matches = list(re.finditer(r"quick\s*check", text or "", re.I))
    return (text or "")[:matches[-1].start()] if matches else (text or "")


def is_repeated_lesson(text: str | None, earlier: str | None) -> bool:
    """True when the lesson of ``text`` nearly duplicates the lesson of ``earlier`` (REPEAT_RATIO)."""
    import difflib

    a, b = normalize_concept_key(lesson_body(text)), normalize_concept_key(lesson_body(earlier))
    if len(a) < LESSON_MIN_CHARS or len(b) < LESSON_MIN_CHARS:
        return False
    return a == b or difflib.SequenceMatcher(None, a, b, autojunk=False).ratio() >= REPEAT_RATIO
