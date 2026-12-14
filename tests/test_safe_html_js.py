"""public/js/safe_html.js, run under node (audit fix #7): the chat bubble's Markdown HTML is rebuilt
from an allowlist, so script-capable markup never reaches innerHTML, while ordinary Markdown output
survives. Every output is also checked with Python's HTML parser: only allowlisted tags and
attributes, no on* handler, no unsafe URL. Skipped if node is not installed."""
from __future__ import annotations

import json
import random
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
MODULE = REPO / "public" / "js" / "safe_html.js"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")

ALLOWED_TAGS = {"p", "br", "hr", "strong", "b", "em", "i", "u", "s", "del", "sup", "sub", "kbd", "code", "pre",
                "blockquote", "ul", "ol", "li", "h1", "h2", "h3", "h4", "h5", "h6", "a", "img",
                "table", "thead", "tbody", "tr", "th", "td", "span", "div"}
ALLOWED_ATTRS = {"a": {"href", "title", "rel"}, "img": {"src", "alt", "title"}, "code": {"class"}, "pre": {"class"},
                 "span": {"class"}, "th": {"align"}, "td": {"align"}, "ol": {"start"}}

HARNESS = """
const fs = require('fs');
const { sanitizeHtml, renderMarkdown } = require(process.argv[2]);
const cases = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
const fakeMarked = { parse: (md) => '<p>' + md + '</p>' };
const out = {
    sanitize: cases.sanitize.map((html) => sanitizeHtml(html)),
    render: cases.render.map((md) => renderMarkdown(md, fakeMarked)),
};
process.stdout.write(JSON.stringify(out));
"""


