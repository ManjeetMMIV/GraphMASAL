"""public/js/media_jobs.js under node: the page-level store that owns audio / presentation / notes
generations, so closing the Video Library never loses a result. Skipped without node."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
MODULE = REPO / "public" / "js" / "media_jobs.js"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")

HARNESS = r"""
const assert = require('node:assert/strict');
const J = require(process.argv[2]);

function clock() { let t = 1000; return () => (t += 10); }

const groups = {
    startAndDuplicates() {
        const s = J.createJobStore({ now: clock() });
        const a = s.start('audio', 's1', ' TCP ');
        assert.equal(a.status, 'running');
        assert.equal(a.conceptName, 'TCP');
        assert.equal(a.key, J.jobKey('audio', 's1', 'TCP'));
        assert.equal(s.start('audio', 's1', 'TCP'), null);          // already running
        assert.ok(s.start('notes', 's1', 'TCP'));                  // other kind: its own job
        assert.ok(s.start('audio', 's2', 'TCP'));                  // other chat: its own job
        assert.equal(s.running().length, 3);
        assert.throws(() => s.start('video', 's1', 'TCP'));
        assert.throws(() => s.start('audio', 's1', '  '));
    },
    succeedFailRetry() {
        const s = J.createJobStore({ now: clock() });
        const a = s.start('ppt', 's1', 'DNS', { customPrompt: 'examples' });
        assert.equal(a.customPrompt, 'examples');
        const done = s.succeed(a.key, { ppt_url: '/presentations/x.pptx' });
        assert.equal(done.status, 'done');
        assert.deepEqual(done.result, { ppt_url: '/presentations/x.pptx' });
        assert.ok(done.finishedAt > done.startedAt);
        assert.equal(s.succeed(a.key, {}), null);                  // finishing twice does nothing
        const again = s.start('ppt', 's1', 'DNS');                 // generate again replaces it
        assert.equal(again.status, 'running');
        const failed = s.fail(again.key, '');
        assert.equal(failed.status, 'failed');
        assert.equal(failed.error, 'Unknown error');
        assert.equal(s.start('ppt', 's1', 'DNS').status, 'running');   // retry
        assert.equal(s.list().length, 1);
    },
    seenAndBadge() {
        const s = J.createJobStore({ now: clock() });
        const a = s.start('audio', 's1', 'A');
        const b = s.start('notes', 's1', 'B');
        assert.equal(s.unseenCount(), 0);                          // running jobs are not news
        s.succeed(a.key, { audio_url: '/audio/a.mp3' });
        s.fail(b.key, 'boom');
        assert.equal(s.unseenCount(), 2);
        s.markSeen(a.key);
        assert.equal(s.unseenCount(), 1);
        s.markSeen();
        assert.equal(s.unseenCount(), 0);
        assert.equal(J.titleWithBadge('Paging · COMPASS', 2), '(2) ✓ Paging · COMPASS');
        assert.equal(J.titleWithBadge('(2) ✓ Paging · COMPASS', 3), '(3) ✓ Paging · COMPASS');
        assert.equal(J.titleWithBadge('(3) ✓ Paging · COMPASS', 0), 'Paging · COMPASS');
    },
    listDismissClear() {
        const s = J.createJobStore({ now: clock() });
        const a = s.start('audio', 's1', 'A');
        const b = s.start('ppt', 's1', 'B');
        const c = s.start('notes', 's2', 'C');
        assert.deepEqual(s.list().map((j) => j.conceptName), ['C', 'B', 'A']);   // newest first
        assert.equal(s.forConcept('ppt', 's1', 'B'), b);
        assert.equal(s.forConcept('ppt', 's2', 'B'), null);
        assert.equal(s.dismiss(a.key), true);
        assert.equal(s.succeed(a.key, {}), null);                  // a dismissed job's late result is dropped
        assert.equal(s.get(a.key), null);
        s.clear();                                                 // sign-out
        assert.equal(s.list().length, 0);
        assert.equal(s.fail(c.key, 'x'), null);
        assert.equal(s.unseenCount(), 0);
    },
};
groups[process.argv[3]]();
process.stdout.write('ok');
"""


@pytest.mark.parametrize("group", ["startAndDuplicates", "succeedFailRetry", "seenAndBadge", "listDismissClear"])
def test_media_jobs(tmp_path, group):
    harness = tmp_path / "harness.js"
    harness.write_text(HARNESS, encoding="utf-8")
    proc = subprocess.run([NODE, str(harness), str(MODULE), group], capture_output=True, text=True,
                          encoding="utf-8", timeout=60)
    assert proc.returncode == 0 and proc.stdout == "ok", proc.stderr


def test_media_jobs_loads_before_app_js():
    proc = subprocess.run([NODE, "--check", str(MODULE)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    html = (REPO / "src" / "ui" / "templates" / "index.html").read_text(encoding="utf-8")
    assert html.index("/static/js/media_jobs.js") < html.index("/static/js/app.js")
