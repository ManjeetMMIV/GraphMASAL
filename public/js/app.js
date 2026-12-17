/* ============================================================
   GraphMASAL — App JS
   ============================================================ */

// ------------------------------------------------------------------ //
// State
// ------------------------------------------------------------------ //
// What survives a refresh (sign-in, last chat, drafts) lives in localStorage: public/js/app_state.js
const S = window.GraphMasalState;
const store = window.localStorage;
try { sessionStorage.removeItem('authToken'); } catch (_) { /* older builds kept only the token here */ }

const state = {
    studentId: '',
    topic: '',
    sessionId: null,
    chatHistory: [],
    isProcessing: false,
    activeSessions: [],
    teacherId: '',
    monitoredStudents: [],
    selectedStudentId: '',
    authToken: (S.loadAuth(store) || {}).token || '',
    abortController: null,   // the in-flight /api/chat request (Stop button)
    stickToBottom: true,     // auto-scroll only while the reader is at the bottom
    documentIds: null,       // uploads this chat uses: null = all, [] = none, [ids] = only these
    myDocuments: [],         // the student's uploads, as /api/documents lists them
};

// ------------------------------------------------------------------ //
// DOM References
// ------------------------------------------------------------------ //
const onboardingOverlay = document.getElementById('onboardingOverlay');
const appShell          = document.getElementById('appShell');
const onboardingForm    = document.getElementById('onboardingForm');
const onboardStudentId  = document.getElementById('onboardStudentId');
const onboardTopic      = document.getElementById('onboardTopic');
const onboardPace       = document.getElementById('onboardPace');
const startBtn          = document.getElementById('startBtn');

const headerTopic       = document.getElementById('headerTopic');
const sidebarStudentId  = document.getElementById('sidebarStudentId');
const sessionList       = document.getElementById('sessionList');
const refreshSessionsBtn= document.getElementById('refreshSessionsBtn');
const newChatBtn        = document.getElementById('newChatBtn');

const chatContainer     = document.getElementById('chatContainer');
const chatForm          = document.getElementById('chatForm');
const chatInput         = document.getElementById('chatInput');
const sendBtn           = document.getElementById('sendBtn');

const tracePanel        = document.getElementById('tracePanel');
const traceLogs         = document.getElementById('traceLogs');
const toggleTraceBtn    = document.getElementById('toggleTraceBtn');
const closeTraceBtn     = document.getElementById('closeTraceBtn');

const agentPipeline     = document.getElementById('agentPipeline');
const dropZone          = document.getElementById('dropZone');
const pdfUpload         = document.getElementById('pdfUpload');
const uploadStatus      = document.getElementById('uploadStatus');
const documentList      = document.getElementById('documentList');
const refreshDocsBtn    = document.getElementById('refreshDocsBtn');
const extractConceptsBtn= document.getElementById('extractConceptsBtn');

const showRoadmapBtn    = document.getElementById('showRoadmapBtn');
const resetDataBtn      = document.getElementById('resetDataBtn');
const roadmapModal      = document.getElementById('roadmapModal');
const closeRoadmapModal = document.getElementById('closeRoadmapModal');
const mermaidContainer  = document.getElementById('mermaidContainer');
const roadmapMeta       = document.getElementById('roadmapMeta');

// ------------------------------------------------------------------ //
// Init
// ------------------------------------------------------------------ //
mermaid.initialize({ startOnLoad: false, theme: 'base' });

// ------------------------------------------------------------------ //
// Utilities
// ------------------------------------------------------------------ //
function uuidv4() {
    return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, c => {
        const r = Math.random() * 16 | 0;
        return (c === 'x' ? r : (r & 0x3 | 0x8)).toString(16);
    });
}

function timeAgo(isoStr) {
    if (!isoStr) return '';
    const diff = Date.now() - new Date(isoStr).getTime();
    const m = Math.floor(diff / 60000);
    const h = Math.floor(m / 60);
    const d = Math.floor(h / 24);
    if (d > 0) return `${d}d ago`;
    if (h > 0) return `${h}h ago`;
    if (m > 0) return `${m}m ago`;
    return 'just now';
}

function escapeHtml(str) {
    return str.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

// For values placed inside a quoted HTML attribute (escapeHtml leaves quotes alone).
function escapeAttr(value) {
    return escapeHtml(String(value ?? '')).replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

/**
 * Drop-in fetch wrapper that automatically attaches the Bearer token.
 * For FormData bodies the Content-Type header is omitted so the browser sets
 * the correct multipart boundary automatically.
 */
async function authFetch(url, options = {}) {
    const headers = { ...(options.headers || {}) };
    if (state.authToken) {
        headers['Authorization'] = `Bearer ${state.authToken}`;
    }
    // Don't set Content-Type for FormData — let the browser handle it
    if (!(options.body instanceof FormData) && !headers['Content-Type']) {
        headers['Content-Type'] = 'application/json';
    }
    const res = await fetch(url, { ...options, headers });
    // An expired or revoked token: sign out once, with a message, instead of failing silently.
    if (res.status === 401 && state.authToken && !String(url).startsWith('/api/auth/')) {
        signOut({ message: 'Your session expired. Please sign in again.', revoke: false });
    }
    return res;
}

async function errorDetail(res, fallback) {
    try {
        const data = await res.json();
        if (data && data.detail) return typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail);
    } catch (_) { /* not JSON */ }
    return `${fallback} (${res.status})`;
}

// ------------------------------------------------------------------ //
// Toasts and dialogs (in place of the browser's alert / confirm / prompt)
// ------------------------------------------------------------------ //
const TOAST_STYLES = {
    info:    { icon: 'fa-circle-info',          cls: 'border-indigo-200 text-slate-700' },
    success: { icon: 'fa-circle-check',         cls: 'border-emerald-200 text-slate-700' },
    error:   { icon: 'fa-triangle-exclamation', cls: 'border-red-200 text-red-700' },
};

function showToast(message, kind = 'info', { timeout = 4500 } = {}) {
    let host = document.getElementById('toastHost');
    if (!host) {
        host = document.createElement('div');
        host.id = 'toastHost';
        host.className = 'fixed top-4 right-4 z-[80] flex flex-col gap-2 items-end pointer-events-none';
        host.setAttribute('aria-live', 'polite');
        document.body.appendChild(host);
    }
    const style = TOAST_STYLES[kind] || TOAST_STYLES.info;
    const toast = document.createElement('div');
    toast.className = `toast pointer-events-auto max-w-sm bg-white border ${style.cls} shadow-xl rounded-xl px-4 py-3 text-sm flex items-start gap-2`;
    const icon = document.createElement('i');
    icon.className = `fa-solid ${style.icon} mt-0.5`;
    const text = document.createElement('div');
    text.className = 'whitespace-pre-line leading-snug';
    text.textContent = message;
    const close = document.createElement('button');
    close.type = 'button';
    close.className = 'ml-2 text-slate-400 hover:text-slate-700';
    close.innerHTML = '<i class="fa-solid fa-xmark text-xs"></i>';
    close.addEventListener('click', () => toast.remove());
    toast.append(icon, text, close);
    host.appendChild(toast);
    if (timeout) setTimeout(() => toast.remove(), timeout);
}

// A small modal. Resolves to true/false (confirm) or the entered text / null (prompt).
function openDialog({ title, message = '', confirmLabel = 'OK', cancelLabel = 'Cancel', danger = false, input = null }) {
    return new Promise((resolve) => {
        const overlay = document.createElement('div');
        overlay.className = 'fixed inset-0 z-[90] bg-slate-900/40 backdrop-blur-sm flex items-center justify-center p-4';
        const box = document.createElement('div');
        box.className = 'bg-white rounded-2xl shadow-2xl w-full max-w-md p-6 space-y-4';
        box.setAttribute('role', 'dialog');
        box.setAttribute('aria-modal', 'true');
        const h = document.createElement('h3');
        h.className = 'text-base font-semibold text-slate-800';
        h.textContent = title;
        box.appendChild(h);
        if (message) {
            const p = document.createElement('p');
            p.className = 'text-sm text-slate-600 whitespace-pre-line';
            p.textContent = message;
            box.appendChild(p);
        }
        let field = null;
        if (input) {
            field = document.createElement('textarea');
            field.rows = 3;
            field.className = 'w-full border border-border rounded-xl px-3 py-2 text-sm focus:outline-none focus:border-primary resize-none';
            field.placeholder = input.placeholder || '';
            field.value = input.value || '';
            box.appendChild(field);
        }
        const row = document.createElement('div');
        row.className = 'flex justify-end gap-2 pt-1';
        const cancelBtn = document.createElement('button');
        cancelBtn.type = 'button';
        cancelBtn.className = 'px-4 py-2 text-sm rounded-xl border border-border text-slate-600 hover:bg-slate-50';
        cancelBtn.textContent = cancelLabel;
        const okBtn = document.createElement('button');
        okBtn.type = 'button';
        okBtn.className = `px-4 py-2 text-sm rounded-xl text-white ${danger ? 'bg-red-600 hover:bg-red-500' : 'bg-primary hover:bg-indigo-500'}`;
        okBtn.textContent = confirmLabel;
        row.append(cancelBtn, okBtn);
        box.appendChild(row);
        overlay.appendChild(box);
        document.body.appendChild(overlay);

        const finish = (value) => {
            document.removeEventListener('keydown', onKey, true);
            overlay.remove();
            resolve(value);
        };
        const ok = () => finish(input ? field.value : true);
        const cancel = () => finish(input ? null : false);
        const onKey = (e) => {
            if (e.key === 'Escape') { e.preventDefault(); cancel(); }
            else if (e.key === 'Enter' && !e.shiftKey && (!input || e.ctrlKey || e.metaKey)) { e.preventDefault(); ok(); }
        };
        document.addEventListener('keydown', onKey, true);
        okBtn.addEventListener('click', ok);
        cancelBtn.addEventListener('click', cancel);
        overlay.addEventListener('click', (e) => { if (e.target === overlay) cancel(); });
        (field || okBtn).focus();
    });
}
const confirmDialog = (opts) => openDialog(opts);
const promptDialog = (opts) => openDialog({ ...opts, input: { placeholder: opts.placeholder || '', value: opts.value || '' } });

// Pace picker toggle logic
document.querySelectorAll('.pace-btn').forEach(btn => {
    btn.addEventListener('click', () => {
        const pace = btn.dataset.pace;
        onboardPace.value = pace;
        document.querySelectorAll('.pace-btn').forEach(b => {
            b.className = b.className
                .replace(/border-2 border-primary bg-primary\/5 text-primary/g, 'border border-border bg-surface text-slate-600')
                .replace(/border border-amber-400 bg-amber-50 text-amber-700/g, 'border border-border bg-surface text-slate-600')
                .replace(/border border-emerald-400 bg-emerald-50 text-emerald-700/g, 'border border-border bg-surface text-slate-600');
            b.style.boxShadow = '';
            b.querySelector('span:nth-child(3)').className = 'text-[9px] font-normal text-slate-400 text-center leading-tight';
        });
        if (pace === 'slow') {
            btn.classList.replace('border', 'border');
            btn.classList.add('border-amber-400', 'bg-amber-50', 'text-amber-700');
            btn.querySelector('span:nth-child(3)').className = 'text-[9px] font-normal text-amber-500 text-center leading-tight';
        } else if (pace === 'normal') {
            btn.classList.add('border-2', 'border-primary', 'bg-primary/5', 'text-primary');
            btn.style.boxShadow = '0 0 0 2px rgba(99,102,241,0.15)';
            btn.querySelector('span:nth-child(3)').className = 'text-[9px] font-normal text-indigo-400 text-center leading-tight';
        } else if (pace === 'fast') {
            btn.classList.add('border-emerald-400', 'bg-emerald-50', 'text-emerald-700');
            btn.querySelector('span:nth-child(3)').className = 'text-[9px] font-normal text-emerald-500 text-center leading-tight';
        }
    });
});

// ------------------------------------------------------------------ //
// Onboarding — Auth state (login vs register toggle)
// ------------------------------------------------------------------ //
let _studentAuthMode = 'login'; // 'login' | 'register'
const studentRegisterToggle = document.getElementById('studentRegisterToggle');
const startBtnLabel         = document.getElementById('startBtnLabel');
const studentAuthError      = document.getElementById('studentAuthError');
const onboardPassword       = document.getElementById('onboardPassword');

studentRegisterToggle.addEventListener('click', () => {
    _studentAuthMode = _studentAuthMode === 'login' ? 'register' : 'login';
    if (_studentAuthMode === 'register') {
        startBtnLabel.textContent = 'Register & Start Learning';
        studentRegisterToggle.textContent = 'Already have an account? Sign in';
    } else {
        startBtnLabel.textContent = 'Sign In & Start Learning';
        studentRegisterToggle.textContent = 'Register here';
    }
    studentAuthError.classList.add('hidden');
});

onboardingForm.addEventListener('submit', async (e) => {
    e.preventDefault();
    const studentId = onboardStudentId.value.trim();
    const password  = onboardPassword.value;
    const topic     = onboardTopic.value.trim();   // optional: empty means "continue where I left off"
    if (!studentId || !password) return;

    startBtn.disabled = true;
    startBtn.querySelector('i').className = 'fa-solid fa-circle-notch fa-spin';
    startBtnLabel.textContent = 'Please wait…';
    studentAuthError.classList.add('hidden');

    try {
        // 1. Authenticate (login or register)
        const authEndpoint = _studentAuthMode === 'register' ? '/api/auth/register' : '/api/auth/login';
        const authRes = await fetch(authEndpoint, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ user_id: studentId, password, role: 'student' }),
        });
        const authData = await authRes.json();
        if (!authRes.ok) {
            const msg = authData.detail || 'Authentication failed';
            studentAuthError.textContent = msg;
            studentAuthError.classList.remove('hidden');
            return;
        }

        // 2. Remember the sign-in (survives refresh) and the chosen pace for new chats
        state.authToken = authData.token;
        S.saveAuth(store, { token: authData.token, userId: authData.user_id || studentId, role: 'student' });
        S.setPace(store, onboardPace?.value || 'normal');
        onboardPassword.value = '';
        onboardTopic.value = '';

        // 3. Open the app: a new chat on the given topic, else the last / most recent chat
        await enterStudentApp(authData.user_id || studentId, { topic });

    } catch (err) {
        studentAuthError.textContent = err?.message || 'Could not connect to backend. Is the server running?';
        studentAuthError.classList.remove('hidden');
    } finally {
        startBtn.disabled = false;
        startBtn.querySelector('i').className = 'fa-solid fa-rocket';
        startBtnLabel.textContent = _studentAuthMode === 'register' ? 'Register & Start Learning' : 'Sign In & Start Learning';
    }
});

