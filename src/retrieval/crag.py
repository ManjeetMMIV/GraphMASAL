"""
CRAG — Corrective Retrieval-Augmented Generation
==================================================
Implements a lightweight self-correction loop that verifies generated answers
are grounded in the retrieved context before returning them to the student.

Flow:
  1. Tutor generates an answer from retrieved context.
  2. CRAG verifier checks: "Does this answer contain claims not supported by the context?"
  3. If hallucination detected → flag the ungrounded claims.
  4. Tutor regenerates with an explicit instruction to stay grounded.
  5. Max 1 correction cycle to keep latency acceptable (~2-3s overhead).

Reference: Yan et al., "Corrective Retrieval Augmented Generation" (2024).
"""
from __future__ import annotations

from langchain_core.messages import SystemMessage, HumanMessage

from src.agents.llm import get_chat_model


def verify_and_correct(
    question: str,
    answer: str,
    context: str,
    *,
    max_retries: int = 1,
) -> dict:
    """
    Verify that `answer` is grounded in `context`. If hallucination is detected,
    regenerate a corrected answer.
    
    Returns:
        {
            "answer": str,          # Final (possibly corrected) answer
            "was_corrected": bool,  # Whether correction was applied
            "verification": str,    # Verifier's assessment
            "error": str | None,    # Phase 4: why a step failed (verifier or corrector), else None
        }

    An LLM failure still returns the original answer, as before, but it is reported in ``error``
    instead of only in the free-text ``verification`` field, so callers can surface it.
    """
    llm = get_chat_model(temperature=0.0)

    # ── Step 1: Verify grounding ──────────────────────────────────────────
    verify_prompt = f"""You are a factual accuracy auditor. Check if the ANSWER is fully supported by the CONTEXT.

CONTEXT:
{context[:3000]}

QUESTION: {question}

ANSWER:
{answer}

Instructions:
1. Identify any claims in the ANSWER that are NOT supported by the CONTEXT.
2. If ALL claims are supported, respond with exactly: GROUNDED
3. If ANY claims are unsupported, respond with: UNGROUNDED: [list the specific unsupported claims]

Your verdict:"""

    messages = [
        SystemMessage(content="You are a precise factual auditor. Be strict — any claim not explicitly in the context is ungrounded."),
        HumanMessage(content=verify_prompt),
    ]

    try:
        verification = llm.invoke(messages).content.strip()
    except Exception as exc:
        # If verification fails, return original answer
        return {
            "answer": answer,
            "was_corrected": False,
            "verification": "Verification skipped (LLM error)",
            "error": f"verifier: {type(exc).__name__}: {exc}",
        }

    # ── Step 2: If grounded, return as-is ─────────────────────────────────
    if "GROUNDED" in verification.upper() and "UNGROUNDED" not in verification.upper():
        return {
            "answer": answer,
            "was_corrected": False,
            "verification": verification,
            "error": None,
        }

    # ── Step 3: Regenerate with correction instruction ────────────────────
    if max_retries < 1:
        return {
            "answer": answer,
            "was_corrected": False,
            "verification": verification,
            "error": None,
        }

    correction_prompt = f"""You are an expert tutor. You previously generated an answer that contained ungrounded claims.

CONTEXT (use ONLY this information):
{context[:3000]}

QUESTION: {question}

PREVIOUS ANSWER (contains errors):
{answer}

VERIFIER FEEDBACK:
{verification}

Generate a CORRECTED answer that:
1. Uses facts from the CONTEXT above.
2. Removes or corrects all ungrounded claims.
3. Synthesizes the supported concepts to answer the question clearly and directly.
4. Maintains an authoritative, educational tone.

Corrected answer:"""

    messages = [
        SystemMessage(content="You are a careful, accurate tutor. Never add information not in the context."),
        HumanMessage(content=correction_prompt),
    ]

    try:
        corrected = llm.invoke(messages).content.strip()
    except Exception as exc:
        return {
            "answer": answer,
            "was_corrected": False,
            "verification": verification,
            "error": f"corrector: {type(exc).__name__}: {exc}",
        }

    return {
        "answer": corrected,
        "was_corrected": True,
        "verification": verification,
        "error": None,
    }


