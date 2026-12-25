"""
Turn intent for chats with an active learning plan.

Live bug (2026-12-25, a QC10th-PDF plan on "Quantum Bits"): the student typed ``ok next``. The Tutor's
continuation test is an exact match against ``CONTINUATION_SIGNALS`` ("ok" and "next" are members, "ok next"
is not), so the raw text "ok next" became the retrieval query; it matched the built-in course concept
"TCP Connection Management and Handshakes" (the ACK handshake) and the Tutor taught TCP.

``is_continuation`` accepts any short message made only of "go on" words, so "ok next", "next please",
"ok let's continue" or "can we move on" keep following the plan. It is a superset of the exact test.

``GRAPHMASAL_PLAN_CHAT_POLICY`` selects the plan-chat behaviour of the Tutor:

``v2`` (default)
    This continuation test, grade-first turn order, retrieval anchored on the plan's current concept,
    materials-only document-aware retrieval and the always-on on-track guard (``src.agents.tutor_agent``).
``v1``
    The plan-chat path as it was before (kept for ablations).

Chats without an active plan are unaffected by either value: their prompts and paths stay byte-identical.
The router keeps its own exact-match Tier-1 rule (``router_v2.is_continuation``), so the measured Phase 4
router behaviour does not change.
"""
from __future__ import annotations

import os
import re

from src.agents.router_v2 import CONTINUATION_SIGNALS

PLAN_CHAT_POLICY_ENV = "GRAPHMASAL_PLAN_CHAT_POLICY"
PLAN_CHAT_POLICIES = ("v1", "v2")
DEFAULT_PLAN_CHAT_POLICY = "v2"


def get_plan_chat_policy() -> str:
    """The active plan-chat policy; an unknown value fails loud (like the other policy flags)."""
    raw = (os.getenv(PLAN_CHAT_POLICY_ENV) or DEFAULT_PLAN_CHAT_POLICY).strip().lower()
    if raw not in PLAN_CHAT_POLICIES:
        raise ValueError(f"{PLAN_CHAT_POLICY_ENV}={raw!r} is not one of {PLAN_CHAT_POLICIES}")
    return raw


MAX_CONTINUATION_TOKENS = 6

# Words that on their own say "go on" (at least one must occur).
SIGNAL_WORDS = frozenset({
    "ok", "okay", "okk", "k", "kk", "yes", "yeah", "yep", "yup", "ya", "sure", "next", "continue",
    "proceed", "ready", "start", "begin", "go", "alright", "fine", "cool", "done", "understood",
    "understand", "got", "move", "carry", "onward", "onwards", "forward", "more", "great", "nice",
    "perfect", "good", "thanks", "thank", "makes", "sense", "clear",
})
# Words that may accompany a signal ("let's", "please", "the next topic") but never make one.
FILLER_WORDS = frozenset({
    "on", "ahead", "lets", "let's", "let", "us", "please", "pls", "plz", "it", "now", "the", "to", "a",
    "topic", "concept", "one", "part", "step", "section", "lesson", "i", "im", "i'm", "am", "we", "can",
    "could", "then", "so", "and", "sounds", "going", "keep", "that", "thats", "that's", "you", "with",
    "what", "whats", "what's", "is", "me", "teach", "show", "this", "all",
})
_VOCABULARY = SIGNAL_WORDS | FILLER_WORDS
# Anything that is not a word character or an apostrophe separates tokens (punctuation, emoji).
_SEPARATORS = re.compile(r"[^\w']+")


def tokens(text: str | None) -> list[str]:
    """Lower-case word tokens: curly apostrophes normalised, punctuation and emoji dropped."""
    norm = (text or "").lower().replace("\u2019", "'").replace("\u2018", "'")
    return [t.strip("'") for t in _SEPARATORS.split(norm) if t.strip("'")]


def is_continuation(text: str | None) -> bool:
    """True when the message only asks to go on with the lesson ("ok next", "next please", "yes").

    Every exact ``CONTINUATION_SIGNALS`` phrase is a continuation. Otherwise the message must have at most
    ``MAX_CONTINUATION_TOKENS`` tokens, all from the continuation vocabulary, at least one of them a signal
    word: "next is superposition?" or "ok what is a qubit" are questions, not continuations.
    """
    if (text or "").strip().lower() in CONTINUATION_SIGNALS:
        return True
    toks = tokens(text)
    if not toks or len(toks) > MAX_CONTINUATION_TOKENS:
        return False
    return all(t in _VOCABULARY for t in toks) and any(t in SIGNAL_WORDS for t in toks)