// ------------------------------------------------------------------ //
// Source / Sink Selection Modal
// ------------------------------------------------------------------ //
function showSourceSinkModal(concepts) {
    const listHtml = concepts.length > 0
        ? concepts.map(c => `
        <div style="background:#fffcf7; border:1px solid #e5ddd0; border-radius:12px; padding:12px; margin-bottom:8px; display:flex; gap:12px; align-items:start;">
            <div style="flex:1">
                <div style="font-weight:600; font-size:0.95rem; color:#334155; margin-bottom:4px;">${c.name}</div>
                <div style="font-size:0.75rem; color:#64748b; line-height:1.4;">${escapeHtml(c.desc || '')}</div>
            </div>
            <div style="display:flex; flex-direction:column; gap:8px; align-items:flex-end;">
                <label style="font-size:0.7rem; color:#10b981; display:flex; align-items:center; gap:4px; cursor:pointer;">
                    <input type="checkbox" name="source" value="${c.id}" class="accent-emerald-500"> I know this
                </label>
                <label style="font-size:0.7rem; color:#6366f1; display:flex; align-items:center; gap:4px; cursor:pointer;">
                    <input type="checkbox" name="sink" value="${c.id}" class="accent-indigo-500"> I want to learn this
                </label>
            </div>
        </div>
    `).join('')
        : `<div style="text-align:center; padding:48px 16px; color:#64748b;">
            <i class="fa-solid fa-file-arrow-up" style="font-size:2.5rem; margin-bottom:16px; display:block; color:#475569;"></i>
            <div style="font-size:1rem; font-weight:600; color:#94a3b8; margin-bottom:8px;">No concepts extracted yet</div>
            <div style="font-size:0.85rem; line-height:1.6;">Upload a PDF from the Knowledge Base panel on the right,<br>then click the 🧠 brain button to extract concepts,<br>and come back here to choose your learning path.</div>
        </div>`;

    const modal = document.createElement('div');
    modal.id = 'planSelectModal';
    modal.style.cssText = `
        position:fixed; inset:0; background:rgba(51,65,85,0.45); z-index:9999;
        display:flex; align-items:center; justify-content:center; backdrop-filter:blur(6px);`;

    modal.innerHTML = `
        <div style="background:#fffcf7; border:1px solid #e5ddd0; border-radius:24px; width:90%; max-width:800px; max-height:85vh; display:flex; flex-direction:column; overflow:hidden; box-shadow:0 25px 50px -12px rgba(79,70,229,0.12);">
            <div style="padding:24px 32px; border-bottom:1px solid #e5ddd0; background:#f7f4ef;">
                <h2 style="margin:0 0 8px; font-size:1.5rem; color:#1e293b; display:flex; align-items:center; gap:12px;">
                    <i class="fa-solid fa-route text-indigo-600"></i> Customize Your Path
                </h2>
                <p style="margin:0; font-size:0.9rem; color:#64748b;">
                    Select what you already know (sources) and what you want to achieve (targets). We'll compute the optimal route.
                </p>
            </div>

            <div style="padding:24px 32px; overflow-y:auto; flex:1;" class="custom-scrollbar">
                ${listHtml}
            </div>

            <div style="padding:24px 32px; border-top:1px solid #e5ddd0; background:#f7f4ef; display:flex; justify-content:space-between; align-items:center;">
                <button id="skipBtn" style="background:transparent; color:#64748b; border:1px solid #e5ddd0; padding:10px 20px; border-radius:10px; cursor:pointer; font-weight:500; transition:all 0.2s;">
                    Skip (Default Path)
                </button>
                <button id="computeBtn" style="background:#6366f1; color:white; border:none; padding:10px 24px; border-radius:10px; cursor:pointer; font-weight:600; display:flex; align-items:center; gap:8px; box-shadow:0 4px 14px 0 rgba(99,102,241,0.39); transition:all 0.2s;">
                    <i class="fa-solid fa-wand-magic-sparkles"></i> Compute Optimal Path
                </button>
            </div>
        </div>
    `;

    document.body.appendChild(modal);

    const computeBtn = modal.querySelector('#computeBtn');
    const skipBtn = modal.querySelector('#skipBtn');

    // Make mutually exclusive per concept
    modal.querySelectorAll('input[type="checkbox"]').forEach(cb => {
        cb.addEventListener('change', (e) => {
            if (e.target.checked) {
                const row = e.target.closest('div').parentElement;
                const other = e.target.name === 'source' ? 'sink' : 'source';
                const otherCb = row.querySelector(`input[name="${other}"]`);
                if (otherCb) otherCb.checked = false;
            }
        });
    });

    const finalizePath = async (sources, sinks) => {
        computeBtn.disabled = true;
        computeBtn.innerHTML = '<i class="fa-solid fa-circle-notch fa-spin"></i> Computing...';

        try {
            // 1. Run MSMS
            const msmsRes = await authFetch('/api/compute_path', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    student_id: state.studentId,
                    source_ids: sources,
                    sink_ids: sinks,
                    document_ids: state.documentIds,
                })
            });
            const pathData = await msmsRes.json();
            const conceptSequence = pathData.path || [];

            // 2. Save the plan to this chat (a new chat is created for it if needed)
            const sessionId = await ensureSession(state.topic || 'Learning plan');
            const planRes = await authFetch('/api/select_plan', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    student_id: state.studentId,
                    session_id: sessionId,
                    plan_id: 'custom_path',
                    concept_sequence: conceptSequence,
                    // "I already know this" marks: the Tutor will not teach them as a next concept.
                    known_concept_ids: sources,
                }),
            });
            if (!planRes.ok) throw new Error(await errorDetail(planRes, 'Saving the plan failed'));

            if (conceptSequence.length > 0) {
                showToast(`Learning path ready: ${conceptSequence.length} concepts.\n${(pathData.path_names || []).join(' → ')}`, 'success', { timeout: 8000 });
            } else {
                showToast(`The planner returned no concepts. ${pathData.message || ''}`, 'info');
            }

        } catch (err) {
            console.error(err);
            showToast(`Could not compute the learning path. ${err?.message || ''}`, 'error');
        }

        modal.remove();
        loadSessions();
        updateQuickPlanDropdown();
    };

    computeBtn.addEventListener('click', () => {
        const sources = Array.from(modal.querySelectorAll('input[name="source"]:checked')).map(cb => cb.value);
        const sinks = Array.from(modal.querySelectorAll('input[name="sink"]:checked')).map(cb => cb.value);
        finalizePath(sources, sinks);
    });

    skipBtn.addEventListener('click', () => {
        // Empty sources/sinks will fall back to default start/end nodes in the backend
        finalizePath([], []);
    });
}


function showShell(shell) {
    document.getElementById('bootSplash')?.classList.add('hidden');
    onboardingOverlay.classList.add('hidden');
    for (const el of [appShell, teacherShellEl()]) {
        if (!el) continue;
        el.classList.toggle('hidden', el !== shell);
        el.classList.toggle('flex', el === shell);
    }
}
const teacherShellEl = () => document.getElementById('teacherShell');

function showLogin(message = '') {
    document.getElementById('bootSplash')?.classList.add('hidden');
    appShell.classList.add('hidden');
    appShell.classList.remove('flex');
    teacherShellEl()?.classList.add('hidden');
    teacherShellEl()?.classList.remove('flex');
    onboardingOverlay.classList.remove('hidden', 'fade-out');
    if (message) {
        studentAuthError.textContent = message;
        studentAuthError.classList.remove('hidden');
    }
}

function launchApp() {
    showShell(appShell);
    sidebarStudentId.textContent = state.studentId;
    chatInput.focus();
}

// Signed-in student: show the app, then open a chat (new on `topic`, else from URL / last / recent).
async function enterStudentApp(studentId, { topic = '' } = {}) {
    state.studentId = studentId;
    launchApp();
    // Until the right chat is open: a loading line, and no sending (nothing can race the choice).
    showChatLoading();
    setComposerEnabled(false);
    try {
        const sessions = await loadSessions();
        if (topic) {
            try {
                const session = await createSession(topic);
                if (await openSession(session.session_id)) { loadSessions(); return; }
            } catch (err) {
                showToast(err?.message || 'Could not create the chat.', 'error');
            }
        }
        const choice = S.pickSessionToOpen({
            route: S.parseRoute(location.hash),
            lastSessionId: S.getLastSession(store, studentId),
            sessions,
        });
        if (choice.action === 'open' && await openSession(choice.sessionId, { replaceUrl: true })) return;
        startNewChat({ replaceUrl: true });
    } finally {
        setComposerEnabled(true);
        chatInput.focus();
        loadDocuments();  // after the chat list: the documents query is the slow one
    }
}

function showChatLoading() {
    chatContainer.innerHTML = `
        <div class="h-full flex items-center justify-center text-slate-400 text-sm gap-2">
            <i class="fa-solid fa-circle-notch fa-spin text-indigo-400"></i> Loading your chats…
        </div>`;
    setHeaderTitle('Loading…');
}

function setComposerEnabled(enabled) {
    chatInput.disabled = !enabled;
    sendBtn.disabled = !enabled;
}

// Restore a saved sign-in on page load (GET /api/auth/me validates the stored token).
async function bootstrap() {
    const auth = S.loadAuth(store);
    if (!auth) { showLogin(); return; }
    document.getElementById('bootSplash')?.classList.remove('hidden');
    onboardingOverlay.classList.add('hidden');
    state.authToken = auth.token;
    let me;
    try {
        const res = await fetch('/api/auth/me', { headers: { Authorization: `Bearer ${auth.token}` } });
        if (res.status === 401) {
            S.clearAuth(store);
            state.authToken = '';
            showLogin('Your session expired. Please sign in again.');
            return;
        }
        if (!res.ok) throw new Error(`server error ${res.status}`);
        me = await res.json();
    } catch (err) {
        // Keep the stored sign-in: the server may just be restarting.
        showLogin('Could not reach the server to restore your session. Is it running? Refresh to try again.');
        return;
    }
    if (me.role === 'teacher') await enterTeacherApp(me.user_id);
    else await enterStudentApp(me.user_id);
}

// Sign out (button, or an expired token): revoke the token, forget it, back to the sign-in screen.
let _signingOut = false;
async function signOut({ message = '', revoke = true } = {}) {
    if (_signingOut) return;
    _signingOut = true;
    try {
        if (state.abortController) state.abortController.abort();
        if (revoke && state.authToken) {
            await fetch('/api/auth/logout', { method: 'POST', headers: { Authorization: `Bearer ${state.authToken}` } }).catch(() => {});
        }
        S.clearAuth(store);
        Object.assign(state, { studentId: '', topic: '', sessionId: null, chatHistory: [], authToken: '',
                               teacherId: '', selectedStudentId: '', isProcessing: false,
                               documentIds: null, myDocuments: [] });
        clearChat();
        sessionList.innerHTML = '';
        history.replaceState(null, '', location.pathname + location.search);
        document.title = 'GraphMASAL';
        showLogin(message);
    } finally {
        _signingOut = false;
    }
}

// ------------------------------------------------------------------ //
// Chats: new / open / delete, and the URL (#/c/<id>, #/new)
// ------------------------------------------------------------------ //
function setHeaderTitle(title) {
    headerTopic.textContent = title;
    document.title = `${title} · GraphMASAL`;
}

function navigateTo(sessionId, { replace = false } = {}) {
    const hash = S.routeFor(sessionId);
    if (location.hash === hash) return;
    history[replace ? 'replaceState' : 'pushState'](null, '', hash);
}

function saveCurrentDraft() {
    if (state.studentId) S.setDraft(store, state.studentId, state.sessionId, chatInput.value);
}

function restoreDraft() {
    chatInput.value = state.studentId ? S.getDraft(store, state.studentId, state.sessionId) : '';
    autoGrowComposer();
}

function busyGuard() {
    if (!state.isProcessing) return false;
    showToast('Wait for the current answer to finish, or press Stop.', 'info');
    return true;
}

// A new chat is not stored until its first message (or a learning plan) needs it: ensureSession.
function startNewChat({ replaceUrl = false } = {}) {
    if (busyGuard()) return;
    saveCurrentDraft();
    state.sessionId = null;
    state.topic = '';
    state.chatHistory = [];
    state.documentIds = null;           // a new chat uses all uploads until the student unticks one
    renderDocumentList(state.myDocuments);
    setHeaderTitle(S.DEFAULT_TITLE);
    clearChat();
    resetAgentBar();
    addWelcomeMessage();
    markActiveSession(null);
    navigateTo(null, { replace: replaceUrl });
    restoreDraft();
    updateQuickPlanDropdown();
    chatInput.focus();
}

newChatBtn.addEventListener('click', () => startNewChat());

async function createSession(topic) {
    const res = await authFetch('/api/sessions/new', {
        method: 'POST',
        body: JSON.stringify({ student_id: state.studentId, topic: topic || '', learning_pace: S.getPace(store),
                               document_ids: state.documentIds }),
    });
    if (!res.ok) throw new Error(await errorDetail(res, 'Could not create the chat'));
    return res.json();
}

// The current chat's id, creating the chat (titled from `titleHint`) if it is still unsaved.
async function ensureSession(titleHint) {
    if (state.sessionId) return state.sessionId;
    const session = await createSession(S.deriveTitle(titleHint));
    state.sessionId = session.session_id;
    state.topic = session.topic || '';
    setHeaderTitle(S.sessionTitle(session));
    S.setDraft(store, state.studentId, null, '');
    S.setLastSession(store, state.studentId, state.sessionId);
    navigateTo(state.sessionId, { replace: true });
    loadSessions();
    return state.sessionId;
}

async function openSession(sessionId, { updateUrl = true, replaceUrl = false } = {}) {
    if (busyGuard()) return false;
    let res;
    try {
        res = await authFetch(`/api/session/${encodeURIComponent(sessionId)}`);
    } catch (err) {
        showToast('Could not load that chat. Check your connection.', 'error');
        return false;
    }
    if (!res.ok) {
        if (res.status === 404) {
            if (S.getLastSession(store, state.studentId) === sessionId) S.setLastSession(store, state.studentId, null);
            showToast('That chat no longer exists.', 'info');
        } else if (res.status !== 401) {
            showToast(await errorDetail(res, 'Could not load that chat'), 'error');
        }
        return false;
    }
    const data = await res.json();
    saveCurrentDraft();

    state.sessionId = sessionId;
    state.topic = data.info?.topic || '';
    state.chatHistory = S.toChatHistory(data.history);
    state.documentIds = Array.isArray(data.info?.document_ids) ? data.info.document_ids : null;
    renderDocumentList(state.myDocuments);
    setHeaderTitle(S.sessionTitle(data.info));
    clearChat();
    resetAgentBar();

    if (!state.chatHistory.length) {
        addWelcomeMessage();
    } else {
        for (const msg of data.history || []) {
            if (!msg.content) continue;
            const div = appendMessage(msg.role, msg.content);
            if (msg.role === 'assistant') {
                addMessageActions(div, msg.content);
                if (msg.meta) appendTurnMeta(div, msg.meta);
            }
        }
    }
    scrollToBottom(true);
    markActiveSession(sessionId);
    S.setLastSession(store, state.studentId, sessionId);
    if (updateUrl) navigateTo(sessionId, { replace: replaceUrl });
    restoreDraft();
    updateQuickPlanDropdown();
    return true;
}

// Back / forward and hand-edited URLs.
window.addEventListener('popstate', handleRoute);
window.addEventListener('hashchange', handleRoute);
let _routeInFlight = null;  // popstate and hashchange both fire for one Back press
async function handleRoute() {
    if (!state.studentId || appShell.classList.contains('hidden')) return;
    if (_routeInFlight === location.hash) return;
    _routeInFlight = location.hash;
    try {
        const route = S.parseRoute(location.hash);
        if (route.view === 'chat' && route.sessionId !== state.sessionId) {
            if (!(await openSession(route.sessionId, { updateUrl: false }))) navigateTo(state.sessionId, { replace: true });
        } else if (route.view === 'new' && state.sessionId !== null) {
            startNewChat({ replaceUrl: true });
        }
    } finally {
        _routeInFlight = null;
    }
}

// ------------------------------------------------------------------ //
// Welcome message (not stored; shown in an empty chat)
// ------------------------------------------------------------------ //
const STARTER_PROMPTS = [
    "Let's begin",
    'What should I learn next?',
    "Quiz me on what I've learned so far",
    'Explain my current concept with an example',
];

function addWelcomeMessage() {
    const content = `👋 Hi${state.studentId ? ` **${state.studentId}**` : ''}! I'm your AI tutor.

I check what you already know, plan the best learning path for you, and teach you step by step. Your chats are saved automatically — pick up any of them from the sidebar, even after a refresh.

**Ask a question, or pick a starting point:**`;
    const div = appendMessage('assistant', content);
    const row = document.createElement('div');
    row.className = 'flex flex-wrap gap-2 mt-2';
    for (const prompt of STARTER_PROMPTS) {
        const chip = document.createElement('button');
        chip.type = 'button';
        chip.className = 'starter-chip text-xs px-3 py-1.5 rounded-full border border-indigo-200 text-indigo-700 bg-indigo-50 hover:bg-indigo-100 transition-colors';
        chip.textContent = prompt;
        chip.addEventListener('click', () => {
            if (state.isProcessing) return;
            chatInput.value = prompt;
            chatForm.requestSubmit();
        });
        row.appendChild(chip);
    }
    div.querySelector('.chat-bubble').appendChild(row);
}

// ------------------------------------------------------------------ //
// Session Sidebar
// ------------------------------------------------------------------ //
async function loadSessions() {
    if (!state.studentId) return [];
    try {
        const res = await authFetch('/api/sessions');
        if (!res.ok) throw new Error(`status ${res.status}`);
        const data = await res.json();
        state.activeSessions = data.sessions || [];
        renderSessionList(state.activeSessions);
    } catch (err) {
        console.warn('Failed to load sessions', err);
    }
    return state.activeSessions;
}

function renderSessionList(sessions) {
    sessionList.replaceChildren();
    if (!sessions.length) {
        sessionList.innerHTML = `
            <div class="text-center text-slate-500 text-xs py-8">
                <i class="fa-solid fa-comment-slash text-2xl mb-2 block"></i>
                No chats yet — say hello to start one
            </div>`;
        return;
    }
    for (const s of sessions) {
        const item = document.createElement('div');
        item.className = `session-item group ${s.session_id === state.sessionId ? 'active' : ''}`;
        item.dataset.id = s.session_id;
        item.tabIndex = 0;
        item.setAttribute('role', 'button');

        const top = document.createElement('div');
        top.className = 'flex items-center justify-between gap-2 mb-0.5';
        const left = document.createElement('div');
        left.className = 'flex items-center gap-1.5 min-w-0 flex-1';
        left.innerHTML = '<i class="fa-solid fa-book text-indigo-500 text-[9px] flex-shrink-0"></i>';
        const title = document.createElement('span');
        title.className = 'session-topic truncate';
        title.textContent = S.sessionTitle(s);
        title.title = S.sessionTitle(s);
        left.appendChild(title);
        const del = document.createElement('button');
        del.type = 'button';
        del.dataset.action = 'delete';
        del.title = 'Delete chat';
        del.className = 'delete-session-btn opacity-60 hover:opacity-100 text-red-500 hover:text-red-600 px-2 py-1 rounded flex-shrink-0 transition-all hover:bg-red-50';
        del.innerHTML = '<i class="fa-solid fa-trash-can text-sm"></i>';
        top.append(left, del);

        const meta = document.createElement('div');
        meta.className = 'session-meta flex gap-2';
        meta.textContent = `${s.turn_count || 0} turns · ${timeAgo(s.updated_at || s.created_at)}`;
        item.append(top, meta);
        sessionList.appendChild(item);
    }
}