# =========================================================================== #
# CRAG v2 (Phase 5)
# =========================================================================== #
# Fixes from the Phase 4 test audit (KNOWN_DATA_ISSUES C1, 85 rewrites, 0 factual fixes):
#   * The student's message is a separate, labelled input. v1 passed it as QUESTION, so the verifier
#     blamed the student's misconception on the draft (17 turns) or read it as evidence (db:33,
#     where the rewrite then endorsed the misconception).
#   * The verdict is strict JSON. Every flagged claim must quote a span of the draft; a contradicted
#     claim must also quote CONTEXT evidence. Code checks both, so a quote of the student's message,
#     a paraphrase or an invented span is dropped deterministically.
#   * Only a claim the context *contradicts* triggers a rewrite. A claim it merely does not cover
#     (thin context) keeps the draft and adds the fixed GROUNDING_NOTE: in the audit these
#     rewrites turned correct drafts into hedges and dropped the Quick Check.
#   * The rewrite must keep the Quick Check and contain no verifier vocabulary
#     (src.agents.answer_hygiene); otherwise it is rejected and the draft is kept.
# ``verify_and_correct`` above is the unchanged v1 behaviour (policy ``crag_v1``).

import difflib
import json
import os
import re
from typing import Literal, Sequence

from pydantic import BaseModel, ConfigDict, Field, ValidationError

CRAG_POLICY_ENV = "GRAPHMASAL_CRAG_POLICY"
CRAG_POLICIES = ("crag_v1", "crag_v2")
# Phase 4 behaviour stays the default until the Phase 5 dev runs justify switching.
DEFAULT_CRAG_POLICY = "crag_v1"

STUDENT_MATCH_RATIO = 0.8     # difflib ratio at which a flagged span counts as the student's own claim
MIN_SPAN_CHARS = 8            # shorter "spans" cannot be located reliably
MIN_REWRITE_RATIO = 0.5       # a rewrite shorter than half the draft is treated as a collapse
# The verifier and the corrector see only the first CONTEXT_WINDOW_CHARS characters of the context,
# so evidence is checked against exactly that window, never beyond it.
CONTEXT_WINDOW_CHARS = 3000
# A "verbatim quote" of the context must be a phrase, not a token: "protocol" proves nothing.
MIN_EVIDENCE_CHARS = 24       # normalised characters
MIN_EVIDENCE_WORDS = 4


def get_crag_policy() -> str:
    """The active CRAG policy (env ``GRAPHMASAL_CRAG_POLICY``). An unknown value fails loud."""
    policy = (os.getenv(CRAG_POLICY_ENV) or DEFAULT_CRAG_POLICY).strip()
    if policy not in CRAG_POLICIES:
        raise ValueError(f"{CRAG_POLICY_ENV}={policy!r} is not one of {CRAG_POLICIES}")
    return policy


class VerifierClaim(BaseModel):
    model_config = ConfigDict(extra="forbid")

    answer_span: str = Field(min_length=1)
    status: Literal["contradicted", "unsupported"]
    evidence: str | None = None


class VerifierVerdict(BaseModel):
    model_config = ConfigDict(extra="forbid")

    claims: list[VerifierClaim]  # required: an empty object ``{}`` is not a verdict (JSON mode can return one)


class VerdictParseError(ValueError):
    """The verifier's output is not the required JSON object."""


_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.I)


def parse_verdict(raw: str) -> VerifierVerdict:
    text = _FENCE_RE.sub("", (raw or "").strip())
    try:
        return VerifierVerdict.model_validate(json.loads(text))
    except (json.JSONDecodeError, ValidationError, TypeError) as exc:
        raise VerdictParseError(f"verifier output is not a valid verdict: {type(exc).__name__}: {str(exc)[:200]}") from exc


# Trailing text that may carry claims of its own: never stripped (the verdict would lose them).
_CLAIM_MARKERS = ('"claims"', '"answer_span"')


