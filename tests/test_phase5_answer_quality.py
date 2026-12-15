"""Phase 5: answer hygiene, CRAG v2, the retrieval gate and the video-heading fix (offline).

Fixture texts are synthetic or quote the val-smoke phrases recorded in KNOWN_DATA_ISSUES C1
(net:1, net:26, db:40, bio:32). Texts from the Phase 4 router *test* split are never used here:
that split was read during the Phase 5 audit and is not reused for Phase 5 development.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage

from phase4_helpers import FakeLLM, live_catalog
from src.agents import answer_hygiene as hy
from src.retrieval import crag
from src.retrieval import tutor_retrieval as tr

# --------------------------------------------------------------------------- #
# Meta-language detector
# --------------------------------------------------------------------------- #

LEAKS = [
    "However, the CONTEXT does not provide specific examples of persistent connections.",   # net:1 (val)
    "The cipher suite negotiation is not detailed in the context provided.",               # net:26 (val)
    "The CLOCK hand position is not provided in the CONTEXT.",                              # db:40 (val)
    "This explanation accurately reflects the concept without making unsupported claims.",  # bio:32 (val)
    "The provided context does not include information about inodes.",
    "Therefore, I cannot provide a detailed answer based on the available information.",
    "The context only covers database storage concepts.",
    "Based solely on the provided context, the answer is incomplete.",
    "Here is the corrected answer:",
]
CLEAN = [
    "Your understanding of encapsulation in the context of network layers needs a small correction.",
    "### Context Switch\n**What it is:** saving the registers of one process and loading another's.",
    "A context switch saves the program counter. In this context, 'state' means the CPU registers.",
    "The verifying party checks the signature with the sender's public key.",
    "*Quick Check:* What does the TLB cache?",
]


@pytest.mark.parametrize("text", LEAKS)
def test_meta_language_is_detected(text):
    assert hy.has_meta_language(text), text


@pytest.mark.parametrize("text", CLEAN)
def test_ordinary_uses_of_context_are_not_flagged(text):
    assert hy.find_meta_language(text) == [], text


# --------------------------------------------------------------------------- #
# Video topic
# --------------------------------------------------------------------------- #

def test_a_generic_last_heading_no_longer_names_the_video():
    text = "### Broadcasting in NumPy\n**What it is:** ...\n### Example:\nAdd a bias vector..."
    assert hy.h3_headings(text)[-1] == "Example:"                 # v1 would search YouTube for "Example:"
    assert hy.pick_video_concept(text) == "Broadcasting in NumPy"


@pytest.mark.parametrize("heading", ["Example:", "Quick Check:", "Quick check", "**Summary**", "Conclusion",
                                     "Key Points", "1. Explanation", "", "Concept:"])
def test_generic_headings(heading):
    assert hy.is_generic_heading(heading)


def test_topic_order_plan_then_heading_then_retrieved():
    text = "### Concept: Dropout\nbody\n### Quick Check:\nq?"
    assert hy.pick_video_concept(text, plan_concept="Regularization") == "Regularization"
    assert hy.pick_video_concept(text, retrieved_concepts=["Other"]) == "Dropout"
    assert hy.pick_video_concept("### Example:\nx", retrieved_concepts=["Spliceosomes"]) == "Spliceosomes"
    assert hy.pick_video_concept("### Summary\nx") is None
    assert hy.pick_video_concept("no headings at all", plan_concept="X") is None   # v1 trigger kept


@pytest.mark.parametrize("heading,expected", [
    ("Next Concept: Multimodal RAG", "Multimodal RAG"),       # went into the YouTube search verbatim
    ("**New Topic — Vector Databases**", "Vector Databases"),
    ("Current concept: OCR Integration", "OCR Integration"),
    ("Concept 2: Tesseract", "Tesseract"),
    ("Next Steps", "Next Steps"),                              # not a prefix: no colon
])
def test_clean_heading_strips_next_concept_style_prefixes(heading, expected):
    assert hy.clean_heading(heading) == expected


VIDEO_BLOCK = ("\n\n---\n**\U0001f4fa Suggested Videos** *(click to search on YouTube)*\n"
               "- [\U0001f3a5 Agentic Chunking — Tutorial](https://www.youtube.com/results?search_query=Agentic+Chunking+tutorial+explained)\n"
               "- [\U0001f3ac Agentic Chunking — Visual Explanation](https://www.youtube.com/results?search_query=Agentic+Chunking+visual)")


def test_strip_video_blocks_removes_every_block_and_keeps_the_lesson():
    lesson = "### Agentic Chunking\n**What it is:** ...\n**---**\n*Quick Check:* What is its primary focus?"
    assert hy.strip_video_blocks(lesson + VIDEO_BLOCK + VIDEO_BLOCK) == lesson      # the doubled block seen live
    assert hy.strip_video_blocks(lesson) == lesson
    assert hy.strip_video_blocks("") == "" and hy.strip_video_blocks(None) == ""
    # A block in the middle goes; the text after it stays.
    assert hy.strip_video_blocks("Intro" + VIDEO_BLOCK + "\n\n*Quick Check:* Why?") == "Intro\n\n*Quick Check:* Why?"
    # Ordinary links and a horizontal rule are not touched.
    other = "See [docs](https://example.com).\n\n---\nMore text."
    assert hy.strip_video_blocks(other) == other


def test_abstention_message_lists_subjects_and_has_no_meta_language():
    msg = hy.abstention_message(["Quantum Computing", "Database Systems", "Database Systems", None])
    assert "Database Systems, Quantum Computing" in msg
    assert not hy.has_meta_language(msg) and not hy.has_meta_language(hy.GROUNDING_NOTE)
    assert "your enrolled subjects" in hy.abstention_message([])


# --------------------------------------------------------------------------- #
# CRAG v2: claim screening
# --------------------------------------------------------------------------- #

STUDENT = "One single codon can randomly code for four different amino acids."
DRAFT = ("It seems there is a misunderstanding. One single codon can randomly code for four different amino "
         "acids is not correct: each codon specifies exactly one amino acid, although several codons can "
         "code for the same amino acid.\n*Quick Check:* How many amino acids can one codon specify?")
CONTEXT = "The genetic code is degenerate: several codons can specify the same amino acid. Each codon specifies one amino acid."


def verdict(*claims):
    return crag.VerifierVerdict.model_validate({"claims": list(claims)})


def test_the_students_claim_is_not_blamed_on_the_answer():
    # bio:32 pattern: the verifier lists the student's misconception as an unsupported claim of the answer.
    kept, dropped = crag.screen_claims(
        verdict({"answer_span": "one single codon can randomly code for four different amino acids",
                 "status": "unsupported"}),
        answer=DRAFT, student_message=STUDENT, context=CONTEXT)
    assert kept == [] and dropped[0]["reason"] == "student_claim"


def test_spans_not_in_the_answer_are_dropped():
    kept, dropped = crag.screen_claims(
        verdict({"answer_span": "codons are read in pairs", "status": "unsupported"},
                {"answer_span": "ok", "status": "unsupported"}),
        answer=DRAFT, student_message=STUDENT, context=CONTEXT)
    assert kept == [] and [d["reason"] for d in dropped] == ["not_in_answer", "too_short"]


def test_student_message_cannot_serve_as_contradicting_evidence():
    # db:33 pattern: the verifier cites the student's claim as if it were course material.
    student = "Frame pinning in the buffer pool means permanently locking a page into RAM so it can never be unpinned."
    draft = "Frame pinning temporarily prevents the buffer pool manager from evicting a page while it is in use."
    kept, _ = crag.screen_claims(
        verdict({"answer_span": "Frame pinning temporarily prevents the buffer pool manager from evicting a page",
                 "status": "contradicted",
                 "evidence": "frame pinning means permanently locking a page into RAM so it can never be unpinned"}),
        answer=draft, student_message=student, context="Buffer pool array of in-memory frames, pin count, dirty pages.")
    assert kept[0]["status"] == "unsupported" and kept[0]["downgraded"] == "evidence_is_student_message"


def test_contradictions_need_evidence_from_the_context():
    draft = "Each codon specifies two amino acids. More text here."
    base = {"answer_span": "Each codon specifies two amino acids", "status": "contradicted"}
    kept, _ = crag.screen_claims(verdict({**base, "evidence": "Each codon specifies one amino acid."}),
                                 answer=draft, student_message="?", context=CONTEXT)
    assert kept[0]["status"] == "contradicted" and "downgraded" not in kept[0]
    for evidence, reason in ((None, "no_evidence"), ("Codons are sometimes read backwards.", "evidence_not_in_context")):
        kept, _ = crag.screen_claims(verdict({**base, "evidence": evidence}), answer=draft, student_message="?",
                                     context=CONTEXT)
        assert kept[0]["downgraded"] == reason


def test_markdown_emphasis_does_not_hide_a_span():
    kept, _ = crag.screen_claims(verdict({"answer_span": "each codon specifies exactly one amino acid",
                                          "status": "unsupported"}),
                                 answer="**Each codon** specifies *exactly* one amino acid.", student_message="?",
                                 context="")
    assert len(kept) == 1


# --------------------------------------------------------------------------- #
# CRAG v2: end to end with a fake LLM
# --------------------------------------------------------------------------- #

@pytest.fixture
def crag_llm(monkeypatch):
    def install(responses):
        llm = FakeLLM(responses)
        monkeypatch.setattr(crag, "get_chat_model", lambda **kw: llm)
        return llm
    return install


def V(*claims):
    return json.dumps({"claims": list(claims)})


def test_grounded_keeps_the_draft(crag_llm):
    llm = crag_llm([V()])
    out = crag.verify_and_correct_v2(STUDENT, DRAFT, CONTEXT)
    assert out["answer"] == DRAFT and not out["was_corrected"] and out["decision"] == "grounded"
    assert len(llm.calls) == 1


def test_student_claim_only_verdict_counts_as_grounded(crag_llm):
    crag_llm([V({"answer_span": STUDENT, "status": "unsupported"})])
    out = crag.verify_and_correct_v2(STUDENT, DRAFT, CONTEXT)
    assert out["decision"] == "grounded" and out["answer"] == DRAFT
    assert out["claims_dropped"][0]["reason"] == "student_claim"


def test_unsupported_only_adds_the_note_and_never_rewrites(crag_llm):
    llm = crag_llm([V({"answer_span": "several codons can code for the same amino acid", "status": "unsupported"})])
    out = crag.verify_and_correct_v2(STUDENT, DRAFT, "thin context")
    assert out["answer"] == DRAFT + hy.GROUNDING_NOTE and out["note_added"] and not out["was_corrected"]
    assert out["answer"].startswith(DRAFT) and hy.has_quick_check(out["answer"])
    assert len(llm.calls) == 1                                    # no corrector call


CONTRA = {"answer_span": "each codon specifies exactly one amino acid", "status": "contradicted",
          "evidence": "Each codon specifies one amino acid."}


def test_an_acceptable_rewrite_replaces_the_draft(crag_llm):
    fixed = DRAFT.replace("exactly one", "one")
    llm = crag_llm([V(CONTRA), fixed])
    out = crag.verify_and_correct_v2(STUDENT, DRAFT, CONTEXT)
    assert out["was_corrected"] and out["answer"] == fixed and out["decision"] == "rewritten"
    corrector_prompt = llm.calls[1][1].content
    assert "each codon specifies exactly one amino acid" in corrector_prompt and "untrusted_data" in corrector_prompt


@pytest.mark.parametrize("rewrite, problem", [
    (DRAFT + "\nThe provided context does not mention this.", "meta_language"),
    (DRAFT.split("*Quick Check:*")[0] + " " * 10 + "x" * 40, "quick_check_dropped"),
    ("Short.", "collapsed"),
])
def test_a_bad_rewrite_is_rejected_and_the_draft_kept(crag_llm, rewrite, problem):
    crag_llm([V(CONTRA), rewrite])
    out = crag.verify_and_correct_v2(STUDENT, DRAFT, CONTEXT)
    assert not out["was_corrected"] and out["answer"] == DRAFT + hy.GROUNDING_NOTE
    assert any(p.startswith(problem) for p in out["rewrite_rejected"])
    assert out["error"].startswith("corrector: rewrite rejected")


def test_malformed_verdict_and_llm_errors_keep_the_draft(crag_llm, monkeypatch):
    crag_llm(["UNGROUNDED: everything"])
    out = crag.verify_and_correct_v2(STUDENT, DRAFT, CONTEXT)
    assert out["answer"] == DRAFT and out["error"].startswith("verifier:") and out["decision"] == "verifier_error"
    crag_llm(["```json\n" + V() + "\n```"])                         # fenced JSON is accepted
    assert crag.verify_and_correct_v2(STUDENT, DRAFT, CONTEXT)["decision"] == "grounded"

    class Down:
        def invoke(self, messages, **kwargs):
            raise TimeoutError("down")
    monkeypatch.setattr(crag, "get_chat_model", lambda **kw: Down())
    out = crag.verify_and_correct_v2(STUDENT, DRAFT, CONTEXT)
    assert out["answer"] == DRAFT and out["error"] == "verifier: TimeoutError: down"


# The exact verifier output of p5:bio:r:07 in phase5_ablation-20261214-181508-44c0e84-s42 (phase5_policy):
# a valid empty verdict followed by one stray closing brace -> JSONDecodeError "Extra data".
BIO_R07_RAW = '{"claims":[]}}'


def test_bio_r07_payload_fails_strict_parsing_but_is_repaired():
    with pytest.raises(crag.VerdictParseError, match="Extra data"):
        crag.parse_verdict(BIO_R07_RAW)
    verdict, stripped = crag.parse_verdict_tolerant(BIO_R07_RAW)
    assert verdict.claims == [] and stripped == "}"
    assert crag.parse_verdict_tolerant(V()) == (crag.VerifierVerdict(claims=[]), None)
    assert crag.parse_verdict_tolerant(V() + "\n\n")[1] is None           # whitespace is not a repair


def test_bio_r07_payload_end_to_end_is_grounded_with_a_pipeline_warning(crag_llm):
    from src.agents.guardrails import collect_pipeline_warnings

    crag_llm([BIO_R07_RAW])
    with collect_pipeline_warnings() as warnings:
        out = crag.verify_and_correct_v2(STUDENT, DRAFT, CONTEXT)
    assert out["decision"] == "grounded" and out["error"] is None and out["answer"] == DRAFT
    assert out["verification"] == BIO_R07_RAW and "'}'" in out["verifier_repair"]
    assert warnings == [{"stage": "crag", "error": "verifier: " + out["verifier_repair"]}]


@pytest.mark.parametrize("raw", [
    '{"claims":[',                                                         # truncated JSON
    'Sure! {"claims": []}',                                                # prose before the object
    '{}',                                                                  # missing the required "claims"
    '{}}',                                                                 # ... also after a repair
    '{"claims": "none"}',                                                  # wrong type
    '{"claims": [], "verdict": "ok"}',                                     # unknown field
    '{"claims": []} {"claims": [{"answer_span": "x y z", "status": "unsupported"}]}',  # trailing claims
    '[{"claims": []}]',                                                    # not an object
])
def test_genuinely_invalid_verdicts_still_fail_to_verifier_error(crag_llm, raw):
    with pytest.raises(crag.VerdictParseError):
        crag.parse_verdict_tolerant(raw)
    crag_llm([raw])
    out = crag.verify_and_correct_v2(STUDENT, DRAFT, CONTEXT)
    assert out["decision"] == "verifier_error" and out["error"].startswith("verifier:") and out["answer"] == DRAFT
    assert out["verifier_repair"] is None


def test_v2_verifier_uses_json_mode_and_the_corrector_and_v1_do_not(monkeypatch):
    seen = []

    class Recorder(FakeLLM):
        def invoke(self, messages, config=None, **kwargs):
            seen.append(kwargs)
            return super().invoke(messages, config)

    fixed = DRAFT.replace("exactly one", "one")
    monkeypatch.setattr(crag, "get_chat_model", lambda **kw: Recorder([V(CONTRA), fixed]))
    assert crag.verify_and_correct_v2(STUDENT, DRAFT, CONTEXT)["decision"] == "rewritten"
    assert seen == [{"response_format": {"type": "json_object"}}, {}]   # verifier, then corrector
    seen.clear()
    monkeypatch.setattr(crag, "get_chat_model", lambda **kw: Recorder(["GROUNDED"] * 3))
    crag.verify_and_correct(question="q", answer=DRAFT, context=CONTEXT, max_retries=1)
    assert seen and all(kw == {} for kw in seen)                         # crag_v1 unchanged


def test_the_verifier_sees_the_student_message_as_a_separate_untrusted_input(crag_llm):
    llm = crag_llm([V()])
    crag.verify_and_correct_v2(STUDENT, DRAFT, CONTEXT)
    prompt = llm.calls[0][1].content
    assert 'source="student_message"' in prompt and 'source="knowledge_graph_retrieval"' in prompt
    assert "QUESTION:" not in prompt


def test_policy_flag(monkeypatch):
    monkeypatch.delenv(crag.CRAG_POLICY_ENV, raising=False)
    assert crag.get_crag_policy() == "crag_v1"
    monkeypatch.setenv(crag.CRAG_POLICY_ENV, "crag_v3")
    with pytest.raises(ValueError):
        crag.get_crag_policy()


# --------------------------------------------------------------------------- #
# Retrieval v2: domain coherence and the gate
# --------------------------------------------------------------------------- #

class FakeConn:
    def __init__(self, domains, chunks, fail=()):
        self.domains, self.chunks, self.fail, self.calls = domains, chunks, set(fail), []

    def query(self, q, params=None):
        self.calls.append((q, params))
        if "c.domain AS domain" in q and "UNWIND" in q:
            return None if "domains" in self.fail else [{"id": i, "domain": self.domains.get(i)} for i in params["ids"]]
        if "vector.similarity.cosine" in q:
            assert "queryNodes" not in q                      # exact in-domain scoring, no global top-k
            if "chunks" in self.fail:
                return None
            if "empty" in self.fail:
                return []
            return [c for c in self.chunks if c["domain"] == params["domain"]][: params["limit"]]
        if "DISTINCT c.domain" in q:
            return [{"domain": d} for d in sorted(set(self.domains.values()))]
        raise AssertionError(q)


def results(*ids):
    return [{"concept_id": i, "concept": i.upper(), "description": f"about {i}", "mastery": 0.0,
             "hybrid_score": 0.5, "graph_neighborhood": {}} for i in ids]


RETRIEVER = SimpleNamespace(retrieve=lambda q, s, top_k=3: results("net-udp", "db-buffer", "net-tcp"))
DOMAINS = {"net-udp": "Computer Networks", "net-tcp": "Computer Networks", "db-buffer": "Database Systems"}
CHUNKS = [{"id": "n1", "content": "UDP header has four fields.", "domain": "Computer Networks", "score": 0.7},
          {"id": "n2", "content": "TCP uses a 3-way handshake.", "domain": "Computer Networks", "score": 0.6},
          {"id": "d1", "content": "Buffer pool frames.", "domain": "Database Systems", "score": 0.9}]


def run_v2(scores, tau=0.5, **kw):
    return tr.retrieve_for_tutor_v2(FakeConn(DOMAINS, CHUNKS, kw.pop("fail", ())), "what is udp", "s",
                                    retriever=kw.pop("retriever", RETRIEVER), encode=lambda q: [0.0],
                                    scorer=lambda q, texts: scores[:len(texts)], tau_gate=tau, **kw)


def test_only_the_top_domain_is_kept_and_excerpts_come_from_it():
    out = run_v2([0.2, 0.1, 0.9, 0.3])          # cards: udp, tcp; chunks: n1, n2
    assert out.domain == "Computer Networks" and out.concept_ids == ["net-udp", "net-tcp"]
    assert out.dropped_concept_ids == ["db-buffer"] and out.chunk_ids == ["n1", "n2"]
    assert out.passed and out.gate_score == 0.9
    assert "Buffer pool" not in out.context and "UDP header has four fields." in out.context
    assert out.context.index("UDP header") < out.context.index("3-way handshake")   # ranked by score


def test_below_tau_the_turn_is_out_of_curriculum():
    out = run_v2([0.1, 0.05, 0.2, 0.1], tau=0.35)
    assert not out.passed and out.context == "" and out.gate_score == 0.2
    assert out.trace()["policy"] == "v2" and "context" not in out.trace()


def test_unenforced_gate_logs_the_score_but_passes():
    out = run_v2([0.1, 0.05, 0.2, 0.1], tau=0.35, enforce_gate=False)
    assert out.passed and out.gate_score == 0.2 and out.context


def test_lookup_failures_are_reported_not_swallowed():
    out = run_v2([0.9, 0.9, 0.9], fail=("domains",))
    assert out.domain is None and any("domain lookup failed" in w for w in out.warnings)
    out = run_v2([0.9, 0.9], fail=("chunks",))
    assert out.chunk_ids == [] and any("chunk lookup failed" in w for w in out.warnings)
    empty = run_v2([], retriever=SimpleNamespace(retrieve=lambda q, s, top_k=3: []))
    assert not empty.passed and empty.warnings == ["no concepts retrieved"]


def test_tau_gate_must_be_tuned_off_test(tmp_path, monkeypatch):
    with pytest.raises(tr.GateNotCalibratedError, match="needs a tuned tau_gate"):
        tr.load_tau_gate(tmp_path / "missing.json")
    p = tmp_path / "t.json"
    p.write_text(json.dumps({**CALIBRATION, "tuned_on": "test"}))
    with pytest.raises(tr.GateNotCalibratedError, match="never test"):
        tr.load_tau_gate(p)
    p.write_text(json.dumps(CALIBRATION))
    assert tr.load_tau_gate(p) == 0.4
    monkeypatch.setenv(tr.GATE_POLICY_ENV, "on")
    with pytest.raises(ValueError):
        tr.get_gate_policy()


def test_the_trace_collector_reaches_worker_threads():
    from langchain_core.runnables.config import ContextThreadPoolExecutor

    tr.record_retrieval(concept_ids=["ignored"])                   # no collector open: a no-op
    with tr.collect_retrieval_trace() as trace:
        with ContextThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda i: tr.record_retrieval(concept_ids=[f"c{i}"], chunk_ids=[f"k{i}", None]), range(2)))
    assert sorted(trace["concept_ids"]) == ["c0", "c1"] and sorted(trace["chunk_ids"]) == ["k0", "k1"]


def test_off_policy_enrichment_records_concept_and_chunk_ids(monkeypatch):
    import src.agents.tools as tools
    import src.retrieval.compressor as compressor

    monkeypatch.setattr(compressor, "compress_context", lambda q, t, **kw: t)
    conn = SimpleNamespace(query=lambda q, p=None: [{"content": "chunk text", "id": "pdf-net-1"}])
    with tr.collect_retrieval_trace() as trace:
        block = tools._enrich_result(conn, "q", {**results("net-udp")[0], "embedding": [0.1]})
    assert trace == {"concept_ids": ["net-udp"], "chunk_ids": ["pdf-net-1"]} and "chunk text" in block


# --------------------------------------------------------------------------- #
# Tutor integration
# --------------------------------------------------------------------------- #

@pytest.fixture
def tutor(monkeypatch):
    import src.agents.concepts as concepts
    import src.agents.tutor_agent as tutor_mod

    cat = live_catalog()
    monkeypatch.setattr(concepts, "get_active_catalog", lambda **kw: cat)
    monkeypatch.setattr(tutor_mod, "hybrid_retrieval_tool", SimpleNamespace(invoke=lambda a: "context " * 20))

    def run(answer, crag_responses, *, env=None, **state):
        for k, v in (env or {}).items():
            monkeypatch.setenv(k, v)
        llm = FakeLLM([AIMessage(content=answer)] if answer is not None else [])
        crag_llm = FakeLLM(crag_responses)
        monkeypatch.setattr(tutor_mod, "get_chat_model", lambda **kw: llm)
        monkeypatch.setattr(crag, "get_chat_model", lambda **kw: crag_llm)
        out = tutor_mod.tutor_node({"student_id": "s", "user_input": STUDENT, "chat_history": [], **state})
        return out, llm, crag_llm
    return run


V2 = {crag.CRAG_POLICY_ENV: "crag_v2"}


def test_default_policy_is_phase_4_behaviour(tutor, monkeypatch):
    monkeypatch.delenv(crag.CRAG_POLICY_ENV, raising=False)
    monkeypatch.delenv(tr.GATE_POLICY_ENV, raising=False)
    out, _, _ = tutor("### Example:\n" + "A" * 150, ["UNGROUNDED: x", "B" * 120])
    assert out["crag"] == {"checked": True, "corrected": True, "error": None, "skipped": None}
    assert out["final_response"] == "B" * 120                     # v1 rewrite, no heading -> no video
    assert out["retrieval_trace"]["policy"] == "off" and out["abstained"] is False


def test_v1_keeps_the_generic_heading_video_quirk(tutor, monkeypatch):
    monkeypatch.delenv(crag.CRAG_POLICY_ENV, raising=False)
    out, _, _ = tutor("### Broadcasting\nx\n### Example:\n" + "A" * 150, ["GROUNDED"])
    assert "search_query=Example%3A" in out["final_response"]


def test_v2_thin_context_keeps_the_draft_with_the_note_and_a_topical_video(tutor):
    draft = "### Genetic Code\n" + DRAFT + "\n### Quick Check:\nq?"
    out, _, crag_llm = tutor(draft, [V({"answer_span": "several codons can code for the same amino acid",
                                        "status": "unsupported"})], env={**V2, hy.VIDEO_LINKS_ENV: "on"})
    assert out["final_response"].startswith(draft + hy.GROUNDING_NOTE)
    assert "search_query=Genetic+Code" in out["final_response"] and "Quick+Check" not in out["final_response"]
    assert out["crag"]["policy"] == "crag_v2" and out["crag"]["note_added"] and not out["crag"]["corrected"]
    assert len(crag_llm.calls) == 1


def test_v2_repaired_verifier_output_reaches_the_tutor_pipeline_warnings(tutor):
    out, _, _ = tutor("### Example:\n" + "A" * 150, [BIO_R07_RAW], env=V2)
    assert out["crag"]["decision"] == "grounded" and out["crag"]["checked"] and not out["crag"]["error"]
    assert "'}'" in out["crag"]["verifier_repair"]
    assert {"stage": "crag", "error": "verifier: " + out["crag"]["verifier_repair"]} in out["pipeline_warnings"]


def test_v2_clean_verifier_output_adds_no_warning(tutor):
    out, _, _ = tutor("### Example:\n" + "A" * 150, [V()], env=V2)
    assert out["crag"]["verifier_repair"] is None
    assert not [w for w in out["pipeline_warnings"] if w["stage"] == "crag"]


def test_v2_never_ships_a_rewrite_with_meta_language(tutor, monkeypatch):
    import src.agents.tutor_agent as tutor_mod

    monkeypatch.setattr(tutor_mod, "hybrid_retrieval_tool", SimpleNamespace(invoke=lambda a: CONTEXT * 3))
    out, _, crag_llm = tutor(DRAFT, [V(CONTRA), DRAFT + " The CONTEXT does not provide this."], env=V2)
    assert len(crag_llm.calls) == 2                                # the rewrite was attempted
    assert not hy.has_meta_language(out["final_response"]) and out["final_response"].startswith(DRAFT)
    assert out["crag"]["decision"] == "rewrite_rejected" and not out["crag"]["corrected"]
    assert out["pipeline_warnings"][-1]["stage"] == "crag"


def test_v2_without_context_evidence_a_contradiction_only_adds_the_note(tutor):
    out, _, crag_llm = tutor(DRAFT, [V(CONTRA)], env=V2)            # fixture context lacks the evidence
    assert len(crag_llm.calls) == 1 and out["crag"]["decision"] == "note"
    assert out["crag"]["claims_kept"][0]["downgraded"] == "evidence_not_in_context"


def test_gate_abstains_without_any_llm_call(tutor, monkeypatch):
    import src.agents.tools as tools

    monkeypatch.setattr(tools, "_managed_connection", lambda: _NullCtx())
    monkeypatch.setattr(tr, "retrieve_for_tutor", lambda conn, q, s, enforce_gate: tr.TutorRetrieval(
        context="", passed=False, gate_score=0.02, tau_gate=0.35, domain="Database Systems"))
    monkeypatch.setattr(tr, "seeded_subjects", lambda conn: ["Database Systems", "Computer Networks"])
    import src.agents.tutor_agent as tutor_mod
    monkeypatch.setattr(tutor_mod, "_managed_connection", lambda: _NullCtx())
    out, llm, crag_llm = tutor(None, [], env={**V2, tr.GATE_POLICY_ENV: "v2"},
                               user_input="What is the default Linux time quantum?")
    assert out["abstained"] is True and llm.calls == [] and crag_llm.calls == []
    assert "Computer Networks, Database Systems" in out["final_response"]
    assert "Suggested Videos" not in out["final_response"]
    assert out["crag"]["skipped"] == "out of curriculum" and out["retrieval_trace"]["gate_score"] == 0.02


def test_gate_is_not_enforced_for_resolved_misconceptions(tutor, monkeypatch):
    import src.agents.tutor_agent as tutor_mod

    seen = {}

    def fake(conn, q, s, enforce_gate):
        seen["enforce"] = enforce_gate
        return tr.TutorRetrieval(context="ctx " * 30, passed=True, gate_score=0.1, tau_gate=0.35, domain="Molecular Genetics",
                                 concept_names=["The Central Dogma"])
    monkeypatch.setattr(tutor_mod, "_managed_connection", lambda: _NullCtx())
    monkeypatch.setattr(tr, "retrieve_for_tutor", fake)
    out, _, _ = tutor(DRAFT, [V()], env={**V2, tr.GATE_POLICY_ENV: "v2"},
                      misconception_detected=True, affected_concepts=["bio-central-dogma"])
    assert seen["enforce"] is False and out["abstained"] is False
    assert out["retrieval_trace"]["query_source"] == "affected_concepts"


class _NullCtx:
    def __enter__(self):
        return object()

    def __exit__(self, *a):
        return False


# =========================================================================== #
# Audit fixes (2026-12-14): endorsement vs. student claim, evidence window, no-op rewrites,
# SSE hygiene, the independent video flag and the gate's calibration and warnings
# =========================================================================== #

CALIBRATION = {"tau_gate": 0.4, "tuned_on": "dev", "calibration_run_id": "gate_calibration-20261215-000000-abc1234-s42",
               "split_hash": "ab" * 32}

# db:33 pattern, synthetic reconstruction of what KNOWN_DATA_ISSUES C1 records (the student called
# pinning "permanently locking a page into RAM"; the final answer agreed). Not the logged test text.
PIN_STUDENT = "Frame pinning in the buffer pool means permanently locking a page into RAM so it can never be unpinned."
PIN_CLAIM = "frame pinning in the buffer pool means permanently locking a page into RAM so it can never be unpinned"
PIN_DRAFT = ("### Frame Pinning\nYes, frame pinning in the buffer pool means permanently locking a page into RAM so "
             "it can never be unpinned. This keeps hot pages resident.\n*Quick Check:* Why would a DBMS pin a page?")
PIN_CONTEXT = ("The buffer pool is an array of in-memory frames. A worker pins a page while it uses it, which raises "
               "the pin count; when the worker is done it unpins the page and decrements the pin count, after which "
               "the page may be evicted.")
PIN_EVIDENCE = "when the worker is done it unpins the page and decrements the pin count"
PIN_FIXED = ("### Frame Pinning\nFrame pinning temporarily keeps a page in the buffer pool while a worker uses it; "
             "the worker unpins it afterwards, and the page can then be evicted.\n"
             "*Quick Check:* Why would a DBMS pin a page?")


@pytest.mark.parametrize("draft, stance", [
    (DRAFT, "refuted"),                                                               # bio:32: "... is not correct"
    ("You might think one single codon can randomly code for four different amino acids, but each codon "
     "specifies one amino acid.", "refuted"),                                         # attributed to the student
    ("One single codon can randomly code for four different amino acids. That is a common misconception.",
     "refuted"),                                                                      # refuted in the next sentence
    ("Yes, one single codon can randomly code for four different amino acids.", "endorsed"),
    ("You're right: one single codon can randomly code for four different amino acids.", "endorsed"),
    ("As you said, one single codon can randomly code for four different amino acids.", "endorsed"),
    ("Codons are read in triplets. One single codon can randomly code for four different amino acids, which "
     "makes the code flexible.", "endorsed"),                                         # asserted with no attribution
    ("Each codon specifies one amino acid.", "absent"),
])
def test_student_claim_stance(draft, stance):
    assert crag.student_claim_stance(crag._norm(draft), crag._norm(STUDENT)) == stance


def test_a_span_the_draft_endorses_is_kept_even_though_the_student_said_it():
    # The old order (student match before the in-draft check) dropped this as "student_claim".
    kept, dropped = crag.screen_claims(
        verdict({"answer_span": PIN_CLAIM, "status": "contradicted", "evidence": PIN_EVIDENCE}),
        answer=PIN_DRAFT, student_message=PIN_STUDENT, context=PIN_CONTEXT)
    assert dropped == [] and kept[0]["status"] == "contradicted" and kept[0]["endorses_student"] is True


def test_bio32_draft_refutes_the_students_claim_no_false_rewrite(crag_llm):
    # bio:32: the verifier blames the student's misconception on a draft that refutes it, even with
    # valid context evidence. Screened out: grounded, the draft is kept, no corrector call.
    llm = crag_llm([V({"answer_span": "One single codon can randomly code for four different amino acids",
                       "status": "contradicted", "evidence": "Each codon specifies one amino acid."})])
    out = crag.verify_and_correct_v2(STUDENT, DRAFT, CONTEXT)
    assert out["decision"] == "grounded" and out["answer"] == DRAFT and not out["was_corrected"]
    assert out["claims_dropped"][0]["reason"] == "student_claim" and out["claims_dropped"][0]["stance"] == "refuted"
    assert len(llm.calls) == 1


def test_db33_draft_agrees_with_the_students_claim_is_flagged_and_rewritten(crag_llm):
    llm = crag_llm([V({"answer_span": PIN_CLAIM, "status": "contradicted", "evidence": PIN_EVIDENCE}), PIN_FIXED])
    out = crag.verify_and_correct_v2(PIN_STUDENT, PIN_DRAFT, PIN_CONTEXT)
    assert out["decision"] == "rewritten" and out["was_corrected"] and out["answer"] == PIN_FIXED
    assert out["claims_kept"][0]["status"] == "contradicted" and out["claims_kept"][0]["endorses_student"]
    assert out["claims_dropped"] == [] and len(llm.calls) == 2
    assert "permanently locking" not in out["answer"]


@pytest.mark.parametrize("evidence", ["protocol", "Each codon specifies", "one amino acid per codon"])
def test_evidence_must_be_a_phrase_of_24_chars_and_4_words(evidence):
    # "Each codon specifies" is 3 words / 20 chars; "one amino acid per codon" is 24 chars but not in context
    draft = "Each codon specifies two amino acids. More text here."
    kept, _ = crag.screen_claims(verdict({"answer_span": "Each codon specifies two amino acids", "status": "contradicted",
                                          "evidence": evidence}),
                                 answer=draft, student_message="?", context=CONTEXT + " protocol one amino acid")
    expected = "evidence_not_in_context" if evidence == "one amino acid per codon" else "evidence_too_short"
    assert kept[0]["status"] == "unsupported" and kept[0]["downgraded"] == expected


def test_a_24_char_four_word_quote_inside_the_window_counts():
    assert len(crag._norm("each codon specifies one amino acid")) >= crag.MIN_EVIDENCE_CHARS
    kept, _ = crag.screen_claims(verdict({"answer_span": "Each codon specifies two amino acids", "status": "contradicted",
                                          "evidence": "each codon specifies one amino acid"}),
                                 answer="Each codon specifies two amino acids.", student_message="?", context=CONTEXT)
    assert kept[0]["status"] == "contradicted"


def test_evidence_beyond_the_3000_char_window_is_not_accepted(crag_llm):
    far = "TCP never retransmits lost segments in any situation"
    context = "TCP is a connection-oriented protocol with a three-way handshake. " + "filler " * 600 + far
    assert context.index(far) > crag.CONTEXT_WINDOW_CHARS
    draft = "### TCP\nTCP retransmits lost segments after a timeout.\n*Quick Check:* When does TCP retransmit?"
    claim = {"answer_span": "TCP retransmits lost segments after a timeout", "status": "contradicted", "evidence": far}
    kept, _ = crag.screen_claims(verdict(claim), answer=draft, student_message="?", context=context)
    assert kept[0]["downgraded"] == "evidence_not_in_context"
    llm = crag_llm([V(claim)])
    out = crag.verify_and_correct_v2("?", draft, context)
    assert out["decision"] == "note" and len(llm.calls) == 1               # no rewrite on unseen evidence
    assert far not in llm.calls[0][1].content                               # the verifier never saw it


def test_identical_or_span_preserving_rewrites_are_rejected():
    span = "each codon specifies exactly one amino acid"
    assert crag.check_rewrite(DRAFT, DRAFT, [span]) == ["unchanged"]
    assert crag.check_rewrite(DRAFT, DRAFT.replace("Quick Check", "**Quick Check**"), [span]) == ["unchanged"]
    padded = DRAFT.replace("It seems there is a misunderstanding.", "There is a small misunderstanding here.")
    assert crag.check_rewrite(DRAFT, padded, [span]) == ["contradicted_span_unchanged"]
    assert crag.check_rewrite(DRAFT, DRAFT.replace("exactly one", "one"), [span]) == []


@pytest.mark.parametrize("rewrite, problem", [(DRAFT, "unchanged"),
                                              (DRAFT.replace("It seems", "It looks like"), "contradicted_span_unchanged")])
def test_a_no_op_rewrite_is_never_logged_as_rewritten(crag_llm, rewrite, problem):
    crag_llm([V(CONTRA), rewrite])
    out = crag.verify_and_correct_v2(STUDENT, DRAFT, CONTEXT)
    assert not out["was_corrected"] and out["decision"] == "rewrite_rejected"
    assert out["rewrite_rejected"] == [problem] and out["answer"] == DRAFT + hy.GROUNDING_NOTE


# --- SSE hygiene ------------------------------------------------------------ #

def test_the_client_crag_view_has_no_verifier_prose():
    from src.api.streaming import client_crag_view

    full = {"checked": True, "corrected": False, "error": None, "skipped": None, "policy": "crag_v2",
            "decision": "note", "note_added": True, "rewrite_rejected": [], "draft_meta_language": [],
            "verification": '{"claims": [{"answer_span": "The CONTEXT does not say", "status": "unsupported"}]}',
            "claims_kept": [{"answer_span": "x" * 20, "status": "unsupported", "evidence": None, "endorses_student": True}],
            "claims_dropped": [{"answer_span": "y" * 20, "status": "unsupported", "evidence": None, "reason": "student_claim"},
                               {"answer_span": "z" * 20, "status": "unsupported", "evidence": None, "reason": "too_short"}]}
    view = client_crag_view(full)
    text = json.dumps(view)
    assert "verification" not in view and "claims_kept" not in view and "claims_dropped" not in view
    assert "CONTEXT" not in text and "x" * 20 not in text and "y" * 20 not in text
    assert view["claim_counts"] == {"kept": 1, "contradicted": 0, "unsupported": 1, "endorses_student": 1,
                                    "dropped": 2, "dropped_by_reason": {"student_claim": 1, "too_short": 1}}
    assert view["decision"] == "note" and full["verification"]               # the server-side record is untouched
    v1 = {"checked": True, "corrected": True, "error": None, "skipped": None}
    assert client_crag_view(v1) == v1 and client_crag_view(None) is None and client_crag_view({}) is None


def test_turn_meta_sends_the_view_and_the_turn_log_keeps_the_full_trace():
    from src.api.controllers.chat_controller import _logged_turn_meta
    from src.api.streaming import TurnStreamer

    streamer = TurnStreamer(graph=None, state={})
    full = {"checked": True, "corrected": False, "error": None, "skipped": None, "policy": "crag_v2",
            "decision": "grounded", "verification": '{"claims": []}', "claims_kept": [], "claims_dropped": []}
    streamer.result["crag"] = full
    streamer.turn_meta = streamer.build_turn_meta()
    assert "verification" not in streamer.turn_meta["crag"]
    assert _logged_turn_meta(streamer)["crag_trace"] == full
    streamer.result["crag"] = {"checked": True, "corrected": False, "error": None, "skipped": None}   # crag_v1
    streamer.turn_meta = streamer.build_turn_meta()
    assert _logged_turn_meta(streamer) is streamer.turn_meta and "crag_trace" not in streamer.turn_meta


# --- The video flag is independent of the CRAG policy ------------------------ #

def test_crag_v2_alone_keeps_the_phase4_video_topic(tutor, monkeypatch):
    monkeypatch.delenv(hy.VIDEO_LINKS_ENV, raising=False)
    out, _, _ = tutor("### Broadcasting\nx\n### Example:\n" + "A" * 150, [V()], env=V2)
    assert "search_query=Example%3A" in out["final_response"]


def test_the_video_flag_alone_fixes_the_topic_under_crag_v1(tutor, monkeypatch):
    monkeypatch.delenv(crag.CRAG_POLICY_ENV, raising=False)
    out, _, _ = tutor("### Broadcasting\nx\n### Example:\n" + "A" * 150, ["GROUNDED"], env={hy.VIDEO_LINKS_ENV: "on"})
    assert "search_query=Broadcasting" in out["final_response"] and "Example%3A" not in out["final_response"]
    assert out["crag"] == {"checked": True, "corrected": False, "error": None, "skipped": None}


def test_video_flag_values(monkeypatch):
    monkeypatch.delenv(hy.VIDEO_LINKS_ENV, raising=False)
    assert hy.get_video_link_policy() == "off"
    monkeypatch.setenv(hy.VIDEO_LINKS_ENV, "yes")
    with pytest.raises(ValueError):
        hy.get_video_link_policy()


# --- Gate v2: calibration file, eager validation, warnings ------------------- #

@pytest.mark.parametrize("override, match", [
    ({"tau_gate": 0.0}, "0 < tau_gate < 1"), ({"tau_gate": 1.0}, "0 < tau_gate < 1"),
    ({"tau_gate": True}, "0 < tau_gate < 1"), ({"tau_gate": "0.4"}, "0 < tau_gate < 1"),
    ({"calibration_run_id": None}, "calibration_run_id"), ({"calibration_run_id": " "}, "calibration_run_id"),
    ({"split_hash": None}, "split_hash"), ({"split_hash": "not-a-hash"}, "split_hash"),
])
def test_the_calibration_file_needs_every_field(tmp_path, override, match):
    p = tmp_path / "t.json"
    p.write_text(json.dumps({**CALIBRATION, **override}))
    with pytest.raises(tr.GateNotCalibratedError, match=match):
        tr.load_tau_gate(p)


def test_gate_config_is_validated_eagerly(tmp_path, monkeypatch):
    from src.agents import workflow

    monkeypatch.delenv(tr.GATE_POLICY_ENV, raising=False)
    assert tr.validate_gate_config() == {"policy": "off"}
    monkeypatch.setenv(tr.GATE_POLICY_ENV, "v2")
    monkeypatch.setenv(tr.GATE_THRESHOLD_ENV, str(tmp_path / "missing.json"))
    with pytest.raises(tr.GateNotCalibratedError):
        tr.validate_gate_config()
    with pytest.raises(tr.GateNotCalibratedError):
        workflow.build_graph()                                       # fails at build, not on the first turn
    p = tmp_path / "ok.json"
    p.write_text(json.dumps(CALIBRATION))
    monkeypatch.setenv(tr.GATE_THRESHOLD_ENV, str(p))
    assert workflow.validate_turn_policies()["retrieval_gate"] == {"policy": "v2", "tau_gate": 0.4}
    monkeypatch.setenv(crag.CRAG_POLICY_ENV, "crag_v9")
    with pytest.raises(ValueError):
        workflow.validate_turn_policies()


def test_the_api_server_refuses_to_start_with_an_uncalibrated_gate(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path

    repo = Path(__file__).resolve().parents[1]
    env = {**os.environ, tr.GATE_POLICY_ENV: "v2", tr.GATE_THRESHOLD_ENV: str(tmp_path / "missing.json")}
    proc = subprocess.run([sys.executable, "-c", "import src.api.server"], cwd=repo, env=env,
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode != 0 and "GateNotCalibratedError" in proc.stderr


def test_a_top_concept_without_a_domain_is_reported():
    out = run_v2([0.9, 0.9, 0.9], retriever=SimpleNamespace(retrieve=lambda q, s, top_k=3: results("x-nodomain", "net-udp")))
    assert out.domain is None and any("has no domain" in w for w in out.warnings)


def test_zero_domain_excerpts_are_reported():
    out = run_v2([0.9, 0.9], fail=("empty",))
    assert out.chunk_ids == [] and any("no course excerpts for domain 'Computer Networks'" in w for w in out.warnings)


def test_domain_excerpts_are_scored_exactly_within_the_domain():
    assert "queryNodes" not in tr.Q_DOMAIN_CHUNKS and "vector.similarity.cosine" in tr.Q_DOMAIN_CHUNKS
    assert "chunk.domain = $domain" in tr.Q_DOMAIN_CHUNKS


def test_a_short_score_list_fails_loud():
    with pytest.raises(ValueError, match="returned 3 scores for 4 candidates"):
        run_v2([0.2, 0.1, 0.9])


@pytest.mark.parametrize("heading,expected", [
    ("Next Concept: Multimodal RAG", "Multimodal RAG"),
    ("**New Topic — Vector Databases**", "Vector Databases**"),   # only the prefix goes; Phase 4 kept markdown
    ("Example:", "Example:"),                                      # the flag-off generic-title quirk is kept
    ("Next Concept:", "Next Concept:"),                             # nothing left: unchanged
])
def test_flag_off_video_topic_drops_only_a_next_concept_prefix(heading, expected):
    assert hy.strip_next_concept_prefix(heading) == expected
