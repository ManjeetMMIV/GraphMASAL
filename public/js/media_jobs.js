/*
 * Study-media jobs (audio lecture, presentation, short notes) tracked in the page, not in a modal.
 *
 * A generation takes seconds to a minute. Its request belongs to this store rather than to the button
 * that started it, so the student can close or minimise the Video Library and keep working: the
 * Generated tray lists every job, and a reopened library draws each card from its job's state.
 * Jobs live only for the page (a refresh drops them; the generated files stay on the server).
 *
 * Pure logic, no DOM: runs in the browser (window.GraphMasalJobs) and under node
 * (tests/test_media_jobs_js.py).
 */
(function (root) {
    'use strict';

    const KINDS = ['audio', 'ppt', 'notes'];
    const KIND_LABELS = { audio: 'Audio lecture', ppt: 'Presentation', notes: 'Short notes' };

    function jobKey(kind, sessionId, conceptName) {
        return `${kind}|${sessionId || ''}|${String(conceptName || '').trim()}`;
    }

    // "(2) ✓ title" while jobs finished unseen; the plain title otherwise.
    function titleWithBadge(title, count) {
        const clean = String(title || '').replace(/^\(\d+\) ✓ /, '');
        return count > 0 ? `(${count}) ✓ ${clean}` : clean;
    }

    function createJobStore({ now = () => Date.now() } = {}) {
        const jobs = new Map();
        let seq = 0;

        // A new job, or null if the same kind/chat/concept is already running (a finished or failed
        // one is replaced: that is "generate again" / "retry").
        function start(kind, sessionId, conceptName, extra = {}) {
            if (!KINDS.includes(kind)) throw new Error(`unknown job kind: ${kind}`);
            if (!String(conceptName || '').trim()) throw new Error('a job needs a concept name');
            const key = jobKey(kind, sessionId, conceptName);
            const prev = jobs.get(key);
            if (prev && prev.status === 'running') return null;
            const job = {
                key, kind, sessionId: sessionId || null, conceptName: String(conceptName).trim(),
                status: 'running', result: null, error: '', seen: true,
                startedAt: now(), finishedAt: null, order: ++seq, ...extra,
            };
            jobs.set(key, job);
            return job;
        }

        function finish(key, fields) {
            const job = jobs.get(key);
            if (!job || job.status !== 'running') return null;   // dismissed or cleared meanwhile
            Object.assign(job, fields, { finishedAt: now(), seen: false });
            return job;
        }
        const succeed = (key, result) => finish(key, { status: 'done', result: result || {} });
        const fail = (key, message) => finish(key, { status: 'failed', error: String(message || 'Unknown error') });

        const get = (key) => jobs.get(key) || null;
        const forConcept = (kind, sessionId, conceptName) => get(jobKey(kind, sessionId, conceptName));
        const dismiss = (key) => jobs.delete(key);
        // Newest first.
        const list = () => [...jobs.values()].sort((a, b) => b.order - a.order);
        const running = () => list().filter((j) => j.status === 'running');
        const unseenCount = () => list().filter((j) => !j.seen).length;
        function markSeen(key) {
            if (key === undefined) { for (const j of jobs.values()) j.seen = true; return; }
            const job = jobs.get(key);
            if (job) job.seen = true;
        }
        const clear = () => { jobs.clear(); };

        return { start, succeed, fail, get, forConcept, dismiss, list, running, unseenCount, markSeen, clear };
    }

    const api = { KINDS, KIND_LABELS, jobKey, titleWithBadge, createJobStore };
    if (typeof module !== 'undefined' && module.exports) {
        module.exports = api;
    }
    root.GraphMasalJobs = api;
})(typeof globalThis !== 'undefined' ? globalThis : this);