def run_js(tmp_path, sanitize=(), render=()):
    harness = tmp_path / "harness.js"
    harness.write_text(HARNESS, encoding="utf-8")
    cases = tmp_path / "cases.json"
    cases.write_text(json.dumps({"sanitize": list(sanitize), "render": list(render)}), encoding="utf-8")
    proc = subprocess.run([NODE, str(harness), str(MODULE), str(cases)], capture_output=True, text=True,
                          encoding="utf-8", timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


class _Audit(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.problems: list[str] = []

    def handle_starttag(self, tag, attrs):
        self._check(tag, attrs)

    def handle_startendtag(self, tag, attrs):
        self._check(tag, attrs)

    def _check(self, tag, attrs):
        if tag not in ALLOWED_TAGS:
            self.problems.append(f"tag {tag}")
        for name, value in attrs:
            if name.startswith("on") or name not in ALLOWED_ATTRS.get(tag, set()):
                self.problems.append(f"attr {tag}.{name}")
            if name in ("href", "src"):
                cleaned = re.sub(r"[\x00-\x20\x7f-\x9f]", "", value or "").lower()
                scheme = re.match(r"^([a-z][a-z0-9+.\-]*):", cleaned)
                if scheme and scheme.group(1) not in ("http", "https", "mailto"):
                    self.problems.append(f"url {value!r}")

    def handle_comment(self, data):
        self.problems.append("comment")


def audit(html: str) -> list[str]:
    a = _Audit()
    a.feed(html)
    a.close()
    return a.problems


ATTACKS = [
    "<script>alert(1)</script>after",
    "<SCRIPT SRC=//evil.example/x.js></SCRIPT>after",
    "<script>alert(1)",                                                   # unclosed: everything after is dropped
    "<iframe src='https://evil.example'></iframe>",
    "<object data='evil.swf'></object><embed src='evil.swf'>",
    "<style>body{display:none}</style>",
    "<svg><script>alert(1)</script></svg>",
    "<math><mi xlink:href='javascript:alert(1)'>x</mi></math>",
    "<img src=x onerror=alert(1)>",
    "<img src=\"x\" ONERROR=\"alert(1)\">",
    "<img/src=x onerror=alert(1)>",
    "<p onmouseover=alert(1)>hi</p>",
    "<a href=\"https://ok.example\" onclick=\"evil()\">ok</a>",
    "<a href=\"javascript:alert(1)\">x</a>",
    "<a href=\"JaVaScRiPt:alert(1)\">x</a>",
    "<a href=\" javascript:alert(1)\">x</a>",
    "<a href=\"java\tscript:alert(1)\">x</a>",
    "<a href=\"jav&#x09;ascript:alert(1)\">x</a>",
    "<a href=\"&#106;avascript:alert(1)\">x</a>",
    "<a href=\"&#x6A;avascript&#58alert(1)\">x</a>",
    "<a href=\"javascript&colon;alert(1)\">x</a>",
    "<a href=\"java&Tab;script:alert(1)\">x</a>",
    "<a href=\"java&NewLine;script:alert(1)\">x</a>",
    "<a href=\"java&madeup;script:alert(1)\">x</a>",
    "<a href=\"vbscript:msgbox(1)\">x</a>",
    "<a href=\"data:text/html;base64,PHNjcmlwdD5hbGVydCgxKTwvc2NyaXB0Pg==\">x</a>",
    "<img src=\"data:image/svg+xml,<svg onload=alert(1)>\">",
    "<a href=\"\\\\evil.example\">x</a>",
    "<div style=\"background:url(javascript:alert(1))\">x</div>",
    "<a href=\"https://x\" title='\" onmouseover=\"alert(1)'>t</a>",
    "<!-- <script>alert(1)</script> -->text",
    "<form action=\"https://evil\"><input name=x></form>",
    "<base href=\"https://evil/\"><meta http-equiv=refresh content=0>",
    "<details open ontoggle=alert(1)>",
    "\"><script>alert(1)</script>",
    "<<script>script>alert(1)<</script>/script>",
]


def test_attacks_produce_no_executable_markup(tmp_path):
    out = run_js(tmp_path, sanitize=ATTACKS)["sanitize"]
    for src, html in zip(ATTACKS, out):
        assert audit(html) == [], (src, html)
        low = html.lower()
        assert "<script" not in low and "<iframe" not in low and "<object" not in low and "<embed" not in low
        assert "<style" not in low and "<svg" not in low and "<math" not in low


def test_attack_specific_outcomes(tmp_path):
    out = dict(zip(ATTACKS, run_js(tmp_path, sanitize=ATTACKS)["sanitize"]))
    assert out["<script>alert(1)</script>after"] == "after"
    assert out["<script>alert(1)"] == ""
    assert out["<img src=x onerror=alert(1)>"] == '<img src="x">'
    assert out["<p onmouseover=alert(1)>hi</p>"] == "<p>hi</p>"
    assert out['<a href="https://ok.example" onclick="evil()">ok</a>'] == \
        '<a href="https://ok.example" rel="noopener noreferrer">ok</a>'
    for src in [a for a in ATTACKS if a.startswith("<a href=") and "ok.example" not in a and "https://x" not in a]:
        assert out[src].startswith('<a rel="noopener noreferrer">'), (src, out[src])    # href dropped
    assert out['<img src="data:image/svg+xml,<svg onload=alert(1)>">'] == "<img>"
    assert out["<<script>script>alert(1)<</script>/script>"] == "&lt;/script>"                    # inert text
    assert out['<object data=\'evil.swf\'></object><embed src=\'evil.swf\'>'] == ""
    assert out['<div style="background:url(javascript:alert(1))">x</div>'] == "<div>x</div>"
    assert out["<!-- <script>alert(1)</script> -->text"] == "text"
    assert out['<form action="https://evil"><input name=x></form>'] == \
        '&lt;form action=&quot;https://evil&quot;&gt;&lt;input name=x&gt;&lt;/form&gt;'           # shown as text
    assert out["<img/src=x onerror=alert(1)>"].startswith("&lt;img/src=x")                      # not a tag
    title_case = out["<a href=\"https://x\" title='\" onmouseover=\"alert(1)'>t</a>"]
    assert title_case == '<a href="https://x" title="&quot; onmouseover=&quot;alert(1)" rel="noopener noreferrer">t</a>'


SAFE = [
    '<p>Hello <strong>world</strong> and <em>you</em></p>',
    '<pre><code class="language-python">x = 1 &lt; 2\n</code></pre>',
    '<ul>\n<li>one</li>\n<li>two</li>\n</ul>',
    '<ol start="3"><li>three</li></ol>',
    '<table><thead><tr><th align="center">A</th></tr></thead><tbody><tr><td align="right">1</td></tr></tbody></table>',
    '<h2>Title</h2><blockquote><p>quote</p></blockquote><hr><p>a<br>b</p>',
    '<img src="https://img.example/a.png" alt="diagram" title="t">',
    '<p>2 &lt; 3 &amp;&amp; 5 &gt; 4</p>',
]


def test_ordinary_markdown_output_is_preserved(tmp_path):
    out = run_js(tmp_path, sanitize=SAFE)["sanitize"]
    assert out[:8] == SAFE
    links = ['<a href="https://x.org/a?b=1&amp;c=2" title="t">link</a>', '<a href="#sec">s</a>',
             '<a href="/docs/page">p</a>', '<a href="mailto:me@example.org">m</a>']
    got = run_js(tmp_path, sanitize=links)["sanitize"]
    assert got == [links[0].replace('title="t">', 'title="t" rel="noopener noreferrer">'),
                   '<a href="#sec" rel="noopener noreferrer">s</a>',
                   '<a href="/docs/page" rel="noopener noreferrer">p</a>',
                   '<a href="mailto:me@example.org" rel="noopener noreferrer">m</a>']


def test_render_markdown_sanitizes_the_parsed_output(tmp_path):
    out = run_js(tmp_path, render=["hi <img src=x onerror=alert(1)>", "**ok**", None])["render"]
    assert out == ['<p>hi <img src="x"></p>', "<p>**ok**</p>", "<p></p>"]


def test_random_mixtures_never_produce_unsafe_markup(tmp_path):
    pieces = ["<", ">", "\"", "'", "=", " ", "/", "script", "img", "a", "href", "src", "onerror", "onload",
              "javascript:", "&#58;", "&#x6A;", "&Tab;", "alert(1)", "<p>", "</p>", "<a href=", "<img src=",
              "<script>", "</script>", "<svg>", "<!--", "-->", "data:", "x", "\t", "\n"]
    rng = random.Random(42)
    inputs = ["".join(rng.choice(pieces) for _ in range(rng.randint(1, 25))) for _ in range(400)]
    out = run_js(tmp_path, sanitize=inputs)["sanitize"]
    for src, html in zip(inputs, out):
        assert audit(html) == [], (src, html)
        assert "<script" not in html.lower(), (src, html)
