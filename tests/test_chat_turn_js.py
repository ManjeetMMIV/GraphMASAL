"""public/js/chat_turn.js, run under node (audit fix #6): how a chat turn ends decides what the
bubble shows and what enters the local chat history. An SSE stream that closes with neither `done`
nor `error` is an interrupted turn: a warning is shown and the unverified draft is never committed.
Skipped if node is not installed."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
MODULE = REPO / "public" / "js" / "chat_turn.js"
APP = REPO / "public" / "js" / "app.js"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")

HARNESS = """
const fs = require('fs');
const { finalizeTurn } = require(process.argv[2]);
const cases = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
process.stdout.write(JSON.stringify(cases.map((c) => finalizeTurn(c))));
"""


def finalize(tmp_path, *cases):
    harness = tmp_path / "harness.js"
    harness.write_text(HARNESS, encoding="utf-8")
    path = tmp_path / "cases.json"
    path.write_text(json.dumps(list(cases)), encoding="utf-8")
    proc = subprocess.run([NODE, str(harness), str(MODULE), str(path)], capture_output=True, text=True,
                          encoding="utf-8", timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_a_completed_turn_commits_the_authoritative_message(tmp_path):
    (out,) = finalize(tmp_path, {"sawDone": True, "finalMessage": "Final answer", "draft": "Final ans"})
    assert out == {"status": "done", "commit": True, "assistantContent": "Final answer",
                   "displayMarkdown": "Final answer", "notice": None}


def test_a_completed_turn_without_text_keeps_the_v1_placeholder(tmp_path):
    (out,) = finalize(tmp_path, {"sawDone": True})
    assert out["status"] == "done" and out["commit"] and out["assistantContent"] == "Workflow completed."
    assert out["displayMarkdown"] == "Workflow completed with no specific output."


def test_an_interrupted_stream_with_only_a_draft_is_shown_with_a_warning_and_not_committed(tmp_path):
    (out,) = finalize(tmp_path, {"sawDone": False, "turnError": None, "finalMessage": "", "draft": "Half an ans"})
    assert out["status"] == "interrupted" and out["commit"] is False and out["assistantContent"] is None
    assert out["displayMarkdown"] == "Half an ans"
    assert "interrupted" in out["notice"] and "unverified draft" in out["notice"] and "not saved" in out["notice"]


def test_an_interrupted_stream_with_nothing_says_so(tmp_path):
    (out,) = finalize(tmp_path, {})
    assert out["status"] == "interrupted" and out["commit"] is False and out["displayMarkdown"] is None
    assert "before any answer arrived" in out["notice"]


def test_an_interrupted_stream_after_the_final_message_keeps_the_verified_answer(tmp_path):
    (out,) = finalize(tmp_path, {"finalMessage": "Checked answer", "draft": "Draft"})
    assert out["status"] == "interrupted" and out["commit"] is True and out["assistantContent"] == "Checked answer"
    assert out["displayMarkdown"] == "Checked answer" and "may not have been saved" in out["notice"]


def test_an_error_before_the_answer_commits_nothing(tmp_path):
    (out,) = finalize(tmp_path, {"turnError": "TimeoutError", "draft": "partial"})
    assert out == {"status": "error", "commit": False, "assistantContent": None, "displayMarkdown": None,
                   "notice": None}


def test_an_error_after_the_answer_keeps_it_and_notes_the_error(tmp_path):
    (out,) = finalize(tmp_path, {"turnError": "memory write failed", "finalMessage": "Answer", "draft": "Ans"})
    assert out["status"] == "error" and out["commit"] and out["assistantContent"] == "Answer"
    assert out["displayMarkdown"] == "Answer" and out["notice"] == "Error after the answer: memory write failed"


def test_app_js_commits_only_through_finalize_turn_and_renders_only_sanitized_markdown():
    """Static guard on the wiring: no direct marked.parse into the DOM, and the history commit
    uses finalizeTurn's decision (not the draft)."""
    src = APP.read_text(encoding="utf-8")
    assert "marked.parse(" not in src
    assert "finalizeTurn({ sawDone, turnError, finalMessage: fullResponse, draft })" in src
    assert "content: fullResponse || draft" not in src
    assert src.count("state.chatHistory.push({ role: 'assistant'") == 1
    assert "content: outcome.assistantContent" in src
    index = (REPO / "src" / "ui" / "templates" / "index.html").read_text(encoding="utf-8")
    order = [index.index(s) for s in ("sse_parser.js", "safe_html.js", "chat_turn.js", "app_state.js", "/static/js/app.js?v=",
                                      "/static/js/teacher_console.js", "/static/js/student_courses.js")]
    assert order == sorted(order)