function markActiveSession(sessionId) {
    sessionList.querySelectorAll('.session-item').forEach((el) => {
        el.classList.toggle('active', !!sessionId && el.dataset.id === sessionId);
    });
}

sessionList.addEventListener('click', (e) => {
    const item = e.target.closest('.session-item');
    if (!item) return;
    if (e.target.closest('[data-action="delete"]')) {
        e.stopPropagation();
        deleteSession(item.dataset.id);
    } else if (item.dataset.id !== state.sessionId) {
        openSession(item.dataset.id);
    }
});
sessionList.addEventListener('keydown', (e) => {
    const item = e.target.closest('.session-item');
    if (item && (e.key === 'Enter' || e.key === ' ') && !e.target.closest('button')) {
        e.preventDefault();
        if (item.dataset.id !== state.sessionId) openSession(item.dataset.id);
    }
});

async function deleteSession(sessionId) {
    const s = state.activeSessions.find((x) => x.session_id === sessionId);
    const ok = await confirmDialog({
        title: 'Delete this chat?',
        message: `"${S.sessionTitle(s)}" and its messages will be deleted. This cannot be undone.`,
        confirmLabel: 'Delete',
        danger: true,
    });
    if (!ok) return;
    try {
        const res = await authFetch(`/api/session/${encodeURIComponent(sessionId)}`, { method: 'DELETE' });
        if (!res.ok && res.status !== 404) throw new Error(await errorDetail(res, 'Delete failed'));
        S.setDraft(store, state.studentId, sessionId, '');
        if (S.getLastSession(store, state.studentId) === sessionId) S.setLastSession(store, state.studentId, null);
        if (state.sessionId === sessionId) {
            if (state.isProcessing && state.abortController) state.abortController.abort();
            state.isProcessing = false;
            startNewChat({ replaceUrl: true });
        }
        await loadSessions();
        showToast('Chat deleted.', 'success', { timeout: 2500 });
    } catch (err) {
        console.error(err);
        showToast(err?.message || 'Failed to delete the chat.', 'error');
    }
}

refreshSessionsBtn.addEventListener('click', loadSessions);

async function updateQuickPlanDropdown() {
    const listEl = document.getElementById('quickPlanList');
    if (!listEl) return;
    
    if (!state.studentId || !state.sessionId) {
        listEl.innerHTML = `<div class="text-xs text-slate-400 italic text-center py-4">No active session</div>`;
        return;
    }

    try {
        const res = await authFetch(`/api/knowledge_graph?student_id=${encodeURIComponent(state.studentId)}&session_id=${encodeURIComponent(state.sessionId)}`);
        const data = await res.json();
        
        const activePlan = data.active_plan || [];
        const currentConcept = data.current_concept || null;
        const allNodes = data.nodes || [];
        
        if (activePlan.length === 0) {
            listEl.innerHTML = `<div class="text-xs text-slate-400 italic text-center py-4">No active plan selected.<br>Click "Choose Learning Plan".</div>`;
            return;
        }

        const nodeMap = {};
        allNodes.forEach(n => {
            nodeMap[n.id] = n;
            // Initialize mastery baseline if it's not set, so we don't spam notifications on first turn
            if (typeof _lastMasteryMap !== 'undefined' && _lastMasteryMap[n.id] === undefined) {
                _lastMasteryMap[n.id] = n.mastery;
            }
        });

        let html = '';
        activePlan.forEach((id, idx) => {
            const node = nodeMap[id] || { name: id, mastery: 0 };
            const isMastered = node.mastery >= 0.8;
            const isCurrent = id === currentConcept;
            
            let icon = '<i class="fa-regular fa-circle text-slate-300"></i>';
            let textColor = 'text-slate-600';
            let bgClass = 'hover:bg-slate-50';
            
            if (isMastered) {
                icon = '<i class="fa-solid fa-circle-check text-emerald-500"></i>';
                textColor = 'text-slate-400 line-through';
            } else if (isCurrent) {
                icon = '<i class="fa-solid fa-crosshairs text-indigo-600"></i>';
                textColor = 'text-indigo-700 font-bold';
                bgClass = 'bg-indigo-50 border border-indigo-100';
            }
            
            html += `
                <div class="flex items-center gap-2 p-2 rounded-lg ${bgClass} transition-colors">
                    <span class="text-[10px] text-slate-400 font-mono w-4">${idx + 1}.</span>
                    <div class="flex-shrink-0 w-4 flex justify-center">${icon}</div>
                    <span class="text-xs truncate ${textColor}" title="${escapeHtml(node.name)}">${escapeHtml(node.name)}</span>
                    ${!isMastered && node.mastery > 0 ? `<span class="ml-auto flex-shrink-0 text-[10px] font-semibold text-amber-600" title="Mastered at ${S.masteryPct(S.MASTERY_THRESHOLD)}%">${S.progressBadge(node.mastery)}</span>` : ''}
                </div>
            `;
        });
        
        listEl.innerHTML = html;
    } catch (err) {
        console.error('Failed to update quick plan', err);
        listEl.innerHTML = `<div class="text-xs text-red-400 italic text-center py-4">Failed to load plan</div>`;
    }
}

// ------------------------------------------------------------------ //
// Chat
// ------------------------------------------------------------------ //
function clearChat() {
    chatContainer.innerHTML = '';
    traceLogs.innerHTML = '';
    toggleTraceBtn.classList.add('hidden');
    tracePanel.classList.add('hidden');
}

function appendMessage(role, content) {
    const div = document.createElement('div');
    div.className = 'flex gap-3 message-appear';

    if (role === 'user') {
        div.classList.add('flex-row-reverse');
        div.innerHTML = `
            <div class="w-8 h-8 rounded-full bg-card border border-border flex-shrink-0 flex items-center justify-center text-slate-500 text-xs mt-0.5">
                <i class="fa-regular fa-user"></i>
            </div>
            <div class="bg-primary/90 text-white rounded-2xl rounded-tr-none px-4 py-3 max-w-[80%] text-sm leading-relaxed shadow-md chat-bubble">
                ${renderMarkdown(content)}
            </div>`;
    } else {
        div.innerHTML = `
            <div class="w-8 h-8 rounded-full bg-gradient-to-br from-primary to-accent flex-shrink-0 flex items-center justify-center text-white text-xs mt-0.5 shadow-md shadow-primary/30">
                <i class="fa-solid fa-robot"></i>
            </div>
            <div class="bg-card border border-border rounded-2xl rounded-tl-none px-4 py-3 max-w-[80%] text-sm leading-relaxed text-slate-800 shadow-sm chat-bubble">
                ${content ? renderMarkdown(content) : typingDots()}
            </div>`;
    }

    chatContainer.appendChild(div);
    scrollToBottom();
    return div;
}

function typingDots() {
    return `<div id="typingIndicator" class="flex flex-col gap-1.5 justify-center">
        <div class="flex items-center gap-1 h-3">
            <div class="typing-dot"></div><div class="typing-dot"></div><div class="typing-dot"></div>
        </div>
        <span class="status-text text-[10px] text-slate-500 italic font-semibold">Getting ready to help you…</span>
    </div>`;
}

// ------------------------------------------------------------------ //
// Scrolling: follow new text only while the reader is at the bottom
// ------------------------------------------------------------------ //
const jumpToLatestBtn = document.getElementById('jumpToLatestBtn');

function scrollToBottom(force = false) {
    if (force) state.stickToBottom = true;
    if (state.stickToBottom) chatContainer.scrollTop = chatContainer.scrollHeight;
    updateJumpButton();
}
function updateJumpButton() {
    if (!jumpToLatestBtn) return;
    const overflow = chatContainer.scrollHeight > chatContainer.clientHeight + 4;
    jumpToLatestBtn.classList.toggle('hidden', state.stickToBottom || !overflow);
}
chatContainer.addEventListener('scroll', () => {
    state.stickToBottom = S.isNearBottom(chatContainer);
    updateJumpButton();
}, { passive: true });
jumpToLatestBtn?.addEventListener('click', () => {
    chatContainer.scrollTo({ top: chatContainer.scrollHeight, behavior: 'smooth' });
    state.stickToBottom = true;
    updateJumpButton();
});

// ------------------------------------------------------------------ //
// Message actions: Copy (finished answers) and Retry (failed or stopped turns)
// ------------------------------------------------------------------ //
function actionRow(messageDiv) {
    const bubble = messageDiv.querySelector('.chat-bubble');
    const parent = bubble && bubble.parentElement ? bubble.parentElement : messageDiv;
    let row = parent.querySelector(':scope > .message-actions');
    if (!row) {
        row = document.createElement('div');
        row.className = 'message-actions flex items-center gap-1 mt-1 text-slate-400';
        parent.appendChild(row);
    }
    return row;
}

function actionButton(icon, label) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'text-[11px] px-2 py-1 rounded-md hover:bg-slate-100 hover:text-slate-700 transition-colors flex items-center gap-1';
    btn.innerHTML = `<i class="fa-regular ${icon}"></i>`;
    btn.append(document.createTextNode(` ${label}`));
    btn.title = label;
    return btn;
}

function addMessageActions(messageDiv, markdown) {
    if (!messageDiv || !markdown) return;
    const copy = actionButton('fa-copy', 'Copy');
    copy.addEventListener('click', async () => {
        try {
            await navigator.clipboard.writeText(markdown);
            showToast('Copied to clipboard.', 'success', { timeout: 1800 });
        } catch (_) {
            showToast('Could not copy: the browser blocked clipboard access.', 'error');
        }
    });
    actionRow(messageDiv).appendChild(copy);
}

function addRetryButton(assistantDiv, userDiv, text) {
    const retry = actionButton('fa-rotate-right', 'Retry');
    retry.classList.add('text-indigo-600');
    retry.addEventListener('click', () => {
        if (state.isProcessing) return;
        assistantDiv.remove();
        userDiv.remove();
        chatInput.value = text;
        chatForm.requestSubmit();
    });
    actionRow(assistantDiv).appendChild(retry);
}

// ------------------------------------------------------------------ //
// Composer: grows with its text, Enter sends, Shift+Enter is a new line, drafts survive refresh
// ------------------------------------------------------------------ //
const stopBtn = document.getElementById('stopBtn');
const COMPOSER_MAX_PX = 200;

function autoGrowComposer() {
    chatInput.style.height = 'auto';
    chatInput.style.height = `${Math.min(chatInput.scrollHeight, COMPOSER_MAX_PX)}px`;
    chatInput.style.overflowY = chatInput.scrollHeight > COMPOSER_MAX_PX ? 'auto' : 'hidden';
}

chatInput.addEventListener('keydown', (e) => {
    if (S.isSendKey(e)) {
        e.preventDefault();
        if (!state.isProcessing) chatForm.requestSubmit();
    }
});
chatInput.addEventListener('input', () => {
    autoGrowComposer();
    saveCurrentDraft();
});

function setBusy(busy) {
    sendBtn.classList.toggle('hidden', busy);
    stopBtn?.classList.toggle('hidden', !busy);
    sendBtn.disabled = busy;
}
stopBtn?.addEventListener('click', () => {
    if (state.abortController) state.abortController.abort();
});

chatForm.addEventListener('submit', async (e) => {
    e.preventDefault();
    const text = chatInput.value.trim();
    if (!text || state.isProcessing) return;

    // A new chat is stored now, titled from its first message.
    state.isProcessing = true;
    let sessionId;
    try {
        sessionId = await ensureSession(text);
    } catch (err) {
        state.isProcessing = false;
        showToast(err?.message || 'Could not start the chat.', 'error');
        return;
    }

    state.stickToBottom = true;
    const userDiv = appendMessage('user', text);
    chatInput.value = '';
    autoGrowComposer();
    S.setDraft(store, state.studentId, sessionId, '');
    toggleTraceBtn.classList.remove('hidden');

    // Placeholder assistant bubble
    const assistantDiv = appendMessage('assistant', '');
    const bubbleContent = assistantDiv.querySelector('.chat-bubble');

    const controller = new AbortController();
    state.abortController = controller;
    let stopped = false;
    setBusy(true);
    updateAgentBar('router');

    try {
        const res = await authFetch('/api/chat', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            signal: controller.signal,
            body: JSON.stringify({
                session_id: sessionId,
                student_id: state.studentId,
                topic: state.topic,
                message: text,
                chat_history: state.chatHistory,
            }),
        });

        if (!res.ok) {
            // 403 (not your session), 422 (empty or oversized message), ...: show the server's reason.
            let detail = `API error (${res.status})`;
            try {
                const errData = await res.json();
                if (errData && errData.detail) {
                    detail = typeof errData.detail === 'string' ? errData.detail : JSON.stringify(errData.detail);
                }
            } catch (_) {}
            const apiErr = new Error(detail);
            apiErr.isApiError = true;
            throw apiErr;
        }

        const reader = res.body.getReader();
        const decoder = new TextDecoder('utf-8');
        let fullResponse = '';
        let draft = '';
        let turnError = null;
        let sawDone = false;
        let renderQueued = false;
        bubbleContent.innerHTML = ''; // strip typing dots

        // Tokens can arrive faster than the screen refreshes: re-render the draft once per frame.
        const renderDraft = () => {
            if (renderQueued) return;
            renderQueued = true;
            requestAnimationFrame(() => {
                renderQueued = false;
                if (fullResponse || turnError) return;  // the final message already replaced the draft
                bubbleContent.innerHTML = renderMarkdown(draft);  // sanitized (public/js/safe_html.js)
                scrollToBottom();
            });
        };

        const handleEvent = (eventType, dataStr) => {
            let data;
            try {
                data = JSON.parse(dataStr);
            } catch (parseErr) {
                console.warn('Unparseable SSE data for event', eventType, dataStr);
                return;
            }
            if (eventType === 'node_update') {
                updateAgentBar(String(data.node || '').toLowerCase());
                appendTraceEntry(data.node, data.state);

            } else if (eventType === 'token') {
                draft += data.delta || '';
                renderDraft();

            } else if (eventType === 'message') {
                // The authoritative final answer: it replaces the streamed draft (CRAG may have
                // corrected it, and video suggestions are appended).
                fullResponse = data.content;
                bubbleContent.innerHTML = renderMarkdown(fullResponse);
                scrollToBottom();

            } else if (eventType === 'warning') {
                console.warn('Tutor pipeline warning:', data);
                appendTraceEntry('warning', data);

            } else if (eventType === 'turn_meta') {
                appendTraceEntry('turn_meta', data);
                appendTurnMeta(assistantDiv, data);

            } else if (eventType === 'done') {
                sawDone = true;
                resetAgentBar();

            } else if (eventType === 'error') {
                turnError = data.detail || 'Unknown error';
                if (!fullResponse) {
                    // No answer yet: the error replaces the draft. An answer that already
                    // arrived stays visible, with the error noted under it (finalizeTurn).
                    const errSpan = document.createElement('span');
                    errSpan.className = 'text-red-400';
                    errSpan.textContent = `Error: ${turnError}`;
                    bubbleContent.replaceChildren(errSpan);
                }
                resetAgentBar();
            }
        };

        // SSE framing (buffered across network chunks; CRLF-safe): public/js/sse_parser.js
        const parser = createSseParser(handleEvent);
        try {
            while (true) {
                const { value, done } = await reader.read();
                if (done) {
                    parser.end(decoder.decode());
                    break;
                }
                parser.push(decoder.decode(value, { stream: true }));
            }
        } catch (readErr) {
            if (readErr?.name !== 'AbortError') throw readErr;
            stopped = true;  // Stop pressed: no `done`, so finalizeTurn treats the turn as interrupted
        }

        // How the turn ended decides what is shown and what is committed (public/js/chat_turn.js).
        // An unverified draft from an interrupted stream is never committed as a finished turn.
        const outcome = finalizeTurn({ sawDone, turnError, finalMessage: fullResponse, draft });
        if (outcome.displayMarkdown !== null) {
            bubbleContent.innerHTML = renderMarkdown(outcome.displayMarkdown);
        }
        if (stopped && outcome.status === 'interrupted') {
            outcome.notice = outcome.commit
                ? 'You stopped this turn after the answer arrived; it may not have been saved.'
                : 'You stopped this answer. Any text above is an unverified draft and was not saved.';
        }
        if (outcome.notice) {
            appendTurnNotice(assistantDiv, outcome.notice, outcome.status);
        }
        if (outcome.status === 'interrupted') {
            resetAgentBar();
        }
        if (outcome.commit) {
            state.chatHistory.push({ role: 'user', content: text });
            state.chatHistory.push({ role: 'assistant', content: outcome.assistantContent });
            addMessageActions(assistantDiv, outcome.assistantContent);
        } else {
            addRetryButton(assistantDiv, userDiv, text);
        }

        // Refresh sidebar + graph after turn completes
        loadSessions();
        updateQuickPlanDropdown();
        refreshGraphAfterTurn();  // silently re-fetches mastery, updates graph colors live

    } catch (err) {
        const errSpan = document.createElement('span');
        errSpan.className = err?.name === 'AbortError' ? 'text-slate-500 italic' : 'text-red-400';
        errSpan.textContent = err?.name === 'AbortError'
            ? 'Stopped before any answer arrived.'
            : (err && err.isApiError ? `Error: ${err.message}` : 'Connection error. Is the server running?');
        bubbleContent.replaceChildren(errSpan);
        addRetryButton(assistantDiv, userDiv, text);
        resetAgentBar();
    } finally {
        state.isProcessing = false;
        state.abortController = null;
        setBusy(false);
        chatInput.focus();
    }
});

