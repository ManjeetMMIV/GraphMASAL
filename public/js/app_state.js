/*
 * Chat-app state helpers: what survives a page refresh and which chat the page opens.
 *
 * Pure functions over a Storage-like object ({getItem, setItem, removeItem}) and plain values, so
 * they run in the browser (window.GraphMasalState) and under node (tests/test_app_state_js.py).
 *
 * Kept in localStorage, per browser:
 *   graphmasal.auth                     {token, userId, role} of the signed-in user
 *   graphmasal.lastSession.<userId>     the chat that user had open last
 *   graphmasal.draft.<userId>.<chat>    unsent composer text per chat ("new" for an unsaved chat)
 *   graphmasal.pace                     learning pace for new chats
 *
 * URL routes (the hash, so the server needs no new pages):
 *   #/c/<sessionId>   a saved chat          #/new   a new, not yet saved chat
 */
(function (root) {
    'use strict';

    const AUTH_KEY = 'graphmasal.auth';
    const PACE_KEY = 'graphmasal.pace';
    const ROLES = ['student', 'teacher'];
    const PACES = ['slow', 'normal', 'fast'];
    const SESSION_ID_RE = /^[A-Za-z0-9_-]{1,64}$/;
    const DEFAULT_TITLE = 'New chat';

    function safeGet(storage, key) {
        try { return storage ? storage.getItem(key) : null; } catch (_) { return null; }
    }
    function safeSet(storage, key, value) {
        try { if (storage) storage.setItem(key, value); } catch (_) { /* quota or privacy mode */ }
    }
    function safeRemove(storage, key) {
        try { if (storage) storage.removeItem(key); } catch (_) { /* ignore */ }
    }
    const isNonEmptyString = (v) => typeof v === 'string' && v.trim().length > 0;

    // ---------------------------------------------------------------- auth
    function loadAuth(storage) {
        const raw = safeGet(storage, AUTH_KEY);
        if (!raw) return null;
        try {
            const a = JSON.parse(raw);
            if (a && isNonEmptyString(a.token) && isNonEmptyString(a.userId) && ROLES.includes(a.role)) {
                return { token: a.token, userId: a.userId, role: a.role };
            }
        } catch (_) { /* corrupt entry */ }
        safeRemove(storage, AUTH_KEY);
        return null;
    }
    function saveAuth(storage, { token, userId, role }) {
        if (!isNonEmptyString(token) || !isNonEmptyString(userId) || !ROLES.includes(role)) {
            throw new Error('saveAuth: token, userId and a valid role are required');
        }
        safeSet(storage, AUTH_KEY, JSON.stringify({ token, userId, role }));
    }
    function clearAuth(storage) {
        safeRemove(storage, AUTH_KEY);
    }

    // ---------------------------------------------------------------- last chat, drafts, pace
    const lastSessionKey = (userId) => `graphmasal.lastSession.${userId}`;
    function getLastSession(storage, userId) {
        const v = safeGet(storage, lastSessionKey(userId));
        return v && SESSION_ID_RE.test(v) ? v : null;
    }
    function setLastSession(storage, userId, sessionId) {
        if (sessionId && SESSION_ID_RE.test(sessionId)) safeSet(storage, lastSessionKey(userId), sessionId);
        else safeRemove(storage, lastSessionKey(userId));
    }

    const draftKey = (userId, sessionId) => `graphmasal.draft.${userId}.${sessionId || 'new'}`;
    function getDraft(storage, userId, sessionId) {
        return safeGet(storage, draftKey(userId, sessionId)) || '';
    }
    function setDraft(storage, userId, sessionId, text) {
        if (typeof text === 'string' && text.length > 0) safeSet(storage, draftKey(userId, sessionId), text);
        else safeRemove(storage, draftKey(userId, sessionId));
    }

    function getPace(storage) {
        const v = safeGet(storage, PACE_KEY);
        return PACES.includes(v) ? v : 'normal';
    }
    function setPace(storage, pace) {
        if (PACES.includes(pace)) safeSet(storage, PACE_KEY, pace);
    }

    // ---------------------------------------------------------------- routing
    function parseRoute(hash) {
        const h = typeof hash === 'string' ? hash.replace(/^#/, '') : '';
        if (h === '/new') return { view: 'new', sessionId: null };
        const m = /^\/c\/([^/?#]+)$/.exec(h);
        if (m) {
            let id = m[1];
            try { id = decodeURIComponent(id); } catch (_) { return { view: 'default', sessionId: null }; }
            if (SESSION_ID_RE.test(id)) return { view: 'chat', sessionId: id };
        }
        return { view: 'default', sessionId: null };
    }
    function routeFor(sessionId) {
        return sessionId && SESSION_ID_RE.test(sessionId) ? `#/c/${sessionId}` : '#/new';
    }

    /*
     * Which chat to show on load: the chat in the URL if it is one of the student's; an explicit
     * #/new; else the chat open last; else the most recently active chat (sessions arrive most
     * recent first); else a new chat. A URL naming a deleted or foreign chat falls through.
     */
    function pickSessionToOpen({ route, lastSessionId, sessions }) {
        const ids = new Set((sessions || []).map((s) => s && s.session_id).filter(Boolean));
        if (route && route.view === 'chat' && ids.has(route.sessionId)) {
            return { action: 'open', sessionId: route.sessionId };
        }
        if (route && route.view === 'new') return { action: 'new', sessionId: null };
        if (lastSessionId && ids.has(lastSessionId)) return { action: 'open', sessionId: lastSessionId };
        const first = (sessions || []).find((s) => s && s.session_id);
        if (first) return { action: 'open', sessionId: first.session_id };
        return { action: 'new', sessionId: null };
    }

    // ---------------------------------------------------------------- titles and history
    function deriveTitle(text, maxChars = 60) {
        const firstLine = String(text || '').split(/\r?\n/).find((l) => l.trim()) || '';
        const clean = firstLine.replace(/\s+/g, ' ').trim();
        if (!clean) return DEFAULT_TITLE;
        if (clean.length <= maxChars) return clean;
        const cut = clean.slice(0, maxChars - 1);
        const atWord = cut.lastIndexOf(' ');
        return `${(atWord > maxChars * 0.6 ? cut.slice(0, atWord) : cut).trimEnd()}…`;
    }
    function sessionTitle(session) {
        return session && isNonEmptyString(session.topic) ? session.topic.trim() : DEFAULT_TITLE;
    }

    // The conversation sent back to /api/chat: only user/assistant text, nothing else.
    function toChatHistory(history) {
        return (history || [])
            .filter((m) => m && (m.role === 'user' || m.role === 'assistant') && isNonEmptyString(m.content))
            .map((m) => ({ role: m.role, content: m.content }));
    }

    // ---------------------------------------------------------------- composer and scrolling
    function isSendKey(e) {
        return !!e && e.key === 'Enter' && !e.shiftKey && !e.isComposing && e.keyCode !== 229;
    }
    function isNearBottom({ scrollTop, clientHeight, scrollHeight }, threshold = 80) {
        return scrollHeight - (scrollTop + clientHeight) <= threshold;
    }

    const api = {
        AUTH_KEY, PACE_KEY, DEFAULT_TITLE,
        loadAuth, saveAuth, clearAuth,
        getLastSession, setLastSession, getDraft, setDraft, getPace, setPace,
        parseRoute, routeFor, pickSessionToOpen,
        deriveTitle, sessionTitle, toChatHistory,
        isSendKey, isNearBottom,
    };
    if (typeof module !== 'undefined' && module.exports) {
        module.exports = api;
    }
    root.GraphMasalState = api;
})(typeof globalThis !== 'undefined' ? globalThis : this);
