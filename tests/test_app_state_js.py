"""public/js/app_state.js under node: what survives a refresh (sign-in, last chat, drafts), which chat
the page opens, URL routes, chat titles and the composer/scroll helpers. Skipped without node."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
MODULE = REPO / "public" / "js" / "app_state.js"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")

HARNESS = r"""
const assert = require('node:assert/strict');
const S = require(process.argv[2]);

function memStore(initial = {}) {
    const m = new Map(Object.entries(initial));
    return {
        getItem: (k) => (m.has(k) ? m.get(k) : null),
        setItem: (k, v) => m.set(k, String(v)),
        removeItem: (k) => m.delete(k),
        dump: () => Object.fromEntries(m),
    };
}
const throwing = { getItem() { throw new Error('denied'); }, setItem() { throw new Error('quota'); },
                   removeItem() { throw new Error('denied'); } };

const groups = {
    auth() {
        const st = memStore();
        assert.equal(S.loadAuth(st), null);
        S.saveAuth(st, { token: 't0k', userId: 'alice', role: 'student' });
        assert.deepEqual(S.loadAuth(st), { token: 't0k', userId: 'alice', role: 'student' });
        S.clearAuth(st);
        assert.equal(S.loadAuth(st), null);
        // corrupt or incomplete entries are dropped, not trusted
        for (const bad of ['{not json', '{"token":"t","userId":"a","role":"admin"}', '{"token":"","userId":"a","role":"student"}']) {
            const s2 = memStore({ [S.AUTH_KEY]: bad });
            assert.equal(S.loadAuth(s2), null);
            assert.equal(s2.getItem(S.AUTH_KEY), null);
        }
        assert.throws(() => S.saveAuth(st, { token: 't', userId: 'a', role: 'root' }));
        // storage that throws (privacy mode, quota) never breaks the page
        assert.equal(S.loadAuth(throwing), null);
        S.clearAuth(throwing);
        S.setDraft(throwing, 'a', 's', 'x');
    },
    lastSessionAndDrafts() {
        const st = memStore();
        assert.equal(S.getLastSession(st, 'alice'), null);
        S.setLastSession(st, 'alice', 'abc-123');
        assert.equal(S.getLastSession(st, 'alice'), 'abc-123');
        assert.equal(S.getLastSession(st, 'bob'), null);           // per user
        S.setLastSession(st, 'alice', 'bad id!');                   // invalid ids are not stored
        assert.equal(S.getLastSession(st, 'alice'), null);
        S.setDraft(st, 'alice', 's1', 'half a question');
        S.setDraft(st, 'alice', null, 'new chat draft');
        assert.equal(S.getDraft(st, 'alice', 's1'), 'half a question');
        assert.equal(S.getDraft(st, 'alice', null), 'new chat draft');
        assert.equal(S.getDraft(st, 'bob', 's1'), '');
        S.setDraft(st, 'alice', 's1', '');                          // empty draft removes the key
        assert.ok(!Object.keys(st.dump()).includes('graphmasal.draft.alice.s1'));
        assert.equal(S.getPace(st), 'normal');
        S.setPace(st, 'fast'); assert.equal(S.getPace(st), 'fast');
        S.setPace(st, 'warp'); assert.equal(S.getPace(st), 'fast');
    },
    routes() {
        assert.deepEqual(S.parseRoute('#/c/abc-123'), { view: 'chat', sessionId: 'abc-123' });
        assert.deepEqual(S.parseRoute('#/new'), { view: 'new', sessionId: null });
        for (const h of ['', '#', '#/c/', '#/c/a b', '#/c/x/y', '#/c/%E0%A4%A', '#/c/' + 'a'.repeat(65), '#/settings', null]) {
            assert.deepEqual(S.parseRoute(h), { view: 'default', sessionId: null }, String(h));
        }
        assert.equal(S.routeFor('abc-123'), '#/c/abc-123');
        assert.equal(S.routeFor(null), '#/new');
        assert.equal(S.routeFor('../x'), '#/new');
    },
    pickSession() {
        const sessions = [{ session_id: 'recent' }, { session_id: 'older' }, { session_id: 'oldest' }];
        const pick = (route, last, list = sessions) => S.pickSessionToOpen({ route: S.parseRoute(route), lastSessionId: last, sessions: list });
        assert.deepEqual(pick('#/c/older', 'oldest'), { action: 'open', sessionId: 'older' });   // URL wins
        assert.deepEqual(pick('#/c/gone', 'oldest'), { action: 'open', sessionId: 'oldest' });   // deleted/foreign -> last
        assert.deepEqual(pick('', 'oldest'), { action: 'open', sessionId: 'oldest' });           // refresh -> last open
        assert.deepEqual(pick('', 'gone'), { action: 'open', sessionId: 'recent' });             // else most recent
        assert.deepEqual(pick('', null, []), { action: 'new', sessionId: null });                // no chats yet
        assert.deepEqual(pick('#/new', 'older'), { action: 'new', sessionId: null });            // explicit new chat
    },
    titlesAndHistory() {
        assert.equal(S.deriveTitle('  What is   backprop?  '), 'What is backprop?');
        assert.equal(S.deriveTitle('\n\nfirst line\nsecond'), 'first line');
        assert.equal(S.deriveTitle(''), 'New chat');
        assert.equal(S.deriveTitle('   \n  '), 'New chat');
        const long = 'Explain how semantic chunking differs from fixed size text splitting in retrieval pipelines';
        const t = S.deriveTitle(long);
        assert.ok(t.length <= 60 && t.endsWith('…') && !t.includes('  '), t);
        assert.ok(long.startsWith(t.slice(0, -1)));
        assert.equal(S.sessionTitle({ topic: '  os ' }), 'os');
        assert.equal(S.sessionTitle({ topic: '' }), 'New chat');
        assert.equal(S.sessionTitle(null), 'New chat');
        const history = [
            { role: 'user', content: 'hi', timestamp: 't1' },
            { role: 'assistant', content: 'hello', timestamp: 't1', meta: { route: 'retrieve' } },
            { role: 'assistant', content: '' }, { role: 'system', content: 'x' }, null,
        ];
        assert.deepEqual(S.toChatHistory(history), [{ role: 'user', content: 'hi' }, { role: 'assistant', content: 'hello' }]);
    },
    composerAndScroll() {
        assert.equal(S.isSendKey({ key: 'Enter' }), true);
        assert.equal(S.isSendKey({ key: 'Enter', shiftKey: true }), false);   // new line
        assert.equal(S.isSendKey({ key: 'Enter', isComposing: true }), false); // IME composition
        assert.equal(S.isSendKey({ key: 'Enter', keyCode: 229 }), false);
        assert.equal(S.isSendKey({ key: 'a' }), false);
        assert.equal(S.isNearBottom({ scrollTop: 920, clientHeight: 400, scrollHeight: 1400 }), true);
        assert.equal(S.isNearBottom({ scrollTop: 500, clientHeight: 400, scrollHeight: 1400 }), false);
    },
    learningProgress() {
        assert.equal(S.MASTERY_THRESHOLD, 0.8);
        assert.equal(S.masteryPct(0.6927), 69);
        assert.equal(S.masteryPct(undefined), 0);
        assert.equal(S.masteryPct(1.7), 100);
        assert.equal(S.progressBadge(0), '');
        assert.equal(S.progressBadge(0.6927), '69%');
        assert.equal(S.progressBadge(0.8), '✓');
        // Plan nodes carry step and progress; off-plan nodes only the name.
        assert.equal(S.roadmapNodeLabel('Agentic Chunking', 2, 0.6927), 'Agentic Chunking\n#3 · 69%');
        assert.equal(S.roadmapNodeLabel('Text Splitters', 0, 0), 'Text Splitters\n#1');
        assert.equal(S.roadmapNodeLabel('Semantic Chunking', 1, 0.92), 'Semantic Chunking\n#2 · ✓');
        assert.equal(S.roadmapNodeLabel('Embeddings', -1, 0.5), 'Embeddings');
        assert.equal(S.roadmapNodeLabel('A very long concept name indeed', 0, 0), 'A very long concept …\n#1');
    },
    documentSelection() {
        const all = ['rag', 'pypsa'];
        assert.equal(S.isDocumentSelected(null, 'pypsa'), true);            // default: all uploads
        assert.equal(S.isDocumentSelected(['rag'], 'pypsa'), false);
        assert.deepEqual(S.toggleDocumentSelection(null, all, 'pypsa', false), ['rag']);   // untick PyPSA-BD
        assert.deepEqual(S.toggleDocumentSelection(['rag'], all, 'rag', false), []);       // course material only
        assert.equal(S.toggleDocumentSelection(['rag'], all, 'pypsa', true), null);        // all ticked: back to null
        assert.deepEqual(S.toggleDocumentSelection(['gone', 'rag'], all, 'rag', true), ['rag']);  // deleted ids drop
        assert.deepEqual(S.toggleDocumentSelection([], all, 'pypsa', true), ['pypsa']);
        assert.equal(S.documentSelectionSummary(null, all), 'This chat uses all 2 documents');
        assert.equal(S.documentSelectionSummary(['rag'], all), 'This chat uses 1 of 2 documents');
        assert.equal(S.documentSelectionSummary([], all), 'This chat uses course material only');
        assert.equal(S.documentSelectionSummary(null, ['rag']), 'This chat uses your document');
        assert.equal(S.documentSelectionSummary(null, []), '');
        assert.equal(S.documentIdsQuery(null), '');
        assert.equal(S.documentIdsQuery(['rag', 'pypsa']), '&document_ids=rag%2Cpypsa');
        assert.equal(S.documentIdsQuery([]), '&document_ids=');
    },
    checkChip() {
        const base = { ran: true, error: null, answered_check: true, correct: true, concept_id: 'agentic-chunking',
                       concept_name: 'Agentic Chunking', recorded: true };
        assert.equal(S.checkGradeChip({ ...base, mastery_after: 0.6927, mastered: false }),
                     'check: correct · Agentic Chunking 69% (mastered at 80%)');
        assert.equal(S.checkGradeChip({ ...base, mastery_after: 0.92, mastered: true }),
                     'check: correct · Agentic Chunking mastered ✓');
        assert.equal(S.checkGradeChip({ ...base, correct: false }), 'check: not yet · Agentic Chunking');
        assert.equal(S.checkGradeChip({ ...base, concept_id: null, concept_name: null }), 'check: correct');
        assert.equal(S.checkGradeChip({ ...base, mastery_after: null, mastered: null }), 'check: correct · Agentic Chunking');
        // Nothing to show: no grading, grader failure, or a message that was not an answer.
        assert.equal(S.checkGradeChip(null), null);
        assert.equal(S.checkGradeChip({ ran: false, skipped: 'no pending quick check' }), null);
        assert.equal(S.checkGradeChip({ ...base, error: 'RuntimeError: down' }), null);
        assert.equal(S.checkGradeChip({ ...base, answered_check: false }), null);
    },
};
groups[process.argv[3]]();
process.stdout.write('ok');
"""


@pytest.mark.parametrize("group", ["auth", "lastSessionAndDrafts", "routes", "pickSession", "titlesAndHistory",
                                   "composerAndScroll", "learningProgress", "checkChip",
                                   "documentSelection"])
def test_app_state(tmp_path, group):
    harness = tmp_path / "harness.js"
    harness.write_text(HARNESS, encoding="utf-8")
    proc = subprocess.run([NODE, str(harness), str(MODULE), group], capture_output=True, text=True,
                          encoding="utf-8", timeout=60)
    assert proc.returncode == 0 and proc.stdout == "ok", proc.stderr


def test_scripts_parse_and_load_in_order():
    for script in ("app_state.js", "app.js"):
        proc = subprocess.run([NODE, "--check", str(REPO / "public" / "js" / script)], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr
    html = (REPO / "src" / "ui" / "templates" / "index.html").read_text(encoding="utf-8")
    assert html.index("/static/js/app_state.js") < html.index("/static/js/app.js")


def test_app_js_has_no_native_dialogs_or_session_storage():
    """The chat UI uses in-app toasts/dialogs and keeps its sign-in in localStorage (via app_state.js)."""
    import re

    src = (REPO / "public" / "js" / "app.js").read_text(encoding="utf-8")
    assert not re.search(r"(?<![\w.])(alert|confirm|prompt)\(", src)
    assert "window.prompt(" not in src and "sessionStorage.setItem" not in src and "sessionStorage.getItem" not in src
    # bootstrap runs once every script (app.js, teacher_console.js, student_courses.js) has loaded.
    assert "document.addEventListener('DOMContentLoaded', bootstrap);" in src and "/api/auth/me" in src
    for name in ("teacher_console.js", "student_courses.js"):
        other = (REPO / "public" / "js" / name).read_text(encoding="utf-8")
        assert not re.search(r"(?<![\w.])(alert|confirm|prompt)\(", other), name
        assert "onclick=" not in other, name   # delegated listeners, no ids interpolated into handlers