// ------------------------------------------------------------------ //
// Agent Bar
// ------------------------------------------------------------------ //
const AGENT_ORDER = ['router', 'diagnoser', 'planner', 'tutor'];
const FRIENDLY_STATUSES = {
    'router': 'Understanding your question…',
    'diagnoser': 'Checking what you already know…',
    'planner': 'Planning the best way to teach this…',
    'tutor': 'Preparing your answer…',
};

function updateAgentBar(activeNode) {
    const nodeKey = (activeNode || '').toLowerCase();
    // Nodes without a chip (memoryrecall, memorywriter) must not mark every chip as done.
    if (!AGENT_ORDER.includes(nodeKey)) return;
    const chips = agentPipeline.querySelectorAll('.agent-chip');
    let foundActive = false;
    chips.forEach(chip => {
        const name = chip.dataset.agent;
        chip.classList.remove('active', 'done');
        if (name === nodeKey) {
            chip.classList.add('active');
            foundActive = true;
        } else if (!foundActive) {
            chip.classList.add('done');
        }
    });

    const statusTextEl = document.querySelector('#typingIndicator .status-text');
    if (statusTextEl) {
        statusTextEl.textContent = FRIENDLY_STATUSES[nodeKey] || 'Almost there…';
    }
}

function resetAgentBar() {
    agentPipeline.querySelectorAll('.agent-chip').forEach(c => c.classList.remove('active', 'done'));
}

// A warning line under an assistant bubble (interrupted stream, error after the answer). Text only.
function appendTurnNotice(messageDiv, text, status) {
    if (!messageDiv || !text) return;
    const note = document.createElement('div');
    note.className = `turn-notice text-[11px] mt-1 font-medium ${status === 'error' ? 'text-red-500' : 'text-amber-600'}`;
    note.textContent = `⚠ ${text}`;
    const bubble = messageDiv.querySelector('.chat-bubble');
    (bubble && bubble.parentElement ? bubble.parentElement : messageDiv).appendChild(note);
}

// A one-line routing/latency footnote under an assistant bubble, from the SSE turn_meta event.
function appendTurnMeta(messageDiv, meta) {
    if (!messageDiv || !meta) return;
    const rm = meta.route_meta || {};
    const parts = [];
    const checkChip = S.checkGradeChip(meta.check_grade);
    if (checkChip) parts.push(checkChip);
    if (meta.route) parts.push(`route: ${meta.route}`);
    if (rm.tier) parts.push(rm.decided_by === 'rule' ? `tier 1 (${rm.rule})` : `tier ${rm.tier}`);
    const t = meta.timing || {};
    if (typeof t.ttft_ms === 'number') parts.push(`first text ${(t.ttft_ms / 1000).toFixed(1)} s`);
    if (typeof t.total_ms === 'number') parts.push(`total ${(t.total_ms / 1000).toFixed(1)} s`);
    if ((meta.mastery_write_errors || []).length) parts.push(`${meta.mastery_write_errors.length} mastery write(s) skipped`);
    if ((meta.pipeline_warnings || []).length) parts.push(`${meta.pipeline_warnings.length} warning(s)`);
    if (!parts.length) return;
    const note = document.createElement('div');
    note.className = 'turn-meta text-[10px] text-slate-500 mt-1';
    note.textContent = parts.join(' · ');
    const bubble = messageDiv.querySelector('.chat-bubble');
    (bubble && bubble.parentElement ? bubble.parentElement : messageDiv).appendChild(note);
}

// ------------------------------------------------------------------ //
// Trace Panel
// ------------------------------------------------------------------ //
function appendTraceEntry(node, stateObj) {
    const div = document.createElement('div');
    div.className = 'flex gap-1.5';
    // textContent, not innerHTML: node state carries LLM- and user-derived text.
    const label = document.createElement('span');
    label.className = 'text-indigo-400 font-bold flex-shrink-0';
    label.textContent = `[${node}]`;
    const body = document.createElement('span');
    body.className = 'text-gray-500 break-all';
    body.textContent = JSON.stringify(stateObj);
    div.append(label, body);
    traceLogs.appendChild(div);
    traceLogs.scrollTop = traceLogs.scrollHeight;
}

toggleTraceBtn.addEventListener('click', () => {
    tracePanel.classList.remove('hidden');
});
closeTraceBtn.addEventListener('click', () => {
    tracePanel.classList.add('hidden');
});

// ------------------------------------------------------------------ //
// PDF Upload
// ------------------------------------------------------------------ //
dropZone.addEventListener('click', () => pdfUpload.click());
dropZone.addEventListener('dragover', (e) => { e.preventDefault(); dropZone.classList.add('border-primary/50'); });
dropZone.addEventListener('dragleave', () => dropZone.classList.remove('border-primary/50'));
dropZone.addEventListener('drop', async (e) => {
    e.preventDefault();
    dropZone.classList.remove('border-primary/50');
    const file = e.dataTransfer.files[0];
    if (file && file.type === 'application/pdf') await uploadFile(file);
});

pdfUpload.addEventListener('change', async (e) => {
    const file = e.target.files[0];
    if (file) await uploadFile(file);
});

async function uploadFile(file) {
    uploadStatus.classList.remove('hidden');
    uploadStatus.innerHTML = `
        <div class="h-1 w-full bg-border rounded-full overflow-hidden">
            <div class="h-full bg-primary animate-pulse w-full rounded-full"></div>
        </div>
        <p class="text-[10px] text-center text-primary mt-1">Ingesting PDF…</p>`;

        const formData = new FormData();
        const stdId = window.studentId || state.studentId || 'default-student';
        formData.append('student_id', stdId);
        formData.append('file', file);

        try {
            const res = await authFetch('/api/upload_pdf', { method: 'POST', body: formData });
            const data = await res.json();

        if (res.ok) {
            uploadStatus.innerHTML = `<p class="text-[10px] text-center text-emerald-400 font-medium mt-1">
                <i class="fa-solid fa-check mr-1"></i>${data.chunk_count} chunks + ${data.concept_count ?? 0} concepts added from "${escapeHtml(data.file_name)}"
            </p>`;
            // A chat that uses only some uploads also uses the one just added.
            if (Array.isArray(state.documentIds) && data.document_id && !state.documentIds.includes(data.document_id)) {
                await saveDocumentSelection([...state.documentIds, data.document_id]);
            }
            loadDocuments();
        } else {
            uploadStatus.innerHTML = `<p class="text-[10px] text-center text-red-400 mt-1">Error: ${data.detail}</p>`;
        }
    } catch (err) {
        uploadStatus.innerHTML = `<p class="text-[10px] text-center text-red-400 mt-1">Network Error</p>`;
    }

    setTimeout(() => uploadStatus.classList.add('hidden'), 6000);
    pdfUpload.value = '';
}

// ------------------------------------------------------------------ //
// Document List
// ------------------------------------------------------------------ //
async function loadDocuments() {
    try {
        const stdId = window.studentId || state.studentId || 'default-student';
        const res = await authFetch(`/api/documents?student_id=${encodeURIComponent(stdId)}`);
        const data = await res.json();
        renderDocumentList(data.documents || []);
    } catch (err) {
        console.warn('Failed to load documents', err);
    }
}

function renderDocumentList(docs) {
    state.myDocuments = docs || [];
    if (!state.myDocuments.length) {
        documentList.innerHTML = `
            <div class="text-center text-gray-600 text-xs py-8">
                <i class="fa-solid fa-file-pdf text-2xl mb-2 block"></i>
                No documents uploaded
            </div>`;
        return;
    }
    const allIds = state.myDocuments.map(d => d.document_id);
    const summary = S.documentSelectionSummary(state.documentIds, allIds);
    documentList.innerHTML = `
        <div class="doc-scope-note" title="Untick a document to keep it out of this chat's answers and learning plans. The built-in course material is always used.">
            <i class="fa-solid fa-filter text-[10px]"></i> ${escapeHtml(summary)}
        </div>` + state.myDocuments.map(d => {
        const used = S.isDocumentSelected(state.documentIds, d.document_id);
        return `
        <div class="doc-item ${used ? '' : 'doc-unused'}" data-doc-id="${escapeHtml(d.document_id)}">
            <input type="checkbox" class="doc-use" ${used ? 'checked' : ''}
                   aria-label="Use ${escapeHtml(d.file_name)} in this chat" title="Use in this chat">
            <i class="fa-solid fa-file-pdf text-red-500 text-xs flex-shrink-0"></i>
            <span class="doc-name" title="${escapeHtml(d.file_name)}">${escapeHtml(d.file_name)}</span>
            <span class="doc-chunks">${d.chunk_count} chunks</span>
            <button type="button" class="doc-delete" data-action="delete-doc"
                    aria-label="Delete ${escapeHtml(d.file_name)}" title="Delete document">
                <i class="fa-solid fa-trash-can text-[11px]"></i>
            </button>
        </div>`;
    }).join('');
}

// Save which uploads the current chat uses. A chat not stored yet keeps the choice until it is created.
async function saveDocumentSelection(next) {
    const prev = state.documentIds;
    state.documentIds = next;
    renderDocumentList(state.myDocuments);
    if (!state.sessionId) return true;
    try {
        const res = await authFetch(`/api/session/${encodeURIComponent(state.sessionId)}/documents`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ document_ids: next }),
        });
        if (!res.ok) throw new Error(await errorDetail(res, "Could not update this chat's documents"));
        updateQuickPlanDropdown();
        return true;
    } catch (err) {
        state.documentIds = prev;
        renderDocumentList(state.myDocuments);
        showToast(err.message, 'error');
        return false;
    }
}

async function deleteDocument(documentId) {
    const doc = state.myDocuments.find(d => d.document_id === documentId);
    const name = doc ? doc.file_name : documentId;
    if (!(await confirmDialog({
        title: 'Delete this document?',
        message: `"${name}" will be removed from your knowledge base: its text, the concepts extracted only from it, and your progress on those concepts. Your chats are kept. This cannot be undone.`,
        confirmLabel: 'Delete document', danger: true,
    }))) return;
    try {
        const res = await authFetch(`/api/documents/${encodeURIComponent(documentId)}`, { method: 'DELETE' });
        if (!res.ok) throw new Error(await errorDetail(res, 'Could not delete the document'));
        if (Array.isArray(state.documentIds)) state.documentIds = state.documentIds.filter(id => id !== documentId);
        showToast(`Deleted "${name}".`, 'success');
        await loadDocuments();
        updateQuickPlanDropdown();
    } catch (err) {
        showToast(err.message, 'error');
    }
}

documentList.addEventListener('change', (e) => {
    const box = e.target.closest('.doc-use');
    const item = box && box.closest('.doc-item');
    if (!item) return;
    const allIds = state.myDocuments.map(d => d.document_id);
    saveDocumentSelection(S.toggleDocumentSelection(state.documentIds, allIds, item.dataset.docId, box.checked));
});
documentList.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-action="delete-doc"]');
    const item = btn && btn.closest('.doc-item');
    if (item) deleteDocument(item.dataset.docId);
});

refreshDocsBtn.addEventListener('click', loadDocuments);

// ------------------------------------------------------------------ //
// Extract Concepts (Backfill)
// ------------------------------------------------------------------ //
if (extractConceptsBtn) {
    extractConceptsBtn.addEventListener('click', async () => {
        const orig = extractConceptsBtn.innerHTML;
        extractConceptsBtn.innerHTML = '<i class="fa-solid fa-circle-notch fa-spin text-xs"></i>';
        extractConceptsBtn.disabled = true;
        try {
            const stdId = window.studentId || state.studentId || 'default-student';
            const res = await authFetch('/api/extract_concepts', { 
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ student_id: stdId })
            });
            const data = await res.json();
            if (res.ok) {
                showToast(`✅ Extracted ${data.total_concepts} concepts from ${(data.documents||[]).length} document(s). Use Choose Learning Plan to get a path.`, 'success');
            } else {
                showToast(`Error: ${data.detail}`, 'error');
            }
        } catch (err) {
            showToast('Failed to extract concepts: ' + err.message, 'error');
        } finally {
            extractConceptsBtn.innerHTML = orig;
            extractConceptsBtn.disabled = false;
        }
    });
}

const choosePlanBtn = document.getElementById('choosePlanBtn');
const clearDocsBtn  = document.getElementById('clearDocsBtn');

// ------------------------------------------------------------------ //
// Choose Plan (from inside active chat)
// ------------------------------------------------------------------ //
if (choosePlanBtn) {
    choosePlanBtn.addEventListener('click', async () => {
        if (!state.studentId) {
            showToast('Please sign in first.', 'info');
            return;
        }
        choosePlanBtn.disabled = true;
        choosePlanBtn.innerHTML = '<i class="fa-solid fa-circle-notch fa-spin"></i> Loading…';
        try {
            // First, auto-extract concepts using the correct studentId
            await authFetch('/api/extract_concepts', {
                method: 'POST',
                body: JSON.stringify({ student_id: state.studentId })
            });
            const res = await authFetch(`/api/concepts?student_id=${encodeURIComponent(state.studentId)}${S.documentIdsQuery(state.documentIds)}`);
            const data = await res.json();
            const concepts = data.concepts || [];
            // Always show the modal — if no concepts, it shows a helpful message inside
            showSourceSinkModal(concepts);
        } catch (err) {
            showSourceSinkModal([]);  // show empty modal with message
        } finally {
            choosePlanBtn.disabled = false;
            choosePlanBtn.innerHTML = '<i class="fa-solid fa-map-marked-alt"></i> Choose Learning Plan';
        }
    });
}


// ------------------------------------------------------------------ //
// Reset
// ------------------------------------------------------------------ //
resetDataBtn.addEventListener('click', async () => {
    if (!(await confirmDialog({ title: 'Reset all your data?', message: `Every chat, mastery score and uploaded document of "${state.studentId}" will be deleted. This cannot be undone.`, confirmLabel: 'Reset everything', danger: true }))) return;
    try {
        const res = await authFetch('/api/reset', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ student_id: state.studentId }),
        });
        if (res.ok) {
            showToast('All your data was cleared. Starting fresh!', 'success');
            S.setLastSession(store, state.studentId, null);
            state.sessionId = null;
            startNewChat({ replaceUrl: true });
            loadSessions();
            loadDocuments();
        } else {
            showToast(await errorDetail(res, 'Reset failed'), 'error');
        }
    } catch (err) {
        showToast('Failed to reset data.', 'error');
    }
});

clearDocsBtn.addEventListener('click', async () => {
    const stdId = window.studentId || state.studentId || 'default-student';
    if (!(await confirmDialog({ title: 'Delete all your documents?', message: `All PDFs uploaded by "${stdId}" will be removed from the knowledge base. This cannot be undone.`, confirmLabel: 'Delete documents', danger: true }))) return;
    clearDocsBtn.disabled = true;
    clearDocsBtn.innerHTML = '<i class="fa-solid fa-circle-notch fa-spin mr-1"></i> Deleting…';
    try {
        const res = await authFetch(`/api/documents?student_id=${encodeURIComponent(stdId)}`, { method: 'DELETE' });
        const data = await res.json();
        if (res.ok) {
            state.documentIds = null;
            loadDocuments();
            updateQuickPlanDropdown();
            showToast('All your documents were removed from the knowledge base.', 'success');
        } else {
            showToast(`Error: ${data.detail}`, 'error');
        }
    } catch (err) {
        showToast('Network error.', 'error');
    } finally {
        clearDocsBtn.disabled = false;
        clearDocsBtn.innerHTML = '<i class="fa-solid fa-file-circle-xmark mr-1"></i> Clear All Documents';
    }
});

