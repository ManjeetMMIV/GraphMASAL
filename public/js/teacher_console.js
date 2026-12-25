// ================================================================== //
// Teacher console: courses (Classroom-style), analytics of the enrolled students, students, materials.
//
// Loaded after app.js and uses its helpers: authFetch, errorDetail, escapeAttr, showToast, confirmDialog,
// renderMarkdown, timeAgo, showShell, state. Every value from the server goes through `esc` (escapeAttr
// also escapes quotes, so it is safe in text and in attributes); clicks are handled by delegation on
// data-action attributes, never inline onclick with interpolated ids.
// ================================================================== //

const TC = {
    courses: [],
    domains: null,        // the knowledge graph's curriculum domains, loaded once
    course: null,         // the open course
    tab: 'overview',
    analytics: null,      // the open course's analytics (overview + students tabs)
    studentId: null,      // student detail open inside the Students tab
    materials: [],
    pollTimer: null,
};

const tcMain = document.getElementById('tcMain');
const tcCourseList = document.getElementById('tcCourseList');
const tcCrumb = document.getElementById('tcCrumb');
const esc = (v) => escapeAttr(v ?? '');

const MATERIAL_ACCEPT = '.pdf,.ppt,.pptx,.doc,.docx,.txt,.md,.png,.jpg,.jpeg';
const TC_TABS = [
    ['overview', 'fa-chart-pie', 'Overview'],
    ['students', 'fa-users', 'Students'],
    ['materials', 'fa-folder-open', 'Materials'],
    ['settings', 'fa-gear', 'Settings'],
];

async function tcApi(url, options = {}) {
    const res = await authFetch(url, options);
    if (!res.ok) throw new Error(await errorDetail(res, 'Request failed'));
    return res.json();
}

// Downloads need the Authorization header, so they go through fetch + a temporary object URL.
async function downloadWithAuth(url, fileName) {
    try {
        const res = await authFetch(url);
        if (!res.ok) throw new Error(await errorDetail(res, 'Download failed'));
        const blob = await res.blob();
        const href = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = href;
        a.download = fileName || 'download';
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(href), 10000);
    } catch (err) {
        showToast(err.message || 'Download failed', 'error');
    }
}

