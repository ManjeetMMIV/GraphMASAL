// ================================================================== //
// Student side of courses: "My courses" in the sidebar (join with a code, open a course to download its
// materials, leave), and the chat's course picker (the tutor then uses that course's materials).
//
// Loaded after app.js and teacher_console.js; uses authFetch, errorDetail, escapeAttr, showToast,
// promptDialog, confirmDialog, timeAgo, state, and downloadWithAuth / formatBytes / fileIcon.
// ================================================================== //

const myCourseList = document.getElementById('myCourseList');
const chatCourseWrap = document.getElementById('chatCourseWrap');
const chatCourseSelect = document.getElementById('chatCourseSelect');
const sEsc = (v) => escapeAttr(v ?? '');

async function loadMyCourses() {
    try {
        const res = await authFetch('/api/courses');
        if (!res.ok) throw new Error(await errorDetail(res, 'Could not load your courses'));
        state.myCourses = (await res.json()).courses || [];
    } catch (err) {
        state.myCourses = [];
        myCourseList.innerHTML = `<div class="text-[11px] text-red-500 px-1">${sEsc(err.message)}</div>`;
        syncChatCourse();
        return;
    }
    renderMyCourses();
    syncChatCourse();
}

function renderMyCourses() {
    if (!state.myCourses.length) {
        myCourseList.innerHTML = `<div class="text-[11px] text-slate-500 px-1 py-1">No courses yet. Ask your teacher for a join code.</div>`;
        return;
    }
    myCourseList.innerHTML = state.myCourses.map(c => `
        <button type="button" data-course-id="${sEsc(c.course_id)}"
            class="w-full flex items-center gap-2 px-2 py-1.5 rounded-lg text-left text-xs hover:bg-card border border-transparent hover:border-indigo-200 transition-all">
            <i class="fa-solid fa-book text-indigo-500 text-[11px] flex-shrink-0"></i>
            <span class="truncate font-semibold text-slate-700 flex-1">${sEsc(c.name)}</span>
            <span class="text-[10px] text-slate-400 flex-shrink-0 truncate max-w-[70px]">${sEsc(c.teacher_id)}</span>
        </button>`).join('');
}

// The picker shows the open chat's course; hidden until the student has a course.
function syncChatCourse() {
    const courses = state.myCourses || [];
    chatCourseWrap.classList.toggle('hidden', !courses.length);
    chatCourseWrap.classList.toggle('flex', !!courses.length);
    const known = courses.some(c => c.course_id === state.courseId);
    chatCourseSelect.innerHTML = `<option value="">No course</option>` + courses.map(c =>
        `<option value="${sEsc(c.course_id)}">${sEsc(c.name)}</option>`).join('') +
        (state.courseId && !known ? `<option value="${sEsc(state.courseId)}">(course you left)</option>` : '');
    chatCourseSelect.value = state.courseId || '';
}

chatCourseSelect.addEventListener('change', async () => {
    const next = chatCourseSelect.value || null;
    const prev = state.courseId;
    if (busyGuard()) { chatCourseSelect.value = prev || ''; return; }
    state.courseId = next;
    if (!state.sessionId) return;      // an unsaved chat sends it when it is created (createSession)
    try {
        const res = await authFetch(`/api/session/${encodeURIComponent(state.sessionId)}/course`, {
            method: 'PUT', body: JSON.stringify({ course_id: next }),
        });
        if (!res.ok) throw new Error(await errorDetail(res, 'Could not change the chat\'s course'));
        const name = (state.myCourses.find(c => c.course_id === next) || {}).name;
        showToast(next ? `This chat now uses ${name || 'the course'}'s materials.` : 'This chat is no longer tied to a course.', 'success');
    } catch (err) {
        state.courseId = prev;
        syncChatCourse();
        showToast(err.message, 'error');
    }
});

document.getElementById('joinCourseBtn').addEventListener('click', async () => {
    const code = await promptDialog({ title: 'Join a course', message: 'Enter the code your teacher gave you.',
                                      confirmLabel: 'Join', placeholder: 'e.g. K7MX4Q' });
    if (!code || !code.trim()) return;
    try {
        const res = await authFetch('/api/courses/join', { method: 'POST', body: JSON.stringify({ code }) });
        if (!res.ok) throw new Error(await errorDetail(res, 'Could not join'));
        const data = await res.json();
        showToast(data.status === 'joined' ? `Joined ${data.course.name}` : `You are already in ${data.course.name}`, 'success');
        await loadMyCourses();
        openStudentCourse(data.course.course_id);
    } catch (err) {
        showToast(err.message, 'error');
    }
});

myCourseList.addEventListener('click', e => {
    const btn = e.target.closest('[data-course-id]');
    if (btn) openStudentCourse(btn.dataset.courseId);
});

