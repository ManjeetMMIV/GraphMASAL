"""
Continuation detection for plan chats (src.agents.turn_intent).

Regression (live 2026-12-25): "ok next" was not an exact member of ``CONTINUATION_SIGNALS``, so the Tutor
searched for the text "ok next" and taught the built-in TCP concept in a quantum-computing PDF chat.
"""
from __future__ import annotations

import pytest

from src.agents import router_v2, turn_intent
from src.agents.router_v2 import CONTINUATION_SIGNALS


def test_regression_ok_next_is_a_continuation():
    assert turn_intent.is_continuation("ok next")
    assert not router_v2.is_continuation("ok next")  # the router keeps its measured exact-match rule


@pytest.mark.parametrize("phrase", sorted(CONTINUATION_SIGNALS))
def test_every_exact_signal_is_still_a_continuation(phrase):
    assert turn_intent.is_continuation(phrase)
    assert turn_intent.is_continuation(f"  {phrase.upper()}  ")


@pytest.mark.parametrize("text", [
    "ok next", "Ok, next!", "next please", "ok let's continue", "Let\u2019s continue", "can we move on",
    "yes 👍", "go on", "next topic please", "got it, next", "makes sense", "sounds good", "ok go ahead",
    "what's next?", "i'm ready", "continue please", "Yes!!!", "okay, let's go",
])
def test_short_go_on_messages_are_continuations(text):
    assert turn_intent.is_continuation(text)


@pytest.mark.parametrize("text", [
    "next is superposition?", "ok what is a qubit", "what is it", "", "   ", "no", "?",
    "ok ok ok ok ok ok ok",                      # longer than MAX_CONTINUATION_TOKENS
    "Qubits can be 0 and 1 at once", "can we do teleportation next", "please explain measurement",
    "i don't understand",                        # "don't" is not in the vocabulary: a reply, not a go-on
])
def test_questions_and_answers_are_not_continuations(text):
    assert not turn_intent.is_continuation(text)


def test_tokens_drop_punctuation_emoji_and_curly_apostrophes():
    assert turn_intent.tokens("Let\u2019s go!! 🚀 'ok'") == ["let's", "go", "ok"]


def test_policy_default_values_and_failure(monkeypatch):
    monkeypatch.delenv(turn_intent.PLAN_CHAT_POLICY_ENV, raising=False)
    assert turn_intent.get_plan_chat_policy() == "v2"
    monkeypatch.setenv(turn_intent.PLAN_CHAT_POLICY_ENV, " V1 ")
    assert turn_intent.get_plan_chat_policy() == "v1"
    monkeypatch.setenv(turn_intent.PLAN_CHAT_POLICY_ENV, "v3")
    with pytest.raises(ValueError, match="GRAPHMASAL_PLAN_CHAT_POLICY"):
        turn_intent.get_plan_chat_policy()


def test_the_policy_is_validated_with_the_other_turn_policies(monkeypatch):
    from src.agents import workflow

    monkeypatch.setenv(turn_intent.PLAN_CHAT_POLICY_ENV, "v1")
    assert workflow.validate_turn_policies()["plan_chat"] == "v1"
    monkeypatch.setenv(turn_intent.PLAN_CHAT_POLICY_ENV, "bogus")
    with pytest.raises(ValueError):
        workflow.validate_turn_policies()