function formatBytes(n) {
    if (!n && n !== 0) return '';
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(0)} KB`;
    return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

function fileIcon(name) {
    const ext = String(name || '').split('.').pop().toLowerCase();
    return { pdf: 'fa-file-pdf text-red-500', ppt: 'fa-file-powerpoint text-orange-500', pptx: 'fa-file-powerpoint text-orange-500',
             doc: 'fa-file-word text-blue-600', docx: 'fa-file-word text-blue-600', png: 'fa-file-image text-emerald-600',
             jpg: 'fa-file-image text-emerald-600', jpeg: 'fa-file-image text-emerald-600' }[ext] || 'fa-file-lines text-slate-500';
}

function masteryBarColor(pct) {
    return pct >= 75 ? 'bg-emerald-500' : pct >= 40 ? 'bg-amber-500' : 'bg-red-500';
}

function statusBadge(status) {
    const styles = {
        'Excelling': ['bg-emerald-50 text-emerald-700 border-emerald-200', 'fa-circle-check'],
        'Needs Attention': ['bg-red-50 text-red-700 border-red-200', 'fa-triangle-exclamation'],
        'On Track': ['bg-amber-50 text-amber-700 border-amber-200', 'fa-clock'],
        'Not started': ['bg-slate-50 text-slate-500 border-slate-200', 'fa-hourglass-start'],
    }[status] || ['bg-slate-50 text-slate-600 border-slate-200', 'fa-circle'];
    return `<span class="${styles[0]} border px-2 py-0.5 rounded-full text-[10px] font-semibold whitespace-nowrap"><i class="fa-solid ${styles[1]} text-[9px] mr-1"></i>${esc(status)}</span>`;
}

// How the numbers are made (src/courses/analytics.py): shown under the Students table and in the Overview.
const ESTIMATE_NOTE = "Concepts are grouped by name across the students' own PDFs, so these are estimates. "
    + 'Mastery averages cover the concepts a student has started. Doubts = misconceptions + wrong Quick Check answers.';

function doubtChip(kind) {
    return kind === 'wrong_answer'
        ? '<span class="text-[9px] font-semibold px-1.5 py-0.5 rounded bg-amber-50 text-amber-700 border border-amber-200">Wrong answer</span>'
        : '<span class="text-[9px] font-semibold px-1.5 py-0.5 rounded bg-red-50 text-red-700 border border-red-200">Misconception</span>';
}

function conceptNames(names) {
    return (names || []).length ? `<span class="text-[10px] text-slate-500">${esc(names.join(', '))}</span>` : '';
}

function domainChips(domains) {
    return (domains || []).map(d => `<span class="text-[10px] bg-indigo-50 text-indigo-700 border border-indigo-200 px-1.5 py-0.5 rounded font-medium">${esc(d)}</span>`).join(' ');
}

function emptyNote(text, icon = 'fa-circle-info') {
    return `<div class="text-xs text-slate-500 italic py-6 text-center"><i class="fa-solid ${icon} text-lg mb-1 block text-slate-400"></i>${esc(text)}</div>`;
}

function spinner() {
    return `<div class="flex justify-center py-10"><i class="fa-solid fa-circle-notch fa-spin text-xl text-indigo-500"></i></div>`;
}

function statTile(label, value, icon, tone = 'indigo') {
    return `<div class="bg-card border border-border rounded-2xl p-4">
        <div class="text-[10px] font-semibold uppercase tracking-wider text-slate-500 flex items-center gap-1.5"><i class="fa-solid ${icon} text-${tone}-500"></i>${esc(label)}</div>
        <div class="text-2xl font-bold text-slate-800 mt-1">${esc(value)}</div>
    </div>`;
}

function stopPolling() {
    if (TC.pollTimer) clearTimeout(TC.pollTimer);
    TC.pollTimer = null;
}

// ------------------------------------------------------------------ //
// Entry, sidebar, home
// ------------------------------------------------------------------ //
async function enterTeacherApp(teacherId) {
    state.teacherId = teacherId;
    document.getElementById('teacherHeaderId').textContent = teacherId;
    document.title = 'Teacher console · COMPASS';
    showShell(document.getElementById('teacherShell'));
    TC.course = null;
    await loadTeacherCourses();
    showTeacherHome();
}

async function loadTeacherCourses() {
    try {
        TC.courses = (await tcApi('/api/teacher/courses')).courses || [];
    } catch (err) {
        TC.courses = [];
        showToast(err.message || 'Could not load your courses', 'error');
    }
    renderCourseList();
}

function renderCourseList() {
    if (!TC.courses.length) {
        tcCourseList.innerHTML = emptyNote('No courses yet', 'fa-chalkboard');
        return;
    }
    tcCourseList.innerHTML = TC.courses.map(c => `
        <button type="button" data-action="open-course" data-course-id="${esc(c.course_id)}"
            class="student-item w-full text-left ${TC.course && TC.course.course_id === c.course_id ? 'active' : ''}">
            <span class="flex items-center gap-2 min-w-0 flex-1">
                <i class="fa-solid fa-book text-indigo-500 text-xs flex-shrink-0"></i>
                <span class="truncate font-semibold text-xs text-slate-700">${esc(c.name)}</span>
            </span>
            <span class="text-[10px] text-slate-500 flex-shrink-0" title="Students">${esc(c.student_count)} <i class="fa-solid fa-user-graduate"></i></span>
        </button>`).join('');
}

function showTeacherHome() {
    stopPolling();
    TC.course = null;
    tcCrumb.textContent = '';
    renderCourseList();
    const cards = TC.courses.map(c => `
        <button type="button" data-action="open-course" data-course-id="${esc(c.course_id)}"
            class="text-left bg-card border border-border rounded-2xl p-5 hover:border-indigo-300 hover:shadow-md transition-all flex flex-col gap-3">
            <div class="flex items-start justify-between gap-2">
                <h3 class="text-base font-bold text-slate-800 leading-tight">${esc(c.name)}</h3>
                <span class="text-[10px] font-mono bg-slate-100 border border-slate-200 text-slate-600 px-1.5 py-0.5 rounded flex-shrink-0" title="Join code">${esc(c.join_code)}</span>
            </div>
            ${c.description ? `<p class="text-xs text-slate-500 line-clamp-2">${esc(c.description)}</p>` : ''}
            <div class="flex flex-wrap gap-1">${domainChips(c.domains)}</div>
            <div class="flex items-center gap-4 text-xs text-slate-600 mt-auto pt-2 border-t border-border/70">
                <span><i class="fa-solid fa-user-graduate text-indigo-500 mr-1"></i>${esc(c.student_count)} students</span>
                <span><i class="fa-solid fa-folder-open text-amber-500 mr-1"></i>${esc(c.material_count)} materials</span>
            </div>
        </button>`).join('');
    tcMain.innerHTML = `
        <div class="max-w-6xl mx-auto space-y-6">
            <div class="flex items-center justify-between">
                <div>
                    <h1 class="text-xl font-bold text-slate-800">My courses</h1>
                    <p class="text-xs text-slate-500 mt-1">Students join a course with its code. Each course's analytics cover what its students study.</p>
                </div>
                <button type="button" data-action="new-course" class="px-3 py-2 text-xs font-semibold bg-primary text-white rounded-xl hover:bg-indigo-500 shadow-md shadow-primary/20"><i class="fa-solid fa-plus mr-1"></i>New course</button>
            </div>
            ${TC.courses.length ? `<div class="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-4">${cards}</div>` : `
            <div class="bg-card border border-dashed border-border rounded-2xl p-10 text-center">
                <i class="fa-solid fa-chalkboard-user text-3xl text-indigo-400 mb-3"></i>
                <p class="text-sm font-semibold text-slate-700">Create your first course</p>
                <p class="text-xs text-slate-500 mt-1 max-w-md mx-auto">Pick the curriculum domains it covers, upload your materials, and share the join code with your students.</p>
                <button type="button" data-action="new-course" class="mt-4 px-4 py-2 text-xs font-semibold bg-primary text-white rounded-xl hover:bg-indigo-500">New course</button>
            </div>`}
        </div>`;
}

async function loadDomains() {
    if (TC.domains) return TC.domains;
    try {
        TC.domains = (await tcApi('/api/teacher/domains')).domains || [];
    } catch (err) {
        showToast(err.message || 'Could not load curriculum domains', 'error');
        return [];
    }
    return TC.domains;
}

function domainCheckboxes(selected, name = 'domains') {
    const chosen = new Set(selected || []);
    if (!TC.domains || !TC.domains.length) return `<p class="text-xs text-slate-500 italic">No curriculum domains in the knowledge graph.</p>`;
    return `<div class="grid grid-cols-2 gap-1.5">${TC.domains.map(d => `
        <label class="flex items-center gap-2 text-xs text-slate-700 bg-surface/60 border border-border rounded-lg px-2.5 py-1.5 cursor-pointer hover:border-indigo-300">
            <input type="checkbox" name="${esc(name)}" value="${esc(d)}" ${chosen.has(d) ? 'checked' : ''} class="accent-indigo-600"> ${esc(d)}
        </label>`).join('')}</div>`;
}

const INPUT_CLS = 'w-full bg-surface border border-border rounded-xl px-3 py-2 text-sm focus:outline-none focus:border-primary text-slate-800';

async function openCreateCourseModal() {
    await loadDomains();
    const overlay = document.createElement('div');
    overlay.className = 'fixed inset-0 bg-black/50 backdrop-blur-sm z-50 flex items-center justify-center p-4';
    overlay.dataset.escClose = '';   // app.js: Esc closes it like its close button
    overlay.innerHTML = `
        <form class="bg-card border border-border rounded-2xl w-full max-w-lg shadow-2xl p-6 space-y-4">
            <div class="flex items-center justify-between">
                <h2 class="text-lg font-bold text-slate-800">New course</h2>
                <button type="button" data-close class="w-8 h-8 rounded-full hover:bg-surface text-slate-500"><i class="fa-solid fa-xmark"></i></button>
            </div>
            <div><label class="block text-xs font-semibold text-slate-600 mb-1">Name</label>
                <input name="name" required maxlength="120" class="${INPUT_CLS}" placeholder="e.g. Computer Networks — Section A"></div>
            <div><label class="block text-xs font-semibold text-slate-600 mb-1">Description <span class="font-normal text-slate-400">(optional)</span></label>
                <textarea name="description" rows="2" maxlength="2000" class="${INPUT_CLS}"></textarea></div>
            <div><label class="block text-xs font-semibold text-slate-600 mb-1">Curriculum domains</label>
                <p class="text-[11px] text-slate-500 mb-2">The course's concepts are these domains' concepts plus those extracted from the PDFs you upload.</p>
                ${domainCheckboxes([])}</div>
            <p data-error class="hidden text-xs text-red-500"></p>
            <div class="flex justify-end gap-2 pt-2">
                <button type="button" data-close class="px-4 py-2 text-xs font-semibold rounded-xl border border-border text-slate-600 hover:bg-surface">Cancel</button>
                <button type="submit" class="px-4 py-2 text-xs font-semibold rounded-xl bg-primary text-white hover:bg-indigo-500">Create course</button>
            </div>
        </form>`;
    document.body.appendChild(overlay);
    const form = overlay.querySelector('form');
    const close = () => overlay.remove();
    overlay.addEventListener('click', e => { if (e.target === overlay || e.target.closest('[data-close]')) close(); });
    form.elements['name'].focus();
    form.addEventListener('submit', async e => {
        e.preventDefault();
        const err = form.querySelector('[data-error]');
        const body = {
            name: form.elements['name'].value,
            description: form.elements['description'].value,
            domains: [...form.querySelectorAll('input[name="domains"]:checked')].map(i => i.value),
        };
        try {
            const course = await tcApi('/api/teacher/courses', { method: 'POST', body: JSON.stringify(body) });
            close();
            await loadTeacherCourses();
            showToast(`Course created. Join code: ${course.join_code}`, 'success', { timeout: 8000 });
            openCourse(course.course_id);
        } catch (ex) {
            err.textContent = ex.message;
            err.classList.remove('hidden');
        }
    });
}

// ------------------------------------------------------------------ //
// One course
// ------------------------------------------------------------------ //
async function openCourse(courseId, tab = 'overview') {
    stopPolling();
    tcMain.innerHTML = spinner();
    try {
        TC.course = await tcApi(`/api/teacher/courses/${encodeURIComponent(courseId)}`);
    } catch (err) {
        showToast(err.message, 'error');
        await loadTeacherCourses();
        return showTeacherHome();
    }
    TC.tab = tab;
    TC.studentId = null;
    TC.analytics = null;
    renderCourseList();
    renderCourseFrame();
    showCourseTab(tab);
}

function renderCourseFrame() {
    const c = TC.course;
    tcCrumb.textContent = `› ${c.name}`;
    tcMain.innerHTML = `
        <div class="max-w-6xl mx-auto space-y-5">
            <div class="glass-card rounded-2xl p-5 flex flex-col md:flex-row md:items-center justify-between gap-4">
                <div class="min-w-0">
                    <h1 class="text-xl font-bold text-slate-800 truncate">${esc(c.name)}</h1>
                    ${c.description ? `<p class="text-xs text-slate-500 mt-1">${esc(c.description)}</p>` : ''}
                    <div class="flex flex-wrap gap-1 mt-2">${domainChips(c.domains) || '<span class="text-[10px] text-slate-400 italic">No curriculum domains (concepts come from uploaded PDFs only)</span>'}</div>
                </div>
                <div class="bg-card/80 border border-indigo-200 rounded-xl px-4 py-3 text-center flex-shrink-0">
                    <div class="text-[10px] uppercase tracking-wider font-semibold text-slate-500">Join code</div>
                    <div class="flex items-center gap-2 mt-1">
                        <span class="font-mono text-2xl font-bold tracking-[0.2em] text-indigo-700">${esc(c.join_code)}</span>
                        <button type="button" data-action="copy-code" title="Copy code" class="text-slate-400 hover:text-indigo-600"><i class="fa-regular fa-copy"></i></button>
                    </div>
                    <div class="text-[10px] text-slate-500 mt-0.5">${esc(c.student_count)} students · ${esc(c.material_count)} materials</div>
                </div>
            </div>
            <nav class="flex gap-1 border-b border-border">
                ${TC_TABS.map(([id, icon, label]) => `
                    <button type="button" data-action="tab" data-tab="${id}"
                        class="tc-tab px-4 py-2 text-xs font-semibold border-b-2 -mb-px ${TC.tab === id ? 'border-primary text-primary' : 'border-transparent text-slate-500 hover:text-slate-800'}">
                        <i class="fa-solid ${icon} mr-1.5"></i>${label}</button>`).join('')}
            </nav>
            <section id="tcTab"></section>
        </div>`;
}

function showCourseTab(tab) {
    stopPolling();
    TC.tab = tab;
    if (tab !== 'students') TC.studentId = null;
    document.querySelectorAll('.tc-tab').forEach(b => {
        const on = b.dataset.tab === tab;
        b.classList.toggle('border-primary', on);
        b.classList.toggle('text-primary', on);
        b.classList.toggle('border-transparent', !on);
        b.classList.toggle('text-slate-500', !on);
    });
    const panel = document.getElementById('tcTab');
    panel.innerHTML = spinner();
    if (tab === 'overview') return loadOverview(panel);
    if (tab === 'students') return TC.studentId ? loadStudentDetail(panel, TC.studentId) : loadStudents(panel);
    if (tab === 'materials') return loadMaterials(panel);
    if (tab === 'settings') return renderSettings(panel);
}

async function courseAnalytics(force = false) {
    if (!TC.analytics || force) {
        TC.analytics = await tcApi(`/api/teacher/courses/${encodeURIComponent(TC.course.course_id)}/analytics`);
    }
    return TC.analytics;
}

// ---- Overview ---------------------------------------------------------------------------------
async function loadOverview(panel) {
    let a;
    try { a = await courseAnalytics(true); } catch (err) { panel.innerHTML = emptyNote(err.message, 'fa-triangle-exclamation'); return; }
    if (TC.tab !== 'overview') return;
    const attention = a.students.filter(s => s.status === 'Needs Attention');
    const conceptCount = (c) => [`${c.students}/${a.total_students} students`,
        c.struggling_students ? `${c.struggling_students} struggling` : '',
        c.doubts ? `${c.doubts} doubts` : ''].filter(Boolean).join(' · ');
    panel.innerHTML = `
        <div class="space-y-5">
            <div class="grid grid-cols-2 md:grid-cols-5 gap-3">
                ${statTile('Students', a.total_students, 'fa-user-graduate')}
                ${statTile('Avg mastery', `${a.class_avg_mastery}%`, 'fa-chart-line', 'emerald')}
                ${statTile('Need attention', a.at_risk_count, 'fa-triangle-exclamation', 'red')}
                ${statTile('Doubts', a.total_doubts, 'fa-heart-crack', 'amber')}
                ${statTile('Concepts studied', a.concepts_studied, 'fa-diagram-project', 'purple')}
            </div>
            <div class="grid grid-cols-1 lg:grid-cols-2 gap-5">
                <div class="bg-card border border-border rounded-2xl p-5">
                    <h3 class="text-sm font-semibold uppercase tracking-wider text-slate-500 mb-3"><i class="fa-solid fa-user-clock text-red-500 mr-1.5"></i>Needs attention</h3>
                    ${attention.length ? `<div class="space-y-2">${attention.map(s => `
                        <button type="button" data-action="open-student" data-student-id="${esc(s.student_id)}"
                            class="w-full bg-red-50/50 border border-red-100 hover:border-red-300 rounded-xl px-3 py-2 text-left">
                            <span class="flex items-center justify-between gap-3">
                                <span class="text-xs font-semibold text-slate-800 truncate">${esc(s.student_id)}</span>
                                <span class="text-[11px] text-slate-600 flex-shrink-0">${esc(s.mastery_rate)}% · ${esc(s.doubts_count)} doubts</span>
                            </span>
                            ${s.attention_concepts.length ? `<span class="block text-[10px] text-red-700 mt-0.5 truncate">Stuck on: ${esc(s.attention_concepts.join(', '))}</span>` : ''}
                        </button>`).join('')}</div>`
                    : emptyNote(a.total_students ? 'Nobody needs attention right now.' : 'No students have joined yet.', 'fa-face-smile')}
                </div>
                <div class="bg-card border border-border rounded-2xl p-5">
                    <h3 class="text-sm font-semibold uppercase tracking-wider text-slate-500 mb-3"><i class="fa-solid fa-heart-crack text-red-500 mr-1.5"></i>Recent doubts</h3>
                    ${a.recent_class_doubts.length ? `<div class="space-y-2 max-h-80 overflow-y-auto custom-scrollbar">${a.recent_class_doubts.map(d => `
                        <div class="border border-red-100 rounded-xl p-3">
                            <div class="flex items-center justify-between gap-2 mb-1">
                                <span class="text-[10px] font-bold text-indigo-600 truncate">${esc(d.student_id)}</span>
                                <span class="flex items-center gap-1.5 flex-shrink-0">${doubtChip(d.doubt_kind)}<span class="text-[9px] text-slate-400">${esc(timeAgo(d.timestamp))}</span></span>
                            </div>
                            <p class="text-xs text-slate-700 line-clamp-2">“${esc(d.user_input)}”</p>
                            ${conceptNames(d.concepts)}
                        </div>`).join('')}</div>`
                    : emptyNote('No doubts recorded yet.', 'fa-circle-check')}
                </div>
            </div>
            <div class="bg-card border border-border rounded-2xl p-5">
                <div class="flex items-center justify-between mb-3 gap-2">
                    <h3 class="text-sm font-semibold uppercase tracking-wider text-slate-500"><i class="fa-solid fa-layer-group text-amber-500 mr-1.5"></i>Where students struggle</h3>
                    <span class="text-[10px] text-slate-400 text-right">${a.common_only ? 'concepts 2+ students study, ' : ''}most struggling first · bar = average mastery</span>
                </div>
                ${a.concept_analytics.length ? `<div class="grid grid-cols-1 md:grid-cols-2 gap-x-6 gap-y-3">${a.concept_analytics.map(c => `
                    <div>
                        <div class="flex items-center justify-between text-xs mb-1 gap-2">
                            <span class="font-semibold text-slate-700 truncate" title="${esc(c.name)}">${esc(c.name)}</span>
                            <span class="text-slate-500 flex-shrink-0">${esc(c.avg_mastery === null ? '—' : `${c.avg_mastery}%`)} · ${esc(conceptCount(c))}</span>
                        </div>
                        <div class="h-1.5 bg-slate-100 rounded-full overflow-hidden"><div class="h-full ${masteryBarColor(c.avg_mastery)}" style="width:${Number(c.avg_mastery) || 0}%"></div></div>
                    </div>`).join('')}</div>`
                : emptyNote(a.common_only && a.concepts_studied ? 'No concept is studied by two or more students yet; see each student.' : 'No study activity yet.')}
                <p class="text-[11px] text-slate-500 mt-3">${esc(ESTIMATE_NOTE)}</p>
            </div>
        </div>`;
}

// ---- Students -----------------------------------------------------------------------------------
async function loadStudents(panel) {
    let a;
    try { a = await courseAnalytics(true); } catch (err) { panel.innerHTML = emptyNote(err.message, 'fa-triangle-exclamation'); return; }
    if (TC.tab !== 'students' || TC.studentId) return;
    if (!a.students.length) {
        panel.innerHTML = `<div class="bg-card border border-dashed border-border rounded-2xl p-10 text-center">
            <i class="fa-solid fa-user-plus text-3xl text-indigo-400 mb-3"></i>
            <p class="text-sm font-semibold text-slate-700">No students yet</p>
            <p class="text-xs text-slate-500 mt-1">Share the join code <span class="font-mono font-bold text-indigo-700">${esc(TC.course.join_code)}</span>. Students enter it under <b>My courses → Join</b>.</p>
        </div>`;
        return;
    }
    panel.innerHTML = `
        <div class="bg-card border border-border rounded-2xl overflow-hidden">
            <table class="w-full text-xs">
                <thead class="bg-surface/70 text-[10px] uppercase tracking-wider text-slate-500">
                    <tr><th class="text-left py-2.5 px-3">Student</th><th class="text-left px-3">Status</th><th class="text-left px-3 w-48">Avg mastery</th>
                        <th class="px-3">Mastered</th><th class="px-3">Learning</th><th class="px-3">Struggling</th><th class="px-3">Doubts</th><th class="px-3">Chats</th><th class="text-left px-3">Last active</th><th></th></tr>
                </thead>
                <tbody class="divide-y divide-border/60">
                ${a.students.map(s => `
                    <tr class="hover:bg-surface/40 cursor-pointer" data-action="open-student" data-student-id="${esc(s.student_id)}">
                        <td class="py-2.5 px-3 font-semibold text-slate-800">${esc(s.student_id)}</td>
                        <td class="px-3">${statusBadge(s.status)}</td>
                        <td class="px-3"><div class="flex items-center gap-2"><span class="font-bold w-9">${esc(s.mastery_rate)}%</span>
                            <div class="h-2 flex-1 bg-slate-100 rounded-full overflow-hidden"><div class="h-full ${masteryBarColor(s.mastery_rate)}" style="width:${Number(s.mastery_rate) || 0}%"></div></div></div></td>
                        <td class="px-3 text-center text-emerald-600 font-semibold">${esc(s.mastered_count)}</td>
                        <td class="px-3 text-center text-amber-600 font-semibold">${esc(s.learning_count)}</td>
                        <td class="px-3 text-center ${s.struggling_count ? 'text-red-600 font-bold' : 'text-slate-400'}">${esc(s.struggling_count)}</td>
                        <td class="px-3 text-center ${s.doubts_count ? 'text-red-600 font-bold' : 'text-slate-400'}">${esc(s.doubts_count)}</td>
                        <td class="px-3 text-center">${esc(s.sessions_count)}</td>
                        <td class="px-3 text-slate-500">${s.last_active ? esc(timeAgo(s.last_active)) : '—'}</td>
                        <td class="px-3 text-right"><button type="button" data-action="remove-student" data-student-id="${esc(s.student_id)}" title="Remove from course"
                            class="text-slate-400 hover:text-red-600 p-1"><i class="fa-solid fa-user-minus"></i></button></td>
                    </tr>`).join('')}
                </tbody>
            </table>
        </div>
        <p class="text-[11px] text-slate-500 mt-2">${esc(ESTIMATE_NOTE)} Mastered ≥ 80%, learning 50–79%, struggling below 50%.</p>`;
}

function topicList(items, tone, empty) {
    if (!items.length) return `<div class="text-xs text-slate-500 italic py-2">${esc(empty)}</div>`;
    return items.map(c => `
        <div class="bg-surface/50 border border-border/60 rounded-xl p-2.5">
            <div class="flex items-center justify-between gap-2 mb-1">
                <span class="text-xs font-semibold text-slate-800 truncate" title="${esc(c.name)}">${esc(c.name)}</span>
                <span class="text-[10px] text-${tone}-700 bg-${tone}-50 border border-${tone}-200 px-1.5 py-0.5 rounded-full font-semibold">${esc(c.mastery_pct)}%</span>
            </div>
            <div class="h-1.5 bg-slate-100 rounded-full overflow-hidden"><div class="h-full bg-${tone}-500" style="width:${Number(c.mastery_pct) || 0}%"></div></div>
        </div>`).join('');
}

async function loadStudentDetail(panel, studentId) {
    let p;
    try {
        p = await tcApi(`/api/teacher/courses/${encodeURIComponent(TC.course.course_id)}/students/${encodeURIComponent(studentId)}`);
    } catch (err) {
        panel.innerHTML = emptyNote(err.message, 'fa-triangle-exclamation');
        return;
    }
    if (TC.studentId !== studentId) return;
    const mp = p.mastery_profile;
    panel.innerHTML = `
        <div class="space-y-5">
            <div class="flex items-center justify-between">
                <button type="button" data-action="back-to-students" class="text-xs font-semibold text-indigo-600 hover:underline"><i class="fa-solid fa-arrow-left mr-1"></i>All students</button>
                <button type="button" data-action="remove-student" data-student-id="${esc(studentId)}" class="text-xs text-slate-500 hover:text-red-600"><i class="fa-solid fa-user-minus mr-1"></i>Remove from course</button>
            </div>
            <div class="flex items-center gap-3">
                <div class="w-10 h-10 rounded-full bg-indigo-50 border border-indigo-200 text-indigo-600 flex items-center justify-center font-bold">${esc(studentId.slice(0, 2).toUpperCase())}</div>
                <div><h2 class="text-lg font-bold text-slate-800">${esc(studentId)}</h2>${statusBadge(p.status)}</div>
            </div>
            <div class="grid grid-cols-2 md:grid-cols-4 gap-3">
                ${statTile('Avg mastery', `${p.mastery_rate}%`, 'fa-chart-line', 'emerald')}
                ${statTile('Mastered', `${p.mastered_count}/${p.started_count}`, 'fa-circle-check', 'emerald')}
                ${statTile('Chats', p.sessions_count, 'fa-comments')}
                ${statTile('Doubts', p.doubts_count, 'fa-heart-crack', 'red')}
            </div>
            <div class="grid grid-cols-1 lg:grid-cols-3 gap-5">
                <div class="bg-card border border-border rounded-2xl p-4"><h3 class="text-xs font-semibold uppercase tracking-wider text-slate-500 mb-3">Mastered (≥ 80%)</h3>
                    <div class="space-y-2 max-h-80 overflow-y-auto custom-scrollbar">${topicList(mp.mastered, 'emerald', 'Nothing mastered yet.')}</div></div>
                <div class="bg-card border border-border rounded-2xl p-4"><h3 class="text-xs font-semibold uppercase tracking-wider text-slate-500 mb-3">Learning (50–79%)</h3>
                    <div class="space-y-2 max-h-80 overflow-y-auto custom-scrollbar">${topicList(mp.learning, 'amber', 'No concepts in progress.')}</div></div>
                <div class="bg-card border border-border rounded-2xl p-4"><h3 class="text-xs font-semibold uppercase tracking-wider text-slate-500 mb-3">Struggling (&lt; 50%)</h3>
                    <div class="space-y-2 max-h-80 overflow-y-auto custom-scrollbar">${topicList(mp.struggling, 'red', 'Nothing to worry about.')}</div></div>
            </div>
            <div class="grid grid-cols-1 lg:grid-cols-2 gap-5">
                <div class="bg-card border border-border rounded-2xl p-4">
                    <h3 class="text-xs font-semibold uppercase tracking-wider text-slate-500 mb-3">Chats & learning paths</h3>
                    <div class="space-y-2 max-h-96 overflow-y-auto custom-scrollbar">${p.sessions.length ? p.sessions.map(s => `
                        <div class="border border-border/60 rounded-xl p-3">
                            <div class="flex justify-between gap-2"><span class="text-xs font-semibold text-slate-800">${esc(s.topic || 'Untitled chat')}</span>
                                <span class="text-[9px] text-slate-500">${esc(timeAgo(s.updated_at || s.created_at))}</span></div>
                            <div class="text-[10px] text-slate-500 mt-0.5">${esc(s.turn_count)} turns</div>
                            ${s.active_plan_names.length ? `<div class="mt-1.5 flex flex-wrap items-center gap-1">${s.active_plan_names.map(n =>
                                `<span class="text-[10px] px-1.5 py-0.5 rounded bg-indigo-50 text-indigo-700 border border-indigo-200">${esc(n)}</span>`).join('<i class="fa-solid fa-arrow-right text-slate-300 text-[8px]"></i>')}</div>` : ''}
                        </div>`).join('') : '<div class="text-xs text-slate-500 italic">No chats yet.</div>'}</div>
                </div>
                <div class="bg-card border border-border rounded-2xl p-4">
                    <h3 class="text-xs font-semibold uppercase tracking-wider text-slate-500 mb-3">Doubts (misconceptions & wrong answers)</h3>
                    <div class="space-y-2 max-h-96 overflow-y-auto custom-scrollbar">${p.doubts.length ? p.doubts.map(d => `
                        <details class="border border-red-100 bg-red-50/40 rounded-xl p-3">
                            <summary class="text-xs text-slate-700 cursor-pointer">${doubtChip(d.doubt_kind)} “${esc(d.user_input)}” <span class="text-[9px] text-slate-400 ml-1">${esc(timeAgo(d.timestamp))}</span>
                                ${d.concepts.length ? `<div class="mt-1">${conceptNames(d.concepts)}</div>` : ''}</summary>
                            <div class="text-xs text-slate-700 mt-2 chat-bubble max-w-none bg-surface border border-border p-2.5 rounded-xl">${renderMarkdown(d.final_response || '')}</div>
                        </details>`).join('') : '<div class="text-xs text-slate-500 italic">No doubts recorded.</div>'}</div>
                </div>
            </div>
            <div class="bg-card border border-border rounded-2xl p-4">
                <h3 class="text-xs font-semibold uppercase tracking-wider text-slate-500 mb-3">Recent activity</h3>
                <div class="space-y-3 max-h-[500px] overflow-y-auto custom-scrollbar">${p.recent_activity.length ? p.recent_activity.map(t => `
                    <details class="border-l-2 border-border pl-3">
                        <summary class="text-xs text-slate-700 cursor-pointer"><span class="font-semibold text-indigo-600 mr-1">Q:</span>${esc(t.user_input)} <span class="text-[9px] text-slate-400 ml-1">${esc(timeAgo(t.timestamp))}</span></summary>
                        <div class="text-xs text-slate-700 mt-1.5 chat-bubble max-w-none p-0 bg-transparent border-none">${renderMarkdown(t.final_response || '')}</div>
                    </details>`).join('') : '<div class="text-xs text-slate-500 italic">No activity yet.</div>'}</div>
            </div>
        </div>`;
}

async function removeStudent(studentId) {
    const ok = await confirmDialog({ title: 'Remove student?', message: `Remove "${studentId}" from ${TC.course.name}? Their chats and progress are kept; they can rejoin with the code.`, confirmLabel: 'Remove', danger: true });
    if (!ok) return;
    try {
        await tcApi(`/api/teacher/courses/${encodeURIComponent(TC.course.course_id)}/students/${encodeURIComponent(studentId)}`, { method: 'DELETE' });
        showToast('Student removed', 'success');
        TC.studentId = null;
        await loadTeacherCourses();
        openCourse(TC.course.course_id, 'students');
    } catch (err) {
        showToast(err.message, 'error');
    }
}

// ---- Materials ----------------------------------------------------------------------------------
const STATUS_CHIPS = {
    stored: ['bg-slate-50 text-slate-600 border-slate-200', 'fa-hourglass-start', 'Queued for the tutor'],
    ingesting: ['bg-indigo-50 text-indigo-700 border-indigo-200', 'fa-circle-notch fa-spin', 'Adding to the tutor…'],
    ingested: ['bg-emerald-50 text-emerald-700 border-emerald-200', 'fa-brain', 'Used by the tutor'],
    failed: ['bg-red-50 text-red-700 border-red-200', 'fa-triangle-exclamation', 'Tutor import failed'],
    not_pdf: ['bg-slate-50 text-slate-500 border-slate-200', 'fa-download', 'Download only'],
};

async function loadMaterials(panel) {
    try {
        TC.materials = (await tcApi(`/api/teacher/courses/${encodeURIComponent(TC.course.course_id)}/materials`)).materials || [];
    } catch (err) {
        panel.innerHTML = emptyNote(err.message, 'fa-triangle-exclamation');
        return;
    }
    if (TC.tab !== 'materials') return;
    renderMaterials(panel);
    if (TC.materials.some(m => m.ingest_status === 'stored' || m.ingest_status === 'ingesting')) {
        TC.pollTimer = setTimeout(() => { if (TC.tab === 'materials') loadMaterials(panel); }, 4000);
    }
}

function renderMaterials(panel) {
    panel.innerHTML = `
        <div class="space-y-4">
            <label id="tcDrop" class="block border-2 border-dashed border-border rounded-2xl p-6 text-center hover:border-primary/50 cursor-pointer bg-card/60 transition-all">
                <input type="file" id="tcFileInput" multiple accept="${MATERIAL_ACCEPT}" class="hidden">
                <i class="fa-solid fa-cloud-arrow-up text-2xl text-indigo-400 mb-2"></i>
                <p class="text-sm font-semibold text-slate-700">Drop files here or click to upload</p>
                <p class="text-[11px] text-slate-500 mt-1">PDF, PowerPoint, Word, text, Markdown or images, up to 25 MB each. Enrolled students can download them; PDFs are also given to the AI tutor for this course's students.</p>
            </label>
            <div id="tcUploadStatus" class="hidden text-xs text-indigo-600"><i class="fa-solid fa-circle-notch fa-spin mr-1"></i><span></span></div>
            <div class="bg-card border border-border rounded-2xl divide-y divide-border/60">
                ${TC.materials.length ? TC.materials.map(m => {
                    const chip = STATUS_CHIPS[m.ingest_status] || STATUS_CHIPS.not_pdf;
                    return `<div class="flex items-center gap-3 px-4 py-3">
                        <i class="fa-solid ${fileIcon(m.file_name)} text-lg w-5 text-center"></i>
                        <div class="min-w-0 flex-1">
                            <div class="text-sm font-semibold text-slate-800 truncate">${esc(m.title || m.file_name)}</div>
                            <div class="text-[11px] text-slate-500">${esc(m.file_name)} · ${esc(formatBytes(m.size))} · ${esc(timeAgo(m.uploaded_at))}</div>
                        </div>
                        <span class="${chip[0]} border px-2 py-0.5 rounded-full text-[10px] font-semibold whitespace-nowrap" title="${esc(m.ingest_error || '')}"><i class="fa-solid ${chip[1]} mr-1"></i>${chip[2]}</span>
                        <button type="button" data-action="download-material" data-material-id="${esc(m.material_id)}" data-file-name="${esc(m.file_name)}" title="Download" class="text-slate-400 hover:text-indigo-600 p-1.5"><i class="fa-solid fa-download"></i></button>
                        <button type="button" data-action="delete-material" data-material-id="${esc(m.material_id)}" data-file-name="${esc(m.file_name)}" title="Delete" class="text-slate-400 hover:text-red-600 p-1.5"><i class="fa-solid fa-trash-can"></i></button>
                    </div>`;
                }).join('') : emptyNote('No materials yet.', 'fa-folder-open')}
            </div>
        </div>`;
    const input = panel.querySelector('#tcFileInput');
    const drop = panel.querySelector('#tcDrop');
    input.addEventListener('change', () => uploadMaterials([...input.files]));
    drop.addEventListener('dragover', e => { e.preventDefault(); drop.classList.add('border-primary'); });
    drop.addEventListener('dragleave', () => drop.classList.remove('border-primary'));
    drop.addEventListener('drop', e => { e.preventDefault(); drop.classList.remove('border-primary'); uploadMaterials([...e.dataTransfer.files]); });
}

async function uploadMaterials(files) {
    if (!files.length) return;
    const status = document.getElementById('tcUploadStatus');
    const courseId = TC.course.course_id;
    let ok = 0;
    for (const [i, file] of files.entries()) {
        if (status) { status.classList.remove('hidden'); status.querySelector('span').textContent = `Uploading ${file.name} (${i + 1}/${files.length})…`; }
        const fd = new FormData();
        fd.append('file', file);
        try {
            const res = await authFetch(`/api/teacher/courses/${encodeURIComponent(courseId)}/materials`, { method: 'POST', body: fd });
            if (!res.ok) throw new Error(await errorDetail(res, 'Upload failed'));
            ok += 1;
        } catch (err) {
            showToast(`${file.name}: ${err.message}`, 'error');
        }
    }
    if (ok) showToast(`${ok} file(s) uploaded`, 'success');
    if (TC.course && TC.course.course_id === courseId) {
        await loadTeacherCourses();
        openCourse(courseId, 'materials');
    }
}

async function deleteMaterial(materialId, fileName) {
    const ok = await confirmDialog({ title: 'Delete material?', message: `Delete "${fileName}"? Students lose access and the tutor stops using it.`, confirmLabel: 'Delete', danger: true });
    if (!ok) return;
    try {
        await tcApi(`/api/teacher/courses/${encodeURIComponent(TC.course.course_id)}/materials/${encodeURIComponent(materialId)}`, { method: 'DELETE' });
        showToast('Material deleted', 'success');
        await loadTeacherCourses();
        openCourse(TC.course.course_id, 'materials');
    } catch (err) {
        showToast(err.message, 'error');
    }
}

// ---- Settings -----------------------------------------------------------------------------------
async function renderSettings(panel) {
    await loadDomains();
    if (TC.tab !== 'settings') return;
    const c = TC.course;
    panel.innerHTML = `
        <div class="grid grid-cols-1 lg:grid-cols-3 gap-5">
            <form id="tcSettingsForm" class="lg:col-span-2 bg-card border border-border rounded-2xl p-5 space-y-4">
                <h3 class="text-sm font-semibold text-slate-800">Course details</h3>
                <div><label class="block text-xs font-semibold text-slate-600 mb-1">Name</label>
                    <input name="name" required maxlength="120" class="${INPUT_CLS}" value="${esc(c.name)}"></div>
                <div><label class="block text-xs font-semibold text-slate-600 mb-1">Description</label>
                    <textarea name="description" rows="3" maxlength="2000" class="${INPUT_CLS}">${esc(c.description)}</textarea></div>
                <div><label class="block text-xs font-semibold text-slate-600 mb-1">Curriculum domains</label>${domainCheckboxes(c.domains)}</div>
                <div class="flex justify-end"><button type="submit" class="px-4 py-2 text-xs font-semibold rounded-xl bg-primary text-white hover:bg-indigo-500">Save changes</button></div>
            </form>
            <div class="space-y-5">
                <div class="bg-card border border-border rounded-2xl p-5 space-y-2">
                    <h3 class="text-sm font-semibold text-slate-800">Join code</h3>
                    <p class="text-xs text-slate-500">A new code stops the old one from working. Students already enrolled stay enrolled.</p>
                    <button type="button" data-action="regen-code" class="px-3 py-2 text-xs font-semibold rounded-xl border border-border text-slate-700 hover:bg-surface"><i class="fa-solid fa-rotate mr-1"></i>New join code</button>
                </div>
                <div class="bg-card border border-red-200 rounded-2xl p-5 space-y-2">
                    <h3 class="text-sm font-semibold text-red-700">Delete course</h3>
                    <p class="text-xs text-slate-500">Removes the course, its enrollments and materials. Students' own chats and progress are kept.</p>
                    <button type="button" data-action="delete-course" class="px-3 py-2 text-xs font-semibold rounded-xl bg-red-50 text-red-700 border border-red-200 hover:bg-red-100"><i class="fa-solid fa-trash-can mr-1"></i>Delete course</button>
                </div>
            </div>
        </div>`;
    panel.querySelector('#tcSettingsForm').addEventListener('submit', async e => {
        e.preventDefault();
        const f = e.target;
        const body = { name: f.elements['name'].value, description: f.elements['description'].value,
                       domains: [...f.querySelectorAll('input[name="domains"]:checked')].map(i => i.value) };
        try {
            await tcApi(`/api/teacher/courses/${encodeURIComponent(c.course_id)}`, { method: 'PATCH', body: JSON.stringify(body) });
            showToast('Course saved', 'success');
            await loadTeacherCourses();
            openCourse(c.course_id, 'settings');
        } catch (err) {
            showToast(err.message, 'error');
        }
    });
}

async function regenerateCode() {
    const ok = await confirmDialog({ title: 'New join code?', message: 'The current code will stop working.', confirmLabel: 'Generate' });
    if (!ok) return;
    try {
        const c = await tcApi(`/api/teacher/courses/${encodeURIComponent(TC.course.course_id)}`, { method: 'PATCH', body: JSON.stringify({ regenerate_code: true }) });
        showToast(`New join code: ${c.join_code}`, 'success', { timeout: 8000 });
        await loadTeacherCourses();
        openCourse(c.course_id, 'settings');
    } catch (err) {
        showToast(err.message, 'error');
    }
}

async function deleteCourse() {
    const c = TC.course;
    const ok = await confirmDialog({ title: 'Delete course?', message: `Delete "${c.name}" with its ${c.material_count} materials and ${c.student_count} enrollments? This cannot be undone.`, confirmLabel: 'Delete course', danger: true });
    if (!ok) return;
    try {
        await tcApi(`/api/teacher/courses/${encodeURIComponent(c.course_id)}`, { method: 'DELETE' });
        showToast('Course deleted', 'success');
        await loadTeacherCourses();
        showTeacherHome();
    } catch (err) {
        showToast(err.message, 'error');
    }
}

// ------------------------------------------------------------------ //
// One delegated click handler for the whole console
// ------------------------------------------------------------------ //
function onTeacherClick(e) {
    const el = e.target.closest('[data-action]');
    if (!el) return;
    const action = el.dataset.action;
    if (action === 'remove-student' || action === 'download-material' || action === 'delete-material') e.stopPropagation();
    switch (action) {
        case 'open-course': return openCourse(el.dataset.courseId);
        case 'new-course': return openCreateCourseModal();
        case 'tab': return showCourseTab(el.dataset.tab);
        case 'copy-code':
            navigator.clipboard?.writeText(TC.course.join_code).then(() => showToast('Join code copied', 'success'),
                () => showToast(TC.course.join_code, 'info'));
            return;
        case 'open-student':
            TC.studentId = el.dataset.studentId;
            if (TC.tab !== 'students') return showCourseTab('students');
            return loadStudentDetail(document.getElementById('tcTab'), TC.studentId);
        case 'back-to-students':
            TC.studentId = null;
            return showCourseTab('students');
        case 'remove-student': return removeStudent(el.dataset.studentId);
        case 'download-material':
            return downloadWithAuth(`/api/teacher/courses/${encodeURIComponent(TC.course.course_id)}/materials/${encodeURIComponent(el.dataset.materialId)}/download`, el.dataset.fileName);
        case 'delete-material': return deleteMaterial(el.dataset.materialId, el.dataset.fileName);
        case 'regen-code': return regenerateCode();
        case 'delete-course': return deleteCourse();
    }
}

document.getElementById('teacherShell').addEventListener('click', onTeacherClick);
document.getElementById('tcHomeBtn').addEventListener('click', async () => { await loadTeacherCourses(); showTeacherHome(); });
document.getElementById('tcNewCourseBtn').addEventListener('click', openCreateCourseModal);