async function openStudentCourse(courseId) {
    let data;
    try {
        const res = await authFetch(`/api/courses/${encodeURIComponent(courseId)}`);
        if (!res.ok) throw new Error(await errorDetail(res, 'Could not open the course'));
        data = await res.json();
    } catch (err) {
        showToast(err.message, 'error');
        loadMyCourses();
        return;
    }
    const c = data.course;
    const materials = data.materials || [];
    const overlay = document.createElement('div');
    overlay.className = 'fixed inset-0 bg-black/50 backdrop-blur-sm z-50 flex justify-end';
    overlay.dataset.escClose = '';   // app.js: Esc closes it like its close button
    overlay.innerHTML = `
        <div class="bg-card border-l border-border w-full max-w-md h-full flex flex-col shadow-2xl">
            <div class="p-5 border-b border-border flex items-start justify-between gap-3">
                <div class="min-w-0">
                    <h2 class="text-lg font-bold text-slate-800">${sEsc(c.name)}</h2>
                    <p class="text-xs text-slate-500 mt-0.5"><i class="fa-solid fa-chalkboard-user mr-1"></i>${sEsc(c.teacher_id)}</p>
                    ${c.description ? `<p class="text-xs text-slate-600 mt-2">${sEsc(c.description)}</p>` : ''}
                    <div class="flex flex-wrap gap-1 mt-2">${(c.domains || []).map(d => `<span class="text-[10px] bg-indigo-50 text-indigo-700 border border-indigo-200 px-1.5 py-0.5 rounded">${sEsc(d)}</span>`).join('')}</div>
                </div>
                <button type="button" data-close class="w-8 h-8 rounded-full hover:bg-surface text-slate-500 flex-shrink-0"><i class="fa-solid fa-xmark"></i></button>
            </div>
            <div class="flex-1 overflow-y-auto custom-scrollbar p-5 space-y-3">
                <div class="flex items-center justify-between">
                    <h3 class="text-xs font-semibold uppercase tracking-wider text-slate-500">Course materials</h3>
                    <button type="button" data-use class="text-[11px] font-semibold text-indigo-600 hover:underline">Use in this chat</button>
                </div>
                ${materials.length ? materials.map(m => `
                    <div class="flex items-center gap-3 border border-border rounded-xl px-3 py-2.5 bg-card/60">
                        <i class="fa-solid ${fileIcon(m.file_name)} text-lg w-5 text-center"></i>
                        <div class="min-w-0 flex-1">
                            <div class="text-xs font-semibold text-slate-800 truncate">${sEsc(m.title || m.file_name)}</div>
                            <div class="text-[10px] text-slate-500">${sEsc(formatBytes(m.size))} · ${sEsc(timeAgo(m.uploaded_at))}${m.ingest_status === 'ingested' ? ' · <i class="fa-solid fa-brain text-indigo-500"></i> the tutor knows this' : ''}</div>
                        </div>
                        <button type="button" data-download="${sEsc(m.material_id)}" data-file-name="${sEsc(m.file_name)}" title="Download"
                            class="text-slate-500 hover:text-indigo-600 p-1.5"><i class="fa-solid fa-download"></i></button>
                    </div>`).join('') : '<div class="text-xs text-slate-500 italic py-6 text-center">Your teacher has not uploaded materials yet.</div>'}
            </div>
            <div class="p-4 border-t border-border">
                <button type="button" data-leave class="w-full py-2 text-xs font-semibold rounded-xl bg-rose-50 text-rose-600 border border-rose-200 hover:bg-rose-100"><i class="fa-solid fa-right-from-bracket mr-1"></i>Leave course</button>
            </div>
        </div>`;
    document.body.appendChild(overlay);
    const close = () => overlay.remove();
    overlay.addEventListener('click', async e => {
        if (e.target === overlay || e.target.closest('[data-close]')) return close();
        const dl = e.target.closest('[data-download]');
        if (dl) {
            return downloadWithAuth(`/api/courses/${encodeURIComponent(c.course_id)}/materials/${encodeURIComponent(dl.dataset.download)}/download`, dl.dataset.fileName);
        }
        if (e.target.closest('[data-use]')) {
            close();
            chatCourseSelect.value = c.course_id;
            chatCourseSelect.dispatchEvent(new Event('change'));
            return;
        }
        if (e.target.closest('[data-leave]')) {
            const ok = await confirmDialog({ title: 'Leave course?', message: `Leave ${c.name}? Your chats and progress are kept; you can rejoin with the code.`, confirmLabel: 'Leave', danger: true });
            if (!ok) return;
            const res = await authFetch(`/api/courses/${encodeURIComponent(c.course_id)}`, { method: 'DELETE' });
            if (!res.ok) return showToast(await errorDetail(res, 'Could not leave'), 'error');
            if (state.courseId === c.course_id) state.courseId = null;
            close();
            showToast(`You left ${c.name}`, 'success');
            loadMyCourses();
        }
    });
}