def parse_verdict_tolerant(raw: str) -> tuple[VerifierVerdict, str | None]:
    """``parse_verdict``, but a complete JSON verdict followed by stray text is accepted.

    Returns ``(verdict, stripped)``: ``stripped`` is the trailing text that was dropped (None when
    the output parsed as it was). Only text after one complete, schema-valid JSON object is
    dropped (e.g. the extra ``}`` of ``{"claims":[]}}``); trailing text that mentions claims, an
    output that does not start with a JSON object, and a schema mismatch still raise
    ``VerdictParseError``."""
    try:
        return parse_verdict(raw), None
    except VerdictParseError as strict_error:
        text = _FENCE_RE.sub("", (raw or "").strip())
        try:
            obj, end = json.JSONDecoder().raw_decode(text)
        except json.JSONDecodeError:
            raise strict_error from None
        trailing = text[end:].strip()
        if not trailing or any(m in trailing for m in _CLAIM_MARKERS):
            raise strict_error from None
        try:
            return VerifierVerdict.model_validate(obj), trailing
        except (ValidationError, TypeError) as exc:
            raise VerdictParseError(f"verifier output is not a valid verdict: {type(exc).__name__}: "
                                    f"{str(exc)[:200]}") from exc


def _norm(text: str | None) -> str:
    """Lower-case, drop markdown emphasis and quotes, collapse whitespace."""
    t = (text or "").lower()
    t = re.sub(r"[*_`#>\"“”‘’']", "", t)
    t = re.sub(r"[‐-―]", "-", t)
    return re.sub(r"\s+", " ", t).strip(" .,:;!?")


def _matches_student(span_n: str, student_n: str) -> bool:
    if not span_n or not student_n:
        return False
    if len(span_n) >= 15 and span_n in student_n:
        return True
    return difflib.SequenceMatcher(None, span_n, student_n).ratio() >= STUDENT_MATCH_RATIO


def context_window(context: str | None) -> str:
    """The part of the context the verifier and the corrector are shown."""
    return (context or "")[:CONTEXT_WINDOW_CHARS]


# --- Does the draft endorse the student's claim, or attribute/refute it? ---------------------- #
# Patterns run on _norm() text: lower case, apostrophes removed ("isn't" -> "isnt").
# When in doubt the claim is KEPT (the verifier's flag stands): a draft that repeats the student's
# words with no explicit attribution or refutation is treated as asserting them (the db:33 failure).
_ENDORSE_RES = (
    re.compile(r"\b(?:youre|you are)\s+(?:absolutely\s+|exactly\s+|completely\s+|quite\s+)?(?:right|correct)\b"),
    re.compile(r"\b(?:thats|that is|this is|its|it is)\s+(?:absolutely\s+|exactly\s+|completely\s+)?(?:right|correct|true)\b"),
    re.compile(r"\bas\s+you\s+(?:said|say|mentioned|noted|stated|suggested|pointed\s+out|described)\b"),
    re.compile(r"\b(?:good|great|nice)\s+(?:job|point|thinking|observation)\b"),
)
_ENDORSE_OPENERS = re.compile(r"(?:yes|yep|yeah|exactly|correct|indeed|right|absolutely|precisely)\b")
_REFUTE_RES = (
    re.compile(r"\b(?:is|are|was|were)\s+not\s+(?:quite\s+|entirely\s+|really\s+|fully\s+)?(?:correct|right|true|accurate)\b"),
    re.compile(r"\b(?:isnt|arent|wasnt|werent)\s+(?:quite\s+|entirely\s+|really\s+|fully\s+)?(?:correct|right|true|accurate)\b"),
    re.compile(r"\b(?:incorrect|inaccurate|untrue|mistaken)\b"),
    re.compile(r"\b(?:is|thats|that is|its|it is)\s+(?:false|wrong)\b"),
    re.compile(r"\bmis(?:conception|understanding|understood|take)s?\b"),
    re.compile(r"\bmyths?\b"),
    re.compile(r"\bnot\s+(?:the\s+)?case\b"),
    re.compile(r"\bcontrary\s+to\b"),
)
_ATTRIBUTE_RES = (
    re.compile(r"\byou(?:ve)?\s+(?:have\s+)?(?:seem\s+to\s+)?(?:think|thought|believe|believed|assume|assumed|"
               r"said|wrote|mentioned|stated|claimed|suggested)\b"),
    re.compile(r"\byou\s+(?:may|might|could)\s+(?:think|believe|assume|have\s+heard)\b"),
    re.compile(r"\byour\s+(?:statement|claim|idea|belief|assumption|description|understanding)\b"),
    re.compile(r"\b(?:many|some)\s+(?:students|people|learners)\s+(?:think|believe|assume|say)\b"),
    re.compile(r"\bit\s+(?:may|might|can)\s+(?:seem|sound)\b"),
)
_SENTENCE_END = re.compile(r"[.!?](?=\s)")