// ------------------------------------------------------------------ //
// Roadmap (vis.js interactive network graph)
// ------------------------------------------------------------------ //

// Keep references to the live vis.js DataSets so we can update in-place
let _visNodesDataSet = null;
let _visEdgesDataSet = null;
let _lastMasteryMap  = {};  // snapshot after last turn — used to detect changes

function showRoadmap() {
    roadmapMeta.textContent = 'Fetching knowledge graph…';
    mermaidContainer.innerHTML = `
        <div style="width:100%;height:100%;display:flex;align-items:center;justify-content:center;flex-direction:column;gap:16px;">
            <i class="fa-solid fa-circle-notch fa-spin" style="font-size:2.5rem;color:#6366f1;"></i>
            <div style="color:#94a3b8;font-size:0.9rem;">Building your knowledge graph…</div>
        </div>`;
    roadmapModal.classList.remove('opacity-0', 'pointer-events-none');
    roadmapModal.firstElementChild.classList.remove('scale-95');

    if (!state.studentId || !state.sessionId) {
        roadmapMeta.textContent = 'No active session.';
        mermaidContainer.innerHTML = `<div style="text-align:center;padding:80px 20px;color:#64748b;">Please start a learning session first.</div>`;
        return;
    }

    authFetch(`/api/knowledge_graph?student_id=${encodeURIComponent(state.studentId)}&session_id=${encodeURIComponent(state.sessionId)}`)
        .then(r => r.json())
        .then(data => {
            const allNodes = data.nodes || [];
            const allEdges = data.edges || [];
            const activePlan = data.active_plan || [];
            const currentConcept = data.current_concept || null;
            const justification = data.justification || null;

            if (allNodes.length === 0) {
                roadmapMeta.textContent = 'No concepts extracted yet.';
                mermaidContainer.innerHTML = `
                    <div style="text-align:center;padding:80px 20px;color:#64748b;">
                        <i class="fa-solid fa-diagram-project" style="font-size:2.5rem;margin-bottom:16px;display:block;color:#334155;"></i>
                        No knowledge graph available yet.<br>Upload a PDF and extract concepts first.
                    </div>`;
                return;
            }

            const activeSet = new Set(activePlan);
            const activeIndex = {};
            activePlan.forEach((id, i) => { activeIndex[id] = i; });

            // --- 4-State Node Coloring ---
            // MASTERED  (score >= 0.8): Green — done ✅
            // CURRENT   (first unmastered in plan): Amber/Gold — learning now 🎯
            // UPCOMING  (in plan, after current): Indigo — queued 🔵
            // OFF-PLAN  (not in active plan): Light gray ⚪
            const stateColors = {
                mastered:  { bg: '#d1fae5', border: '#10b981', font: '#065f46', shadow: '#10b98144' },
                current:   { bg: '#fef3c7', border: '#f59e0b', font: '#92400e', shadow: '#f59e0b55' },
                upcoming:  { bg: '#ede9fe', border: '#6366f1', font: '#3730a3', shadow: '#6366f144' },
                offplan:   { bg: '#f8fafc', border: '#cbd5e1', font: '#64748b', shadow: null },
            };

            function getNodeState(n) {
                if (!activeSet.has(n.id)) return 'offplan';
                if (n.mastery >= 0.8) return 'mastered';
                if (n.id === currentConcept) return 'current';
                return 'upcoming';
            }

            const visNodes = allNodes.map(n => {
                const nodeState = getNodeState(n);
                const c = stateColors[nodeState];
                const idx = activeIndex[n.id] ?? -1;

                const masteryPct = Math.round((n.mastery || 0) * 100);
                const stateLabel = nodeState === 'mastered' ? '✅ Mastered'
                    : nodeState === 'current'  ? '🎯 Currently Learning'
                    : nodeState === 'upcoming' ? '🔵 Upcoming'
                    : '⚪ Related';

                const plainTitle = `${n.name}\n${stateLabel} · Mastery: ${masteryPct}%\n\n${n.desc || 'No description available.'}`;

                return {
                    id: n.id,
                    label: S.roadmapNodeLabel(n.name, idx, n.mastery),
                    title: plainTitle,
                    color: {
                        background: c.bg,
                        border: c.border,
                        highlight: { background: c.bg, border: c.border },
                        hover:      { background: c.bg, border: c.border }
                    },
                    font: { color: c.font, size: nodeState === 'current' ? 15 : 12, bold: nodeState === 'current' },
                    borderWidth: nodeState === 'current' ? 3 : (nodeState !== 'offplan' ? 2 : 1),
                    size: nodeState === 'current' ? 32 : (nodeState !== 'offplan' ? 26 : 20),
                    shape: 'box',
                    margin: 10,
                    shadow: c.shadow ? { enabled: true, color: c.shadow, size: 14 } : false,
                };
            });

            // Build vis dataset edges
            const visEdges = allEdges.map((e, i) => {
                const bothActive = activeSet.has(e.source) && activeSet.has(e.target);
                return {
                    id: i,
                    from: e.source,
                    to: e.target,
                    color: {
                        color: bothActive ? '#6366f1' : '#e2e8f0',
                        highlight: '#6366f1',
                        opacity: bothActive ? 1 : 0.5,
                    },
                    width: bothActive ? 2.5 : 1,
                    arrows: { to: { enabled: true, scaleFactor: bothActive ? 0.8 : 0.5 } },
                    smooth: { type: 'cubicBezier', forceDirection: 'vertical', roundness: 0.4 },
                    shadow: bothActive ? { enabled: true, color: '#6366f133', size: 6 } : false,
                };
            });

            // Add sequential dashed edges along path for gaps not in prerequisite list
            const edgeKeys = new Set(allEdges.map(e => `${e.source}→${e.target}`));
            activePlan.forEach((id, i) => {
                if (i < activePlan.length - 1) {
                    const key = `${id}→${activePlan[i+1]}`;
                    if (!edgeKeys.has(key)) {
                        visEdges.push({
                            id: `path_${i}`,
                            from: id,
                            to: activePlan[i + 1],
                            color: { color: '#a5b4fc', highlight: '#6366f1', opacity: 0.8 },
                            width: 2,
                            dashes: [8, 4],
                            arrows: { to: { enabled: true, scaleFactor: 0.8 } },
                            smooth: { type: 'cubicBezier', forceDirection: 'vertical', roundness: 0.4 },
                        });
                    }
                }
            });

            // --- Build justification banner HTML ---
            const masteredCount = justification?.mastered_count ?? 0;
            const upcomingCount = justification?.upcoming_count ?? 0;
            const reason = justification?.reason ?? '';
            const justificationBanner = activePlan.length > 0 ? `
                <div style="padding:10px 16px;background:#fafafa;border-bottom:1px solid #e2e8f0;font-size:12.5px;color:#475569;display:flex;gap:16px;flex-wrap:wrap;align-items:center;">
                    <span style="font-weight:600;color:#1e293b;">📋 Path Justification:</span>
                    <span>${reason}</span>
                    <span style="margin-left:auto;display:flex;gap:12px;">
                        <span style="color:#10b981;font-weight:600;">✅ ${masteredCount} mastered</span>
                        <span style="color:#f59e0b;font-weight:600;">🎯 1 current</span>
                        <span style="color:#6366f1;font-weight:600;">🔵 ${upcomingCount} upcoming</span>
                    </span>
                </div>` : '';

            roadmapMeta.textContent = `${activePlan.length > 0 ? `Learning Path: ${activePlan.length} steps · ` : ''}${allNodes.length} concepts · ${allEdges.length} prerequisites`;
            mermaidContainer.innerHTML = `
                ${justificationBanner}
                <div style="display:flex;gap:16px;padding:8px 16px;background:#ffffff;border-bottom:1px solid #e2e8f0;flex-wrap:wrap;align-items:center;">
                    <div style="display:flex;align-items:center;gap:6px;font-size:12px;color:#475569;">
                        <div style="width:14px;height:14px;border-radius:3px;background:#d1fae5;border:2px solid #10b981;"></div> Mastered
                    </div>
                    <div style="display:flex;align-items:center;gap:6px;font-size:12px;color:#475569;">
                        <div style="width:14px;height:14px;border-radius:3px;background:#fef3c7;border:2px solid #f59e0b;"></div> Currently Learning
                    </div>
                    <div style="display:flex;align-items:center;gap:6px;font-size:12px;color:#475569;">
                        <div style="width:14px;height:14px;border-radius:3px;background:#ede9fe;border:2px solid #6366f1;"></div> Upcoming
                    </div>
                    <div style="display:flex;align-items:center;gap:6px;font-size:12px;color:#475569;">
                        <div style="width:14px;height:14px;border-radius:3px;background:#f8fafc;border:1px solid #cbd5e1;"></div> Related Knowledge
                    </div>
                    <div style="margin-left:auto;font-size:11px;color:#94a3b8;">Drag · Scroll to zoom · Hover for details</div>
                </div>
                <div id="visGraphContainer" style="width:100%;height:calc(100% - ${activePlan.length > 0 ? 88 : 44}px);background-color:#f8fafc;"></div>
            `;

            // Render vis.js graph
            const container = document.getElementById('visGraphContainer');
            // Create DataSets and store refs so refreshGraphAfterTurn() can update in-place
            _visNodesDataSet = new vis.DataSet(visNodes);
            _visEdgesDataSet = new vis.DataSet(visEdges);
            // Snapshot mastery for change detection
            _lastMasteryMap = {};
            allNodes.forEach(n => { _lastMasteryMap[n.id] = n.mastery; });

            const network = new vis.Network(
                container,
                { nodes: _visNodesDataSet, edges: _visEdgesDataSet },
                {
                    layout: { improvedLayout: true },
                    physics: {
                        enabled: true,
                        solver: 'forceAtlas2Based',
                        forceAtlas2Based: {
                            gravitationalConstant: -60,
                            centralGravity: 0.003,
                            springLength: 140,
                            springConstant: 0.08,
                            damping: 0.5,
                        },
                        stabilization: { iterations: 400, updateInterval: 25 },
                    },
                    interaction: {
                        hover: true,
                        tooltipDelay: 150,
                        zoomView: true,
                        dragView: true,
                        navigationButtons: false,
                    },
                    nodes: { shape: 'box', borderWidthSelected: 3, chosen: true },
                    edges: { chosen: true, hoverWidth: 2 },
                }
            );

            // After stabilization, fit to view
            network.on('stabilizationIterationsDone', () => {
                network.setOptions({ physics: { enabled: false } });
                network.fit({ animation: { duration: 600, easingFunction: 'easeInOutQuad' } });
            });
        })
        .catch(() => {
            mermaidContainer.innerHTML = `<div style="text-align:center;padding:80px 20px;color:#ef4444;">Failed to load knowledge graph.</div>`;
        });
}

function hideRoadmap() {
    roadmapModal.classList.add('opacity-0', 'pointer-events-none');
    roadmapModal.firstElementChild.classList.add('scale-95');
}

showRoadmapBtn.addEventListener('click', showRoadmap);
closeRoadmapModal.addEventListener('click', hideRoadmap);
roadmapModal.addEventListener('click', e => { if (e.target === roadmapModal) hideRoadmap(); });

/**
 * Called silently after every chat turn completes.
 * Re-fetches mastery scores and updates node colors in the live vis.js graph.
 * Shows a toast if any concepts were newly mastered.
 */
async function refreshGraphAfterTurn() {
    if (!state.studentId || !state.sessionId) return;
    try {
        const res = await authFetch(`/api/knowledge_graph?student_id=${encodeURIComponent(state.studentId)}&session_id=${encodeURIComponent(state.sessionId)}`);
        const data = await res.json();
        const freshNodes = data.nodes || [];
        const activePlan = data.active_plan || [];
        const currentConcept = data.current_concept || null;
        const justification = data.justification || {};

        // Detect newly mastered concepts
        const newlyMastered = [];
        freshNodes.forEach(n => {
            const prev = _lastMasteryMap[n.id] ?? 0;
            if (n.mastery >= 0.8 && prev < 0.8) newlyMastered.push(n.name);
            _lastMasteryMap[n.id] = n.mastery;
        });

        // Update vis.js node colors in-place if graph is open
        if (_visNodesDataSet && freshNodes.length > 0) {
            const activeSet = new Set(activePlan);
            const stateColors = {
                mastered: { bg: '#d1fae5', border: '#10b981', font: '#065f46' },
                current:  { bg: '#fef3c7', border: '#f59e0b', font: '#92400e' },
                upcoming: { bg: '#ede9fe', border: '#6366f1', font: '#3730a3' },
                offplan:  { bg: '#f8fafc', border: '#cbd5e1', font: '#64748b' },
            };
            const updates = freshNodes.map(n => {
                let nodeState;
                if (!activeSet.has(n.id)) nodeState = 'offplan';
                else if (n.mastery >= 0.8)  nodeState = 'mastered';
                else if (n.id === currentConcept) nodeState = 'current';
                else nodeState = 'upcoming';
                const c = stateColors[nodeState];
                const masteryPct = Math.round((n.mastery || 0) * 100);
                const stateLabel = nodeState === 'mastered' ? '✅ Mastered'
                    : nodeState === 'current'  ? '🎯 Currently Learning'
                    : nodeState === 'upcoming' ? '🔵 Upcoming' : '⚪ Related';
                return {
                    id: n.id,
                    label: S.roadmapNodeLabel(n.name, activePlan.indexOf(n.id), n.mastery),
                    color: { background: c.bg, border: c.border, highlight: { background: c.bg, border: c.border } },
                    font: { color: c.font, size: nodeState === 'current' ? 15 : 12, bold: nodeState === 'current' },
                    borderWidth: nodeState === 'current' ? 3 : (nodeState !== 'offplan' ? 2 : 1),
                    size: nodeState === 'current' ? 32 : (nodeState !== 'offplan' ? 26 : 20),
                    title: `${n.name}\n${stateLabel} · Mastery: ${masteryPct}%\n\n${n.desc || ''}`,
                };
            });
            _visNodesDataSet.update(updates);

            // Update justification banner if it exists in the DOM
            const banner = document.querySelector('#visGraphContainer')?.previousElementSibling?.previousElementSibling;
            if (banner && justification.reason) {
                const reasonSpan = banner.querySelector('span:nth-child(2)');
                if (reasonSpan) reasonSpan.textContent = justification.reason;
                const masteredSpan = banner.querySelector('span[style*="#10b981"]');
                if (masteredSpan) masteredSpan.textContent = `✅ ${justification.mastered_count ?? 0} mastered`;
                const upcomingSpan = banner.querySelector('span[style*="#6366f1"]');
                if (upcomingSpan) upcomingSpan.textContent = `🔵 ${justification.upcoming_count ?? 0} upcoming`;
            }
        }

        // Also refresh the sidebar Up Next list
        updateQuickPlanDropdown();

        // Toast notification if mastery changed
        if (newlyMastered.length > 0) {
            showMasteryToast(newlyMastered, justification);
        }

    } catch (err) {
        console.warn('Background graph refresh failed:', err);
    }
}

function showMasteryToast(conceptNames, justification) {
    document.querySelectorAll('.mastery-toast').forEach(t => t.remove());
    const toast = document.createElement('div');
    toast.className = 'mastery-toast';
    toast.style.cssText = `
        position:fixed; bottom:24px; right:24px; z-index:9999;
        background:linear-gradient(135deg,#064e3b,#065f46);
        color:white; border-radius:16px; padding:16px 20px;
        box-shadow:0 20px 40px -8px rgba(16,185,129,0.4);
        display:flex; flex-direction:column; gap:6px;
        max-width:320px; animation:slideInRight 0.4s ease;
        border:1px solid rgba(52,211,153,0.3);
    `;
    const nextConcept = justification?.current_concept
        ? `<div style="font-size:11px;color:#6ee7b7;margin-top:2px;">▶ Now learning: ${escapeHtml(justification.reason?.split("'")[1] || 'next concept')}</div>`
        : '';
    toast.innerHTML = `
        <div style="display:flex;align-items:center;gap:8px;">
            <span style="font-size:1.2rem;">🎉</span>
            <div>
                <div style="font-weight:700;font-size:13px;">Concept${conceptNames.length > 1 ? 's' : ''} Mastered!</div>
                <div style="font-size:11px;color:#a7f3d0;">${conceptNames.map(escapeHtml).join(', ')}</div>
            </div>
        </div>
        <div style="font-size:11px;color:#6ee7b7;">📈 Knowledge graph updated · Plan re-sequenced</div>
        ${nextConcept}
    `;
    if (!document.getElementById('masteryToastStyle')) {
        const s = document.createElement('style');
        s.id = 'masteryToastStyle';
        s.textContent = '@keyframes slideInRight{from{transform:translateX(120%);opacity:0}to{transform:translateX(0);opacity:1}}';
        document.head.appendChild(s);
    }
    document.body.appendChild(toast);
    setTimeout(() => toast.style.cssText += 'transition:opacity 0.6s;opacity:0;', 4000);
    setTimeout(() => toast.remove(), 4700);
}

