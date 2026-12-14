"""public/js/sse_parser.js, run under node: events encoded by sse-starlette (CRLF) must come out
intact however the network splits the stream, even in the middle of a CRLF. Skipped if node is
not installed."""
from __future__ import annotations

import json
import random
import shutil
import subprocess
from pathlib import Path

import pytest
from sse_starlette.sse import ServerSentEvent

from src.api.streaming import sse

REPO = Path(__file__).resolve().parents[1]
PARSER = REPO / "public" / "js" / "sse_parser.js"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")

HARNESS = """
const fs = require('fs');
const { createSseParser } = require(process.argv[2]);
const cases = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
const out = cases.map((chunks) => {
    const events = [];
    const parser = createSseParser((type, data) => events.push([type, data]));
    chunks.forEach((c) => parser.push(c));
    parser.end();
    return events;
});
process.stdout.write(JSON.stringify(out));
"""


def encode(ev: dict) -> str:
    return ServerSentEvent(data=ev["data"], event=ev["event"]).encode().decode("utf-8")


EVENTS = [
    sse("node_update", {"node": "Router", "state": {"route": "retrieve", "route_meta": {"tier": 1}}}),
    sse("token", {"delta": "Back", "i": 0}),
    sse("token", {"delta": "prop — éè \U0001f600", "i": 1}),
    sse("token", {"delta": "line one\nline two\r\n", "i": 2}),
    sse("message", {"content": "Final answer", "replaces_draft": True, "crag_corrected": False}),
    sse("turn_meta", {"timing": {"ttft_ms": 12.5, "total_ms": None}}),
    sse("done", {}),
]
STREAM = encode(EVENTS[0]) + ": ping\r\n\r\n" + "".join(encode(e) for e in EVENTS[1:])
EXPECTED = [[e["event"], e["data"]] for e in EVENTS]


def run_node(cases: list[list[str]], tmp_path: Path) -> list:
    harness, data = tmp_path / "harness.js", tmp_path / "cases.json"
    harness.write_text(HARNESS, encoding="utf-8")
    data.write_text(json.dumps(cases), encoding="utf-8")
    proc = subprocess.run([NODE, str(harness), str(PARSER), str(data)], capture_output=True, text=True,
                          encoding="utf-8", timeout=120)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_every_split_of_the_stream_parses_identically(tmp_path):
    rng = random.Random(42)
    cases = [[STREAM], list(STREAM)]                                             # whole, and one char per chunk
    cases += [[STREAM[:i], STREAM[i:]] for i in range(1, len(STREAM))]            # every 2-way split
    for _ in range(300):                                                         # random 3-way splits
        i, j = sorted(rng.sample(range(1, len(STREAM)), 2))
        cases.append([STREAM[:i], STREAM[i:j], STREAM[j:]])
    assert "\r\n" in STREAM and any(c[0].endswith("\r") for c in cases[2:])       # CRLF really is split
    results = run_node(cases, tmp_path)
    assert results[0] == EXPECTED
    bad = [k for k, r in enumerate(results) if r != EXPECTED]
    assert bad == []
    assert [json.loads(d) for _, d in results[0]] == [json.loads(e["data"]) for e in EVENTS]


def test_line_endings_and_multiline_data(tmp_path):
    lf = "event: a\ndata: 1\n\n"
    cr = "event: b\rdata: 2\r\r"
    multi = encode({"event": "c", "data": "x\ny"})
    no_trailing_blank = "event: d\r\ndata: 4"                                    # flushed by end()
    results = run_node([[lf + cr + multi + no_trailing_blank], [": only a comment\r\n\r\n"]], tmp_path)
    assert results == [[["a", "1"], ["b", "2"], ["c", "x\ny"], ["d", "4"]], []]


def test_the_page_loads_the_parser_before_app_js():
    html = (REPO / "src" / "ui" / "templates" / "index.html").read_text(encoding="utf-8")
    assert html.index("/static/js/sse_parser.js") < html.index("/static/js/app.js")
    assert "createSseParser(" in (REPO / "public" / "js" / "app.js").read_text(encoding="utf-8")


@pytest.mark.parametrize("script", ["sse_parser.js", "app.js"])
def test_scripts_parse(script):
    proc = subprocess.run([NODE, "--check", str(REPO / "public" / "js" / script)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