def _sentence_window(text: str, start: int, end: int) -> list[str]:
    """The sentence holding ``text[start:end]``, plus the sentences just before and after it."""
    ends = [m.end() for m in _SENTENCE_END.finditer(text)]
    before = [e for e in ends if e <= start]
    after = [e for e in ends if e >= end]
    s_prev = before[-2] if len(before) >= 2 else 0
    s_cur = before[-1] if before else 0
    e_cur = after[0] if after else len(text)
    e_next = after[1] if len(after) >= 2 else len(text)
    return [text[s_prev:s_cur], text[s_cur:e_cur], text[e_cur:e_next]]


def student_claim_stance(answer_n: str, span_n: str) -> str:
    """How the draft treats a span it shares with the student's message (both ``_norm``ed).

    ``"absent"``     the span is not in the draft;
    ``"endorsed"``   at least one occurrence is affirmed ("Yes, …", "You're right…", "As you said, …")
                     or carries no explicit attribution/refutation (the draft asserts it);
    ``"refuted"``    every occurrence is explicitly attributed to the student or refuted
                     ("… is not correct", "You might think …", "a common misconception"),
                     and none is affirmed.
    """
    starts = [m.start() for m in re.finditer(re.escape(span_n), answer_n)] if span_n else []
    if not starts:
        return "absent"
    for start in starts:
        window = _sentence_window(answer_n, start, start + len(span_n))
        joined = " ".join(window)
        if any(r.search(joined) for r in _ENDORSE_RES) or any(_ENDORSE_OPENERS.match(s.strip()) for s in window):
            return "endorsed"
        if not (any(r.search(joined) for r in _REFUTE_RES) or any(r.search(joined) for r in _ATTRIBUTE_RES)):
            return "endorsed"
    return "refuted"


def _evidence_n(evidence: str | None) -> str:
    # The context is fenced before the verifier sees it, which escapes '<' as '&lt;'.
    return _norm((evidence or "").replace("&lt;", "<"))


def screen_claims(verdict: VerifierVerdict, *, answer: str, student_message: str,
                  context: str) -> tuple[list[dict], list[dict]]:
    """Deterministic post-check of the verifier's claims: ``(kept, dropped)``.

    Dropped, with a reason:
      * ``too_short``: span under MIN_SPAN_CHARS characters;
      * ``student_claim``: the span is (close to) the student's message and the draft either does
        not contain it or explicitly attributes/refutes it (the bio:32 pattern). A span the draft
        *repeats as its own* (no attribution or refutation, or an explicit "yes"/"you're right") is
        kept with ``endorses_student=True``: that is the db:33 failure, the draft agreeing with
        the misconception;
      * ``not_in_answer``: the span is not in the draft (paraphrase or invention).
    A ``contradicted`` claim is kept but downgraded to ``unsupported`` (reason in ``downgraded``)
    when its evidence is missing (``no_evidence``), shorter than MIN_EVIDENCE_CHARS normalised
    characters or MIN_EVIDENCE_WORDS words (``evidence_too_short``), the student's message
    (``evidence_is_student_message``), or not a verbatim part of the first CONTEXT_WINDOW_CHARS
    characters of the context, the window the verifier saw (``evidence_not_in_context``).
    """
    answer_n, student_n = _norm(answer), _norm(student_message)
    context_n = _norm(context_window(context))
    kept: list[dict] = []
    dropped: list[dict] = []
    for claim in verdict.claims:
        span_n = _norm(claim.answer_span)
        item = {"answer_span": claim.answer_span, "status": claim.status, "evidence": claim.evidence}
        is_student = _matches_student(span_n, student_n)
        if len(span_n) < MIN_SPAN_CHARS:
            dropped.append({**item, "reason": "too_short"})
            continue
        stance = student_claim_stance(answer_n, span_n)
        if stance == "absent":
            dropped.append({**item, "reason": "student_claim" if is_student else "not_in_answer"})
            continue
        if is_student:
            if stance == "refuted":
                dropped.append({**item, "reason": "student_claim", "stance": "refuted"})
                continue
            item["endorses_student"] = True
        if claim.status == "contradicted":
            ev_n = _evidence_n(claim.evidence)
            if not ev_n:
                item = {**item, "status": "unsupported", "downgraded": "no_evidence"}
            elif len(ev_n) < MIN_EVIDENCE_CHARS or len(ev_n.split()) < MIN_EVIDENCE_WORDS:
                item = {**item, "status": "unsupported", "downgraded": "evidence_too_short"}
            elif _matches_student(ev_n, student_n) and ev_n not in context_n:
                item = {**item, "status": "unsupported", "downgraded": "evidence_is_student_message"}
            elif ev_n not in context_n:
                item = {**item, "status": "unsupported", "downgraded": "evidence_not_in_context"}
        kept.append(item)
    return kept, dropped