// ------------------------------------------------------------------ //
// Video Library
// ------------------------------------------------------------------ //
const videoLibraryModal   = document.getElementById('videoLibraryModal');
const closeVideoLibraryModal = document.getElementById('closeVideoLibraryModal');
const videoLibraryContent = document.getElementById('videoLibraryContent');
const videoLibraryMeta    = document.getElementById('videoLibraryMeta');
const videoSearchInput    = document.getElementById('videoSearchInput');
const showVideosBtn       = document.getElementById('showVideosBtn');

let _allVideoTopics = [];  // cache for filter/search

const STATUS_CONFIG = {
    mastered:  { label: '✅ Mastered',           badge: 'bg-emerald-50 text-emerald-700 border-emerald-200', bar: '#10b981' },
    current:   { label: '🎯 Currently Learning', badge: 'bg-amber-50  text-amber-700  border-amber-200',  bar: '#f59e0b' },
    upcoming:  { label: '🔵 Upcoming',           badge: 'bg-indigo-50 text-indigo-700 border-indigo-200', bar: '#4f46e5' },
};

function renderVideoTopics(topics) {
    if (!topics.length) {
        videoLibraryContent.innerHTML = `
            <div class="flex flex-col items-center justify-center h-full text-slate-500 gap-3">
                <i class="fa-brands fa-youtube text-4xl text-red-600/60"></i>
                <p class="text-sm">No topics match your filter.</p>
            </div>`;
        return;
    }

    videoLibraryContent.innerHTML = topics.map(t => {
        const sc = STATUS_CONFIG[t.status] || STATUS_CONFIG.upcoming;
        const videoLinks = t.videos.map(v => `
            <a href="${v.url}" target="_blank" rel="noopener"
                class="flex items-center gap-2 px-3 py-2 rounded-lg bg-card hover:bg-surface border border-border hover:border-indigo-300 transition-all group text-xs text-slate-600 hover:text-slate-900">
                <i class="fa-brands fa-youtube text-red-500 text-base flex-shrink-0 group-hover:scale-110 transition-transform"></i>
                <span class="truncate">${v.label}</span>
                <i class="fa-solid fa-arrow-up-right-from-square text-[9px] ml-auto opacity-0 group-hover:opacity-100 transition-opacity flex-shrink-0"></i>
            </a>`).join('');

        return `
        <div class="video-topic-card mb-4 bg-surface/60 border border-border rounded-xl overflow-hidden" data-status="${t.status}" data-name="${t.name.toLowerCase()}">
            <!-- Mastery progress bar (top accent) -->
            <div class="h-1 w-full" style="background:linear-gradient(to right, ${sc.bar} ${t.mastery_pct}%, #1e1e2e ${t.mastery_pct}%);"></div>
            
            <div class="p-4">
                <!-- Topic Header -->
                <div class="flex items-start justify-between gap-3 mb-3">
                    <div class="flex items-center gap-2 min-w-0">
                        <span class="flex-shrink-0 w-6 h-6 rounded-md bg-card border border-border text-[10px] font-bold text-slate-500 flex items-center justify-center">${t.step}</span>
                        <h3 class="font-semibold text-sm text-slate-800 truncate">${t.name}</h3>
                    </div>
                    <div class="flex items-center gap-2 flex-shrink-0">
                        <span class="text-[10px] px-2 py-0.5 rounded-full border ${sc.badge}">${sc.label}</span>
                        <span class="text-[10px] text-gray-500">${t.mastery_pct}%</span>
                    </div>
                </div>
                ${t.desc ? `<p class="text-[11px] text-gray-500 mb-3 line-clamp-2">${t.desc}</p>` : ''}
                
                <!-- Podcast, PPT & Notes Generators -->
                <div class="flex gap-2 mb-3">
                    <div class="podcast-container flex-1" id="podcast-${t.id}">
                        <button class="w-full justify-center text-xs bg-indigo-50 text-indigo-600 border border-indigo-200 px-3 py-1.5 rounded-lg hover:bg-indigo-100 transition-all font-semibold flex items-center gap-1.5"
                                data-concept-id="${escapeAttr(t.id)}" data-concept-name="${escapeAttr(t.name)}"
                                onclick="generatePodcast(this.dataset.conceptId, this.dataset.conceptName, this)">
                            <i class="fa-solid fa-headphones"></i> Audio Lecture
                        </button>
                    </div>
                    <div class="ppt-container flex-1" id="ppt-${t.id}">
                        <button class="w-full justify-center text-xs bg-emerald-50 text-emerald-600 border border-emerald-200 px-3 py-1.5 rounded-lg hover:bg-emerald-100 transition-all font-semibold flex items-center gap-1.5"
                                data-concept-id="${escapeAttr(t.id)}" data-concept-name="${escapeAttr(t.name)}"
                                onclick="generatePresentation(this.dataset.conceptId, this.dataset.conceptName, this)">
                            <i class="fa-solid fa-file-powerpoint"></i> Presentation
                        </button>
                    </div>
                    <div class="flex-1">
                        <button class="w-full justify-center text-xs bg-amber-50 text-amber-600 border border-amber-200 px-3 py-1.5 rounded-lg hover:bg-amber-100 transition-all font-semibold flex items-center gap-1.5"
                                data-concept-name="${escapeAttr(t.name)}"
                                onclick="generateNotes(this.dataset.conceptName, this)">
                            <i class="fa-solid fa-note-sticky"></i> Short Notes
                        </button>
                    </div>
                </div>

                <!-- Video Links -->
                <div class="space-y-1.5">
                    ${videoLinks}
                </div>
            </div>
        </div>`;
    }).join('');
}

async function generatePodcast(conceptId, conceptName, btnEl) {
    btnEl.disabled = true;
    btnEl.innerHTML = '<i class="fa-solid fa-circle-notch fa-spin"></i> Generating Audio (takes a few seconds)...';
    btnEl.classList.add('opacity-70', 'cursor-not-allowed');

    try {
        const res = await authFetch('/api/lecture/generate', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                student_id: state.studentId,
                session_id: state.sessionId,
                concept_name: conceptName
            })
        });
        const data = await res.json();
        
        if (res.ok) {
            const container = btnEl.closest('.podcast-container');
            const audioUrl = escapeAttr(data.audio_url);
            container.innerHTML = `
                <div class="bg-card border border-border rounded-lg p-3">
                    <div class="text-[10px] font-bold text-slate-500 uppercase tracking-wider mb-2 flex items-center justify-between">
                        <span><i class="fa-solid fa-podcast text-indigo-500 mr-1"></i> AI Podcast Lecture</span>
                        <a href="${audioUrl}" download="${escapeAttr(conceptName)} - lecture.mp3" title="Download MP3"
                           class="text-indigo-500 hover:text-indigo-700 normal-case tracking-normal font-semibold">
                            <i class="fa-solid fa-download"></i> MP3
                        </a>
                    </div>
                    <audio controls autoplay class="w-full h-8" style="outline: none;">
                        <source src="${audioUrl}" type="audio/mpeg">
                        Your browser does not support the audio element.
                    </audio>
                    ${data.script ? `
                    <details class="mt-2">
                        <summary class="text-[11px] text-slate-500 cursor-pointer select-none">Show transcript</summary>
                        <p class="text-[11px] text-slate-600 mt-1 whitespace-pre-line max-h-40 overflow-y-auto custom-scrollbar">${escapeHtml(data.script)}</p>
                    </details>` : ''}
                </div>
            `;
        } else {
            showToast('Failed to generate podcast: ' + (data.detail || 'Unknown error'), 'error');
            btnEl.innerHTML = '<i class="fa-solid fa-headphones"></i> Generate Podcast Lecture (Failed, Try Again)';
            btnEl.disabled = false;
            btnEl.classList.remove('opacity-70', 'cursor-not-allowed');
        }
    } catch (err) {
        console.error(err);
        showToast('Network error while generating podcast.', 'error');
        btnEl.innerHTML = '<i class="fa-solid fa-headphones"></i> Generate Podcast Lecture (Failed, Try Again)';
        btnEl.disabled = false;
        btnEl.classList.remove('opacity-70', 'cursor-not-allowed');
    }
}

async function generatePresentation(conceptId, conceptName, btnEl) {
    const customPrompt = await promptDialog({
        title: `Presentation on ${conceptName}`,
        message: 'Any specific focus? (e.g. "Use lots of examples", "Make it for beginners"). Leave blank for the default template.',
        confirmLabel: 'Generate (Ctrl+Enter)',
    });
    
    // User cancelled prompt
    if (customPrompt === null) return;

    btnEl.disabled = true;
    btnEl.innerHTML = '<i class="fa-solid fa-circle-notch fa-spin"></i> Generating PPT...';
    btnEl.classList.add('opacity-70', 'cursor-not-allowed');

    try {
        const res = await authFetch('/api/ppt/generate', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                student_id: state.studentId,
                session_id: state.sessionId,
                concept_name: conceptName,
                custom_prompt: customPrompt
            })
        });
        const data = await res.json();
        
        if (res.ok) {
            const container = btnEl.closest('.ppt-container');
            container.innerHTML = `
                <a href="${escapeAttr(data.ppt_url)}" download="${escapeAttr(conceptName)}.pptx" class="w-full justify-center text-xs bg-emerald-600 text-white border border-emerald-700 px-3 py-1.5 rounded-lg hover:bg-emerald-700 transition-all font-semibold flex items-center gap-1.5 shadow-sm">
                    <i class="fa-solid fa-download"></i> Download PPT
                </a>
            `;
        } else {
            showToast('Failed to generate presentation: ' + (data.detail || 'Unknown error'), 'error');
            btnEl.innerHTML = '<i class="fa-solid fa-file-powerpoint"></i> Presentation (Failed, Try Again)';
            btnEl.disabled = false;
            btnEl.classList.remove('opacity-70', 'cursor-not-allowed');
        }
    } catch (err) {
        console.error(err);
        showToast('Network error while generating presentation.', 'error');
        btnEl.innerHTML = '<i class="fa-solid fa-file-powerpoint"></i> Presentation (Failed, Try Again)';
        btnEl.disabled = false;
        btnEl.classList.remove('opacity-70', 'cursor-not-allowed');
    }
}

async function generateNotes(conceptName, btnEl) {
    const origHtml = btnEl.innerHTML;
    btnEl.disabled = true;
    btnEl.innerHTML = '<i class="fa-solid fa-circle-notch fa-spin"></i> Generating...';
    btnEl.classList.add('opacity-70', 'cursor-not-allowed');

    try {
        const res = await authFetch('/api/notes/generate', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                student_id: state.studentId,
                session_id: state.sessionId,
                concept_name: conceptName
            })
        });
        const data = await res.json();

        if (res.ok) {
            showNotesModal(data.concept_name || conceptName, data.notes);
        } else {
            showToast('Failed to generate notes: ' + (data.detail || 'Unknown error'), 'error');
        }
    } catch (err) {
        console.error(err);
        showToast('Network error while generating notes.', 'error');
    } finally {
        btnEl.disabled = false;
        btnEl.innerHTML = origHtml;
        btnEl.classList.remove('opacity-70', 'cursor-not-allowed');
    }
}

function showNotesModal(conceptName, notesMarkdown) {
    // Remove existing modal if any
    document.getElementById('notesModal')?.remove();

    const modal = document.createElement('div');
    modal.id = 'notesModal';
    modal.dataset.conceptName = conceptName;
    modal.style.cssText = `
        position:fixed; inset:0; background:rgba(15,23,42,0.6); z-index:9999;
        display:flex; align-items:center; justify-content:center;
        backdrop-filter:blur(8px); padding:16px;`;

    modal.innerHTML = `
        <div style="background:#fffdf7; border:1px solid #e5ddd0; border-radius:20px; width:100%; max-width:680px;
                    max-height:88vh; display:flex; flex-direction:column; overflow:hidden;
                    box-shadow:0 25px 60px -12px rgba(0,0,0,0.25);">
            <!-- Header -->
            <div style="padding:20px 28px 16px; border-bottom:1px solid #e5ddd0; background:#f7f4ef; flex-shrink:0; display:flex; align-items:center; justify-content:space-between;">
                <div>
                    <div style="font-size:10px; font-weight:700; color:#f59e0b; text-transform:uppercase; letter-spacing:0.1em; margin-bottom:4px;">
                        <i class="fa-solid fa-note-sticky"></i> Short Notes
                    </div>
                    <h2 style="margin:0; font-size:1.25rem; font-weight:700; color:#1e293b;">${escapeHtml(conceptName)}</h2>
                </div>
                <div style="display:flex; gap:8px;">
                    <button onclick="downloadNotesPdf()" title="Opens the print dialog: choose 'Save as PDF'" style="background:#fef3c7; border:1px solid #fcd34d; border-radius:8px; padding:7px 14px; font-size:12px; font-weight:600; color:#92400e; cursor:pointer; display:flex; align-items:center; gap:6px; transition:all 0.15s;" onmouseover="this.style.background='#fde68a'" onmouseout="this.style.background='#fef3c7'">
                        <i class="fa-solid fa-file-pdf"></i> PDF
                    </button>
                    <button id="notesCopyBtn" onclick="copyNotes()" style="background:#f1f5f9; border:1px solid #cbd5e1; border-radius:8px; padding:7px 14px; font-size:12px; font-weight:600; color:#475569; cursor:pointer; display:flex; align-items:center; gap:6px; transition:all 0.15s;" onmouseover="this.style.background='#e2e8f0'" onmouseout="this.style.background='#f1f5f9'">
                        <i class="fa-regular fa-copy"></i> Copy
                    </button>
                    <button onclick="document.getElementById('notesModal').remove()" style="background:#fee2e2; border:1px solid #fca5a5; border-radius:8px; padding:7px 12px; font-size:13px; color:#dc2626; cursor:pointer; transition:all 0.15s;" onmouseover="this.style.background='#fecaca'" onmouseout="this.style.background='#fee2e2'">
                        <i class="fa-solid fa-xmark"></i>
                    </button>
                </div>
            </div>
            <!-- Content -->
            <div id="notesContent" style="padding:24px 28px; overflow-y:auto; flex:1; font-size:0.875rem; line-height:1.7; color:#334155;" class="custom-scrollbar prose prose-sm max-w-none">
                ${renderMarkdown(notesMarkdown)}
            </div>
        </div>
    `;

    // Close on backdrop click
    modal.addEventListener('click', e => { if (e.target === modal) modal.remove(); });
    document.body.appendChild(modal);
}

function copyNotes() {
    const content = document.getElementById('notesContent');
    if (!content) return;
    navigator.clipboard.writeText(content.innerText).then(() => {
        const btn = document.getElementById('notesCopyBtn');
        const orig = btn?.innerHTML;
        if (btn) {
            btn.innerHTML = '<i class="fa-solid fa-check text-emerald-500"></i> Copied!';
            setTimeout(() => { if(btn) btn.innerHTML = orig; }, 2000);
        }
    });
}

// "Download PDF": print the already-rendered (sanitized) notes from a hidden iframe; the browser's print
// dialog offers "Save as PDF". No new dependency, and the text stays selectable in the PDF.
function downloadNotesPdf() {
    const modal = document.getElementById('notesModal');
    const content = document.getElementById('notesContent');
    if (!modal || !content) return;
    const title = `${modal.dataset.conceptName || 'Notes'} - Short Notes`;

    document.getElementById('notesPrintFrame')?.remove();
    const frame = document.createElement('iframe');
    frame.id = 'notesPrintFrame';
    frame.setAttribute('aria-hidden', 'true');
    frame.style.cssText = 'position:fixed; right:0; bottom:0; width:0; height:0; border:0; visibility:hidden;';
    document.body.appendChild(frame);

    const doc = frame.contentDocument;
    doc.open();
    doc.write(`<!DOCTYPE html><html><head><meta charset="utf-8"><title>${escapeHtml(title)}</title>
<style>
  @page { margin: 18mm 16mm; }
  body { font-family: Georgia, 'Times New Roman', serif; color: #1e293b; font-size: 11.5pt; line-height: 1.55; }
  header { border-bottom: 2px solid #f59e0b; margin-bottom: 14px; padding-bottom: 6px; }
  header small { font: 700 8pt system-ui, sans-serif; letter-spacing: .12em; text-transform: uppercase; color: #b45309; }
  header h1 { margin: 2px 0 0; font-size: 18pt; }
  h1, h2, h3 { font-family: system-ui, sans-serif; break-after: avoid; }
  h2 { font-size: 13pt; margin: 16px 0 6px; color: #0f172a; }
  ul, ol { padding-left: 20px; } li { margin: 2px 0; }
  code, pre { font-family: Consolas, monospace; font-size: 10pt; background: #f1f5f9; border-radius: 3px; }
  pre { padding: 8px; white-space: pre-wrap; break-inside: avoid; }
  table { border-collapse: collapse; } td, th { border: 1px solid #cbd5e1; padding: 4px 8px; }
  footer { margin-top: 24px; font: 8pt system-ui, sans-serif; color: #94a3b8; }
</style></head><body>
<header><small>Short Notes</small><h1>${escapeHtml(modal.dataset.conceptName || 'Notes')}</h1></header>
<main>${content.innerHTML}</main>
<footer>Generated by GraphMASAL on ${escapeHtml(new Date().toLocaleDateString())}</footer>
</body></html>`);
    doc.close();

    const printIt = () => {
        frame.contentWindow.focus();
        frame.contentWindow.print();
        setTimeout(() => frame.remove(), 60000);
    };
    // give the iframe a tick to lay out before printing
    setTimeout(printIt, 150);
}


function applyVideoFilters() {
    const searchTerm = videoSearchInput.value.toLowerCase().trim();
    const activeFilter = document.querySelector('.video-filter-btn.active')?.dataset.filter || 'all';

    const filtered = _allVideoTopics.filter(t => {
        const matchSearch = !searchTerm || t.name.toLowerCase().includes(searchTerm);
        const matchFilter = activeFilter === 'all' || t.status === activeFilter;
        return matchSearch && matchFilter;
    });

    renderVideoTopics(filtered);
}

function showVideoLibrary() {
    videoLibraryModal.classList.remove('opacity-0', 'pointer-events-none');
    videoLibraryModal.firstElementChild.classList.remove('scale-95');

    if (!state.studentId || !state.sessionId) {
        videoLibraryContent.innerHTML = `<div class="flex flex-col items-center justify-center h-full text-gray-500 gap-2">
            <i class="fa-solid fa-triangle-exclamation text-2xl text-amber-600"></i>
            <p class="text-sm">Please start a learning session first.</p>
        </div>`;
        return;
    }

    // Show spinner while loading
    videoLibraryContent.innerHTML = `<div class="flex items-center justify-center h-full">
        <i class="fa-solid fa-circle-notch fa-spin text-3xl text-red-400"></i>
    </div>`;
    videoLibraryMeta.textContent = 'Loading…';

    authFetch(`/api/videos?student_id=${encodeURIComponent(state.studentId)}&session_id=${encodeURIComponent(state.sessionId)}`)
        .then(r => r.json())
        .then(data => {
            _allVideoTopics = data.topics || [];
            const mastered  = _allVideoTopics.filter(t => t.status === 'mastered').length;
            const current   = _allVideoTopics.filter(t => t.status === 'current').length;
            const upcoming  = _allVideoTopics.filter(t => t.status === 'upcoming').length;
            videoLibraryMeta.textContent = `${_allVideoTopics.length} topics · ✅ ${mastered} mastered · 🎯 ${current} current · 🔵 ${upcoming} upcoming`;

            // Reset filters
            videoSearchInput.value = '';
            document.querySelectorAll('.video-filter-btn').forEach(b => b.classList.remove('active'));
            document.querySelector('.video-filter-btn[data-filter="all"]').classList.add('active');

            renderVideoTopics(_allVideoTopics);
        })
        .catch(() => {
            videoLibraryContent.innerHTML = `<div class="text-center text-red-400 py-12">Failed to load video library.</div>`;
        });
}

function hideVideoLibrary() {
    videoLibraryModal.classList.add('opacity-0', 'pointer-events-none');
    videoLibraryModal.firstElementChild.classList.add('scale-95');
}

// Filter button clicks
document.querySelectorAll('.video-filter-btn').forEach(btn => {
    btn.addEventListener('click', () => {
        document.querySelectorAll('.video-filter-btn').forEach(b => b.classList.remove('active'));
        btn.classList.add('active');
        applyVideoFilters();
    });
});

// Live search
videoSearchInput.addEventListener('input', applyVideoFilters);

// Open / close
showVideosBtn.addEventListener('click', showVideoLibrary);
closeVideoLibraryModal.addEventListener('click', hideVideoLibrary);
videoLibraryModal.addEventListener('click', e => { if (e.target === videoLibraryModal) hideVideoLibrary(); });


// ================================================================== //
// Teacher Console Functionality
// ================================================================== //

// DOM References for Teacher Portal
const tabStudent          = document.getElementById('tabStudent');
const tabTeacher          = document.getElementById('tabTeacher');
const teacherLoginForm          = document.getElementById('teacherLoginForm');
const onboardTeacherId          = document.getElementById('onboardTeacherId');
const onboardTeacherPassword    = document.getElementById('onboardTeacherPassword');
const teacherStartBtn           = document.getElementById('teacherStartBtn');
const teacherStartBtnLabel      = document.getElementById('teacherStartBtnLabel');
const teacherAuthError          = document.getElementById('teacherAuthError');
const teacherRegisterToggle     = document.getElementById('teacherRegisterToggle');

const teacherShell        = document.getElementById('teacherShell');
const teacherHeaderId     = document.getElementById('teacherHeaderId');
const teacherLogoutBtn    = document.getElementById('teacherLogoutBtn');
const addStudentForm      = document.getElementById('addStudentForm');
const addStudentIdInput   = document.getElementById('addStudentIdInput');
const teacherStudentList  = document.getElementById('teacherStudentList');

const teacherPlaceholder        = document.getElementById('teacherPlaceholder');
const teacherStudentDashboard  = document.getElementById('teacherStudentDashboard');
const teacherSelectedStudentTitle = document.getElementById('teacherSelectedStudentTitle');

const statTotalSessions   = document.getElementById('statTotalSessions');
const statTotalDoubts     = document.getElementById('statTotalDoubts');
const statMasteryRate     = document.getElementById('statMasteryRate');

const dashboardStrongTopics     = document.getElementById('dashboardStrongTopics');
const dashboardWeakTopics       = document.getElementById('dashboardWeakTopics');
const dashboardUnstartedTopics  = document.getElementById('dashboardUnstartedTopics');
const dashboardActivePaths      = document.getElementById('dashboardActivePaths');
const dashboardDoubtLog         = document.getElementById('dashboardDoubtLog');
const dashboardActivityFeed     = document.getElementById('dashboardActivityFeed');

// Class Overview DOM Elements
const teacherClassDashboard     = document.getElementById('teacherClassDashboard');
const btnViewClassOverview      = document.getElementById('btnViewClassOverview');
const badgeClassStudentCount    = document.getElementById('badgeClassStudentCount');
const btnBackToClassOverview    = document.getElementById('btnBackToClassOverview');
const classStatTotalStudents    = document.getElementById('classStatTotalStudents');
const classStatAvgMastery       = document.getElementById('classStatAvgMastery');
const classStatTotalDoubts      = document.getElementById('classStatTotalDoubts');
const classStatAtRisk           = document.getElementById('classStatAtRisk');
const classRosterTableBody      = document.getElementById('classRosterTableBody');
const classConceptAnalyticsList = document.getElementById('classConceptAnalyticsList');
const classRecentDoubtsList     = document.getElementById('classRecentDoubtsList');

// Login Tabs Switchers
tabStudent.addEventListener('click', () => {
    tabStudent.className = "flex-1 pb-3 text-center border-b-2 border-primary text-sm font-semibold text-primary transition-all";
    tabTeacher.className = "flex-1 pb-3 text-center border-b-2 border-transparent text-sm font-semibold text-slate-500 hover:text-slate-800 transition-all";
    onboardingForm.classList.remove('hidden');
    teacherLoginForm.classList.add('hidden');
});

tabTeacher.addEventListener('click', () => {
    tabTeacher.className = "flex-1 pb-3 text-center border-b-2 border-primary text-sm font-semibold text-primary transition-all";
    tabStudent.className = "flex-1 pb-3 text-center border-b-2 border-transparent text-sm font-semibold text-slate-500 hover:text-slate-800 transition-all";
    teacherLoginForm.classList.remove('hidden');
    onboardingForm.classList.add('hidden');
});

// Teacher Auth mode toggle
let _teacherAuthMode = 'login';
teacherRegisterToggle.addEventListener('click', () => {
    _teacherAuthMode = _teacherAuthMode === 'login' ? 'register' : 'login';
    if (_teacherAuthMode === 'register') {
        teacherStartBtnLabel.textContent = 'Register';
        teacherRegisterToggle.textContent = 'Already have an account? Sign in';
    } else {
        teacherStartBtnLabel.textContent = 'Sign In';
        teacherRegisterToggle.textContent = 'Register here';
    }
    teacherAuthError.classList.add('hidden');
});

// Teacher Login Action
teacherLoginForm.addEventListener('submit', async (e) => {
    e.preventDefault();
    const teacherId = onboardTeacherId.value.trim();
    const password  = onboardTeacherPassword.value;
    if (!teacherId || !password) return;

    teacherStartBtn.disabled = true;
    teacherStartBtn.innerHTML = '<i class="fa-solid fa-circle-notch fa-spin"></i> Please wait…';
    teacherAuthError.classList.add('hidden');

    try {
        // 1. Auth
        const authEndpoint = _teacherAuthMode === 'register' ? '/api/auth/register' : '/api/auth/login';
        const authRes = await fetch(authEndpoint, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ user_id: teacherId, password, role: 'teacher' }),
        });
        const authData = await authRes.json();
        if (!authRes.ok) {
            teacherAuthError.textContent = authData.detail || 'Authentication failed';
            teacherAuthError.classList.remove('hidden');
            return;
        }

        // 2. Remember the sign-in (survives refresh)
        state.authToken = authData.token;
        S.saveAuth(store, { token: authData.token, userId: authData.user_id || teacherId, role: 'teacher' });
        onboardTeacherPassword.value = '';

        await enterTeacherApp(authData.user_id || teacherId);
    } catch (err) {
        console.error(err);
        teacherAuthError.textContent = 'Failed to load teacher console. Is the backend running?';
        teacherAuthError.classList.remove('hidden');
    } finally {
        teacherStartBtn.disabled = false;
        teacherStartBtnLabel.textContent = _teacherAuthMode === 'register' ? 'Register' : 'Sign In';
    }
});

async function enterTeacherApp(teacherId) {
    state.teacherId = teacherId;
    teacherHeaderId.textContent = teacherId;
    document.title = 'Teacher console · GraphMASAL';
    showShell(teacherShell);
    await loadMonitoredStudents();
    showClassOverview();
}

// Load Monitored Students
async function loadMonitoredStudents() {
    if (!state.teacherId) return;
    try {
        const res = await authFetch(`/api/teacher/${encodeURIComponent(state.teacherId)}/students`);
        const data = await res.json();
        state.monitoredStudents = data.students || [];
        if (badgeClassStudentCount) badgeClassStudentCount.textContent = state.monitoredStudents.length;
        renderMonitoredStudentsList();
    } catch (err) {
        console.warn('Failed to load monitored students', err);
    }
}

// Render Monitored Students List
function renderMonitoredStudentsList() {
    if (!state.monitoredStudents.length) {
        teacherStudentList.innerHTML = `
            <div class="text-center text-gray-600 text-xs py-8">
                <i class="fa-solid fa-users-slash text-2xl mb-2 block"></i>
                No students monitored yet
            </div>`;
        return;
    }

    teacherStudentList.innerHTML = state.monitoredStudents.map(studentId => `
        <div class="student-item group ${studentId === state.selectedStudentId ? 'active' : ''}"
             data-id="${studentId}" onclick="selectStudent('${studentId}')">
            <div class="flex items-center gap-2 min-w-0 flex-1">
                <i class="fa-solid fa-user-graduate text-indigo-500 text-xs flex-shrink-0"></i>
                <span class="truncate font-semibold text-xs text-slate-700 group-hover:text-slate-900">${studentId}</span>
            </div>
            <button onclick="event.stopPropagation(); removeMonitoredStudent('${studentId}')" 
                class="opacity-0 group-hover:opacity-100 hover:opacity-100 text-red-500 hover:text-red-600 p-1 rounded transition-all hover:bg-red-50" 
                title="Remove student">
                <i class="fa-solid fa-trash-can text-[10px]"></i>
            </button>
        </div>
    `).join('');
}

// Add Monitored Student
addStudentForm.addEventListener('submit', async (e) => {
    e.preventDefault();
    const studentId = addStudentIdInput.value.trim();
    if (!studentId || !state.teacherId) return;

    try {
        const res = await authFetch(`/api/teacher/${encodeURIComponent(state.teacherId)}/students`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ student_id: studentId })
        });
        if (!res.ok) throw new Error('Failed to add student');
        
        addStudentIdInput.value = '';
        await loadMonitoredStudents();
        selectStudent(studentId);
    } catch (err) {
        showToast('Failed to add student.', 'error');
    }
});

// Remove Monitored Student
async function removeMonitoredStudent(studentId) {
    if (!(await confirmDialog({ title: 'Remove student?', message: `Stop monitoring "${studentId}"? Their data is not deleted.`, confirmLabel: 'Remove', danger: true }))) return;
    try {
        const res = await authFetch(`/api/teacher/${encodeURIComponent(state.teacherId)}/students/${encodeURIComponent(studentId)}`, {
            method: 'DELETE'
        });
        if (!res.ok) throw new Error('Failed to remove student');
        
        if (state.selectedStudentId === studentId) {
            state.selectedStudentId = '';
            teacherPlaceholder.classList.remove('hidden');
            teacherStudentDashboard.classList.add('hidden');
        }
        await loadMonitoredStudents();
    } catch (err) {
        showToast('Failed to remove student.', 'error');
    }
}

// Show Class-Wide Overview Dashboard
async function showClassOverview() {
    state.selectedStudentId = '';
    document.querySelectorAll('.student-item').forEach(el => el.classList.remove('active'));
    if (btnViewClassOverview) {
        btnViewClassOverview.classList.add('bg-indigo-100', 'border-indigo-300');
    }
    
    if (teacherClassDashboard) teacherClassDashboard.classList.remove('hidden');
    if (teacherStudentDashboard) teacherStudentDashboard.classList.add('hidden');
    
    await loadClassAnalytics();
}

// Load and Render Class-Wide Analytics
async function loadClassAnalytics() {
    if (!state.teacherId) return;
    try {
        const res = await authFetch(`/api/teacher/${encodeURIComponent(state.teacherId)}/class-analytics`);
        if (!res.ok) throw new Error('Failed to load class analytics');
        const data = await res.json();
        renderClassAnalytics(data);
    } catch (err) {
        console.error('Error loading class analytics:', err);
        if (classRosterTableBody) {
            classRosterTableBody.innerHTML = `<tr><td colspan="7" class="text-center py-6 text-red-400">Failed to load class analytics.</td></tr>`;
        }
    }
}