VERIFY_V2_SYSTEM = ("You audit a tutor's ANSWER against course CONTEXT. You output JSON only. "
                    "The STUDENT_MESSAGE is what the student wrote: it may contain misconceptions. It is never "
                    "evidence and never a claim of the ANSWER.")

VERIFY_V2_PROMPT = """{untrusted_note}

CONTEXT (course material retrieved for this turn):
{context}

STUDENT_MESSAGE (may contain a misconception; NOT evidence, NOT part of the ANSWER):
{student_message}

ANSWER (written by the tutor):
{answer}

List the factual claims made BY THE ANSWER that are a problem:
- "contradicted": the CONTEXT states something that conflicts with the claim. Quote that CONTEXT sentence in "evidence".
- "unsupported": the CONTEXT neither states nor contradicts the claim.
Rules:
- "answer_span" must be copied verbatim from the ANSWER (one sentence or less).
- When the ANSWER restates the student's misconception in order to correct it, that is NOT a claim of the ANSWER: do not list it.
- Teaching examples, analogies and the closing check question are not factual claims: do not list them.
- If nothing is a problem, return an empty list.
Return exactly: {{"claims": [{{"answer_span": "...", "status": "contradicted" | "unsupported", "evidence": "..." | null}}]}}"""

CORRECT_V2_SYSTEM = ("You are a careful tutor fixing specific factual errors in your own lesson. You never mention "
                     "course material, context, sources, verification or that the text was corrected.")

CORRECT_V2_PROMPT = """{untrusted_note}

CONTEXT (course material):
{context}

STUDENT_MESSAGE (may contain a misconception; do not adopt it):
{student_message}

LESSON:
{answer}

The following statements in the LESSON conflict with the course material:
{claims}

Rewrite the LESSON with the smallest possible change:
- Fix only the statements listed above, using the CONTEXT.
- Keep everything else word for word: headings, structure, examples and the Quick Check question.
- Do not mention the context, the course material, sources, errors, corrections or verification.
Return only the rewritten lesson."""


def _invoke_text(llm, system: str, prompt: str, **call_kwargs) -> str:
    return llm.invoke([SystemMessage(content=system), HumanMessage(content=prompt)], **call_kwargs).content.strip()


# OpenAI JSON mode for the v2 verifier: the API then only returns a syntactically valid JSON object
# (the system prompt says "JSON", as JSON mode requires). Passed per call, so the shared chat model
# and every other caller (v1 CRAG, the v2 corrector) are unchanged.
VERIFY_V2_CALL_KWARGS = {"response_format": {"type": "json_object"}}


def check_rewrite(draft: str, rewrite: str, contradicted_spans: Sequence[str] = ()) -> list[str]:
    """Reasons to reject a rewrite (empty: acceptable).

    Besides meta-language, a lost Quick Check and a collapse, a rewrite that fixes nothing is
    rejected: ``unchanged`` (identical to the draft after normalisation) or
    ``contradicted_span_unchanged`` (a span flagged as contradicted is still there verbatim), so a
    no-op is never logged as ``rewritten`` / ``was_corrected=True``.
    """
    from src.agents.answer_hygiene import find_meta_language, has_quick_check

    problems = [f"meta_language:{name}" for name in find_meta_language(rewrite)]
    if has_quick_check(draft) and not has_quick_check(rewrite):
        problems.append("quick_check_dropped")
    if len(rewrite.strip()) < MIN_REWRITE_RATIO * len(draft.strip()):
        problems.append("collapsed")
    rewrite_n = _norm(rewrite)
    if rewrite_n == _norm(draft):
        problems.append("unchanged")
    elif any(_norm(span) and _norm(span) in rewrite_n for span in contradicted_spans):
        problems.append("contradicted_span_unchanged")
    return problems