// Render Class-Wide Analytics UI
function renderClassAnalytics(data) {
    if (badgeClassStudentCount) badgeClassStudentCount.textContent = data.total_students || 0;
    if (classStatTotalStudents) classStatTotalStudents.textContent = data.total_students || 0;
    if (classStatAvgMastery) classStatAvgMastery.textContent = `${data.class_avg_mastery || 0}%`;
    if (classStatTotalDoubts) classStatTotalDoubts.textContent = data.total_doubts || 0;
    if (classStatAtRisk) classStatAtRisk.textContent = data.at_risk_count || 0;

    // 1. Roster Table
    const students = data.students || [];
    if (!students.length) {
        classRosterTableBody.innerHTML = `
            <tr>
                <td colspan="7" class="text-center py-8 text-slate-400 italic">
                    <i class="fa-solid fa-user-plus text-lg mb-1 block"></i>
                    No students added yet. Add a student ID in the sidebar to begin tracking.
                </td>
            </tr>`;
    } else {
        classRosterTableBody.innerHTML = students.map(s => {
            const statusBadge = s.status === 'Excelling' 
                ? `<span class="bg-emerald-50 text-emerald-700 border border-emerald-200 px-2 py-0.5 rounded-full text-[10px] font-semibold"><i class="fa-solid fa-circle-check text-[9px] mr-1"></i>Excelling</span>`
                : s.status === 'Needs Attention'
                ? `<span class="bg-red-50 text-red-700 border border-red-200 px-2 py-0.5 rounded-full text-[10px] font-semibold"><i class="fa-solid fa-triangle-exclamation text-[9px] mr-1"></i>Needs Attention</span>`
                : `<span class="bg-amber-50 text-amber-700 border border-amber-200 px-2 py-0.5 rounded-full text-[10px] font-semibold"><i class="fa-solid fa-clock text-[9px] mr-1"></i>On Track</span>`;

            const barColor = s.mastery_rate >= 75 ? 'bg-emerald-500' : s.mastery_rate >= 40 ? 'bg-amber-500' : 'bg-red-500';

            return `
                <tr class="hover:bg-card/40 transition-colors">
                    <td class="py-3 px-3 font-semibold text-slate-800 flex items-center gap-2">
                        <div class="w-6 h-6 rounded-full bg-indigo-50 border border-indigo-200 text-indigo-600 flex items-center justify-center font-bold text-[10px]">
                            ${s.student_id.substring(0, 2).toUpperCase()}
                        </div>
                        <span>${s.student_id}</span>
                    </td>
                    <td class="py-3 px-3">${statusBadge}</td>
                    <td class="py-3 px-3">
                        <div class="flex items-center gap-2">
                            <span class="font-bold text-xs text-slate-700 min-w-[32px]">${s.mastery_rate}%</span>
                            <div class="h-2 flex-1 bg-surface rounded-full overflow-hidden border border-border/50">
                                <div class="h-full ${barColor} rounded-full" style="width: ${s.mastery_rate}%;"></div>
                            </div>
                        </div>
                    </td>
                    <td class="py-3 px-3 text-center font-semibold text-emerald-600">${s.strong_count}</td>
                    <td class="py-3 px-3 text-center font-semibold text-amber-500">${s.weak_count}</td>
                    <td class="py-3 px-3 text-center">
                        ${s.doubts_count > 0 ? `<span class="bg-red-50 text-red-600 border border-red-200 px-2 py-0.5 rounded-full font-bold text-[10px]">${s.doubts_count}</span>` : '<span class="text-slate-400">0</span>'}
                    </td>
                    <td class="py-3 px-3 text-right">
                        <button onclick="selectStudent('${s.student_id}')" class="px-2.5 py-1 text-xs font-semibold bg-indigo-50 hover:bg-indigo-600 text-indigo-600 hover:text-white rounded-lg border border-indigo-200 hover:border-indigo-600 transition-all shadow-sm">
                            Inspect <i class="fa-solid fa-arrow-right text-[10px] ml-1"></i>
                        </button>
                    </td>
                </tr>
            `;
        }).join('');
    }

    // 2. Concept Bottlenecks
    const concepts = data.concept_analytics || [];
    if (!concepts.length) {
        classConceptAnalyticsList.innerHTML = `<div class="text-xs text-slate-400 italic py-4 text-center">No concept mastery recorded.</div>`;
    } else {
        classConceptAnalyticsList.innerHTML = concepts.map(c => {
            const barColor = c.avg_mastery >= 75 ? 'bg-emerald-500' : c.avg_mastery >= 40 ? 'bg-amber-500' : 'bg-red-500';
            return `
                <div class="bg-surface/60 border border-border/70 rounded-xl p-3 hover:border-indigo-300 transition-all">
                    <div class="flex items-center justify-between mb-1.5">
                        <div class="flex items-center gap-2 min-w-0 flex-1">
                            <span class="text-xs font-semibold text-slate-800 truncate">${c.name}</span>
                            <span class="text-[9px] bg-slate-100 text-slate-500 border border-slate-200 px-1.5 py-0.2 rounded font-medium flex-shrink-0">${c.domain}</span>
                        </div>
                        <span class="text-xs font-bold text-slate-700 ml-2">${c.avg_mastery}%</span>
                    </div>
                    <div class="h-1.5 w-full bg-slate-100 rounded-full overflow-hidden mb-2">
                        <div class="h-full ${barColor} rounded-full" style="width: ${c.avg_mastery}%;"></div>
                    </div>
                    <div class="flex items-center justify-between text-[10px] text-slate-500">
                        <span class="flex items-center gap-1 text-amber-600"><i class="fa-solid fa-triangle-exclamation text-[9px]"></i> ${c.struggling_students} need review</span>
                        <span class="flex items-center gap-1 text-emerald-600"><i class="fa-solid fa-circle-check text-[9px]"></i> ${c.mastered_students} mastered</span>
                    </div>
                </div>
            `;
        }).join('');
    }

    // 3. Recent Class Doubts
    const doubts = data.recent_class_doubts || [];
    if (!doubts.length) {
        classRecentDoubtsList.innerHTML = `<div class="text-xs text-slate-400 italic py-4 text-center">No misconceptions recorded across students. The class is learning smoothly!</div>`;
    } else {
        classRecentDoubtsList.innerHTML = doubts.map(d => {
            const timeAgo = d.timestamp ? formatTimestamp(d.timestamp) : 'recently';
            return `
                <div class="bg-surface/60 border border-red-100 rounded-xl p-3 hover:border-red-300 transition-all">
                    <div class="flex items-center justify-between mb-1">
                        <span class="text-[10px] font-bold text-indigo-600 bg-indigo-50 border border-indigo-200 px-1.5 py-0.5 rounded"><i class="fa-solid fa-user-graduate mr-1"></i>${d.student_id || 'Student'}</span>
                        <span class="text-[9px] text-slate-400">${timeAgo}</span>
                    </div>
                    <p class="text-xs font-medium text-slate-800 my-1 line-clamp-2">"${escapeHtml(d.user_query || d.question || '')}"</p>
                    ${d.detected_misconception || d.misconception_reason ? `
                        <div class="text-[10px] text-red-600 bg-red-50/60 border border-red-200/60 rounded px-2 py-1 mt-1">
                            <span class="font-semibold">Misconception:</span> ${escapeHtml(d.detected_misconception || d.misconception_reason)}
                        </div>
                    ` : ''}
                </div>
            `;
        }).join('');
    }
}

// Select Student and Load Progress
async function selectStudent(studentId) {
    state.selectedStudentId = studentId;
    
    document.querySelectorAll('.student-item').forEach(el => {
        el.classList.toggle('active', el.dataset.id === studentId);
    });
    if (btnViewClassOverview) {
        btnViewClassOverview.classList.remove('bg-indigo-100', 'border-indigo-300');
    }

    if (teacherClassDashboard) teacherClassDashboard.classList.add('hidden');
    if (teacherStudentDashboard) teacherStudentDashboard.classList.remove('hidden');
    
    teacherSelectedStudentTitle.textContent = studentId;
    
    const spinner = `<div class="flex justify-center py-8"><i class="fa-solid fa-circle-notch fa-spin text-xl text-indigo-500"></i></div>`;
    dashboardStrongTopics.innerHTML = spinner;
    dashboardWeakTopics.innerHTML = spinner;
    dashboardUnstartedTopics.innerHTML = spinner;
    dashboardActivePaths.innerHTML = spinner;
    dashboardDoubtLog.innerHTML = spinner;
    dashboardActivityFeed.innerHTML = spinner;

    statTotalSessions.textContent = '-';
    statTotalDoubts.textContent = '-';
    statMasteryRate.textContent = '-%';

    try {
        const res = await authFetch(`/api/teacher/student/${encodeURIComponent(studentId)}/progress`);
        if (!res.ok) throw new Error('Failed to fetch student progress');
        const data = await res.json();
        
        renderStudentProgress(data);
    } catch (err) {
        console.error(err);
        const errMsg = `<div class="text-xs text-red-400 py-4">Error loading progress data.</div>`;
        dashboardStrongTopics.innerHTML = errMsg;
        dashboardWeakTopics.innerHTML = errMsg;
        dashboardUnstartedTopics.innerHTML = errMsg;
        dashboardActivePaths.innerHTML = errMsg;
        dashboardDoubtLog.innerHTML = errMsg;
        dashboardActivityFeed.innerHTML = errMsg;
    }
}

// Render Student Progress Report
function renderStudentProgress(data) {
    const sessions = data.sessions || [];
    const doubts = data.doubts || [];
    const mp = data.mastery_profile || {};
    
    const strong = mp.strong_topics || [];
    const weak = mp.weak_topics || [];
    const unstarted = mp.unstarted_topics || [];
    
    const totalConcepts = strong.length + weak.length + unstarted.length;
    const masteryRate = totalConcepts > 0 ? Math.round((strong.length / totalConcepts) * 100) : 0;
    
    statTotalSessions.textContent = sessions.length;
    statTotalDoubts.textContent = doubts.length;
    statMasteryRate.textContent = `${masteryRate}%`;
    
    // Strong Topics
    if (strong.length === 0) {
        dashboardStrongTopics.innerHTML = `<div class="text-xs text-slate-500 italic py-2">No concepts mastered yet (&ge; 80% score).</div>`;
    } else {
        dashboardStrongTopics.innerHTML = strong.map(c => `
            <div class="bg-surface/50 border border-border/60 rounded-xl p-3">
                <div class="flex items-center justify-between mb-1.5">
                    <span class="text-xs font-semibold text-slate-800">${c.name}</span>
                    <span class="text-[10px] text-emerald-700 bg-emerald-50 border border-emerald-200 px-1.5 py-0.5 rounded-full font-semibold">${c.mastery_pct}%</span>
                </div>
                <div class="h-1.5 w-full bg-surface rounded-full overflow-hidden">
                    <div class="h-full bg-emerald-500 rounded-full" style="width: ${c.mastery_pct}%;"></div>
                </div>
                ${c.desc ? `<p class="text-[10px] text-slate-500 mt-1 line-clamp-1">${escapeHtml(c.desc)}</p>` : ''}
            </div>
        `).join('');
    }
    
    // Weak Topics
    if (weak.length === 0) {
        dashboardWeakTopics.innerHTML = `<div class="text-xs text-slate-500 italic py-2">No active learning topics in progress (0% &lt; score &lt; 80%).</div>`;
    } else {
        dashboardWeakTopics.innerHTML = weak.map(c => `
            <div class="bg-surface/50 border border-border/60 rounded-xl p-3">
                <div class="flex items-center justify-between mb-1.5">
                    <span class="text-xs font-semibold text-slate-800">${c.name}</span>
                    <span class="text-[10px] text-amber-700 bg-amber-50 border border-amber-200 px-1.5 py-0.5 rounded-full font-semibold">${c.mastery_pct}%</span>
                </div>
                <div class="h-1.5 w-full bg-surface rounded-full overflow-hidden">
                    <div class="h-full bg-amber-500 rounded-full" style="width: ${c.mastery_pct}%;"></div>
                </div>
                ${c.desc ? `<p class="text-[10px] text-slate-500 mt-1 line-clamp-1">${escapeHtml(c.desc)}</p>` : ''}
            </div>
        `).join('');
    }
    
    // Unstarted
    if (unstarted.length === 0) {
        dashboardUnstartedTopics.innerHTML = `<div class="text-xs text-slate-500 italic py-1">No other concepts in database.</div>`;
    } else {
        dashboardUnstartedTopics.innerHTML = `
            <div class="flex flex-wrap gap-1.5">
                ${unstarted.map(c => `
                    <span class="text-[10px] px-2 py-1 bg-surface/50 border border-border rounded-lg text-slate-600 font-semibold" title="${escapeHtml(c.desc || '')}">
                        ${c.name}
                    </span>
                `).join('')}
            </div>`;
    }
    
    // Active Paths
    if (sessions.length === 0) {
        dashboardActivePaths.innerHTML = `<div class="text-xs text-slate-500 italic py-2">No learning sessions found for this student.</div>`;
    } else {
        dashboardActivePaths.innerHTML = sessions.map(s => {
            const planNames = s.active_plan_names || [];
            const planSeqHtml = planNames.length > 0 
                ? `<div class="mt-2 flex flex-wrap items-center gap-1.5">
                     ${planNames.map((name, i) => `
                        <span class="text-[10px] px-2 py-0.5 rounded bg-indigo-50 text-indigo-700 border border-indigo-200 font-semibold">${name}</span>
                        ${i < planNames.length - 1 ? '<i class="fa-solid fa-arrow-right text-slate-400 text-[8px]"></i>' : ''}
                     `).join('')}
                   </div>`
                : `<span class="text-[10px] text-slate-500 block mt-1">Default/No customized path computed yet</span>`;
                
            return `
                <div class="bg-surface/50 border border-border/60 rounded-xl p-3.5">
                    <div class="flex items-center justify-between gap-2">
                        <span class="text-xs font-semibold text-slate-800">${escapeHtml(s.topic || 'Untitled Session')}</span>
                        <span class="text-[9px] text-slate-500">${timeAgo(s.updated_at || s.created_at)}</span>
                    </div>
                    <div class="text-[10px] text-slate-500 mt-1 flex items-center gap-2">
                        <span>${s.turn_count || 0} discussion turns</span>
                        <span>·</span>
                        <span>Session ID: ${s.session_id.substring(0, 8)}...</span>
                    </div>
                    ${planSeqHtml}
                </div>
            `;
        }).join('');
    }
    
    // Doubt Log
    if (doubts.length === 0) {
        dashboardDoubtLog.innerHTML = `<div class="text-xs text-slate-500 italic py-2">No misconceptions or doubts recorded. The student is learning smoothly!</div>`;
    } else {
        dashboardDoubtLog.innerHTML = doubts.map(d => `
            <div class="bg-red-50 border border-red-200 rounded-xl p-3.5 space-y-2">
                <div class="flex items-center justify-between gap-2 border-b border-red-100 pb-1.5">
                    <span class="text-[10px] text-red-700 font-semibold uppercase tracking-wider"><i class="fa-solid fa-triangle-exclamation mr-1"></i>Misconception Detected</span>
                    <span class="text-[9px] text-slate-500">${timeAgo(d.timestamp)}</span>
                </div>
                <div>
                    <span class="block text-[10px] font-bold text-slate-500 uppercase tracking-widest">Student Question</span>
                    <p class="text-xs text-slate-700 italic mt-0.5">&ldquo;${escapeHtml(d.user_input)}&rdquo;</p>
                </div>
                <div>
                    <span class="block text-[10px] font-bold text-slate-500 uppercase tracking-widest">Tutor Guidance / Explanation</span>
                    <div class="text-xs text-slate-700 mt-1 chat-bubble max-w-none bg-white border border-border p-2.5 rounded-xl leading-relaxed">
                        ${renderMarkdown(d.final_response)}
                    </div>
                </div>
                ${d.affected_concepts && d.affected_concepts.length > 0 ? `
                    <div class="flex flex-wrap items-center gap-1.5 mt-1.5">
                        <span class="text-[9px] text-slate-500 uppercase tracking-wider">Affected:</span>
                        ${d.affected_concepts.map(c => `<span class="text-[9px] px-1.5 py-0.5 bg-red-50 border border-red-200 text-red-700 rounded font-semibold">${c}</span>`).join('')}
                    </div>` : ''}
            </div>
        `).join('');
    }
    
    // Activity Feed
    const feed = data.recent_activity || [];
    if (feed.length === 0) {
        dashboardActivityFeed.innerHTML = `<div class="text-xs text-slate-500 italic py-2">No chat exchanges recorded yet.</div>`;
    } else {
        dashboardActivityFeed.innerHTML = feed.map(turn => `
            <div class="border-l-2 border-border pl-4 space-y-1.5 py-1">
                <div class="flex items-center justify-between text-[9px] text-slate-500">
                    <span>${turn.session_id ? `Session ID: ${turn.session_id.substring(0, 8)}...` : ''}</span>
                    <span>${timeAgo(turn.timestamp)}</span>
                </div>
                <div class="flex items-start gap-1.5">
                    <span class="text-[10px] font-semibold text-indigo-600 uppercase tracking-wider mt-0.5 flex-shrink-0 w-8">User:</span>
                    <p class="text-xs text-slate-700 font-medium">&ldquo;${escapeHtml(turn.user_input)}&rdquo;</p>
                </div>
                <div class="flex items-start gap-1.5">
                    <span class="text-[10px] font-semibold text-emerald-600 uppercase tracking-wider mt-0.5 flex-shrink-0 w-8">Tutor:</span>
                    <div class="text-xs text-slate-700 chat-bubble max-w-none p-0 bg-transparent border-none leading-relaxed">
                        ${renderMarkdown(turn.final_response)}
                    </div>
                </div>
            </div>
        `).join('');
    }
}

// Teacher Logout Action
teacherLogoutBtn.addEventListener('click', async () => {
    await signOut();
    onboardTeacherId.value = '';
    onboardTeacherPassword.value = '';
    teacherAuthError.classList.add('hidden');
});

// Student sign-out (sidebar footer)
document.getElementById('studentLogoutBtn')?.addEventListener('click', async () => {
    const ok = await confirmDialog({ title: 'Sign out?', message: 'Your chats stay saved; sign in again to continue.', confirmLabel: 'Sign out' });
    if (ok) await signOut();
});


// Class Overview Navigation Listeners
if (btnViewClassOverview) {
    btnViewClassOverview.addEventListener('click', showClassOverview);
}
if (btnBackToClassOverview) {
    btnBackToClassOverview.addEventListener('click', showClassOverview);
}

// ------------------------------------------------------------------ //
// Start: restore a saved sign-in (and the chat in the URL), else show the sign-in screen
// ------------------------------------------------------------------ //
bootstrap();