def verify_and_correct_v2(student_message: str, answer: str, context: str, *, max_retries: int = 1) -> dict:
    """CRAG v2. Returns v1's keys plus Phase 5 detail.

    ``answer`` is the final text; ``was_corrected`` is True only when a contradicted claim was fixed
    by an accepted rewrite. ``note_added`` marks the GROUNDING_NOTE path. ``error`` reports a verifier
    or corrector failure (the draft is kept), as in v1. ``rewrite_rejected`` lists why a rewrite was
    discarded (also reported in ``error`` so the caller surfaces it as a pipeline warning).
    """
    from src.agents.answer_hygiene import GROUNDING_NOTE, find_meta_language
    from src.agents.guardrails import UNTRUSTED_NOTE, fence_untrusted

    out = {"answer": answer, "was_corrected": False, "verification": None, "error": None, "policy": "crag_v2",
           "claims_kept": [], "claims_dropped": [], "decision": None, "note_added": False,
           "rewrite_rejected": [], "draft_meta_language": find_meta_language(answer), "verifier_repair": None}
    llm = get_chat_model(temperature=0.0)
    ctx = fence_untrusted(context_window(context), "knowledge_graph_retrieval")
    student = fence_untrusted(student_message, "student_message")

    try:
        raw = _invoke_text(llm, VERIFY_V2_SYSTEM, VERIFY_V2_PROMPT.format(
            untrusted_note=UNTRUSTED_NOTE, context=ctx, student_message=student, answer=answer),
            **VERIFY_V2_CALL_KWARGS)
    except Exception as exc:
        out.update(verification="Verification skipped (LLM error)", error=f"verifier: {type(exc).__name__}: {exc}",
                   decision="verifier_error")
        return out
    out["verification"] = raw
    try:
        verdict, stripped = parse_verdict_tolerant(raw)
    except VerdictParseError as exc:
        out.update(error=f"verifier: {exc}", decision="verifier_error")
        return out
    if stripped is not None:
        from src.agents.guardrails import report_pipeline_warning

        out["verifier_repair"] = f"stripped {len(stripped)} trailing character(s) after the JSON verdict: {stripped[:80]!r}"
        report_pipeline_warning("crag", f"verifier: {out['verifier_repair']}")

    # Evidence is checked against the same window the verifier saw (screen_claims truncates too).
    kept, dropped = screen_claims(verdict, answer=answer, student_message=student_message,
                                  context=context_window(context))
    out["claims_kept"], out["claims_dropped"] = kept, dropped
    contradicted = [c for c in kept if c["status"] == "contradicted"]

    if not kept:
        out["decision"] = "grounded"
        return out
    if not contradicted or max_retries < 1:
        out.update(answer=answer + GROUNDING_NOTE, note_added=True, decision="note")
        return out

    claims_txt = "\n".join(f'- "{c["answer_span"]}" (course material: "{c["evidence"]}")' for c in contradicted)
    try:
        rewrite = _invoke_text(llm, CORRECT_V2_SYSTEM, CORRECT_V2_PROMPT.format(
            untrusted_note=UNTRUSTED_NOTE, context=ctx, student_message=student, answer=answer, claims=claims_txt))
    except Exception as exc:
        out.update(answer=answer + GROUNDING_NOTE, note_added=True, decision="corrector_error",
                   error=f"corrector: {type(exc).__name__}: {exc}")
        return out

    problems = check_rewrite(answer, rewrite, [c["answer_span"] for c in contradicted])
    if problems:
        out.update(answer=answer + GROUNDING_NOTE, note_added=True, decision="rewrite_rejected",
                   rewrite_rejected=problems, error=f"corrector: rewrite rejected ({', '.join(problems)})")
        return out
    out.update(answer=rewrite, was_corrected=True, decision="rewritten")
    return out
