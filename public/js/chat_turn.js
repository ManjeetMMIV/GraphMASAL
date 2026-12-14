/*
 * How a chat turn ends, decided from what the SSE stream delivered (Phase 4 audit fix #6).
 *
 * The server sends `token` events (an unverified draft), then one `message` event (the
 * authoritative answer: CRAG-checked, video links appended), then `turn_meta` and `done`. A
 * failure ends with `error` and no `done`. If the connection closes with neither, the turn was
 * interrupted: the draft is shown with a warning and is never committed to the conversation,
 * because the server never confirmed it.
 *
 * finalizeTurn({ sawDone, turnError, finalMessage, draft }) returns:
 *   status          'done' | 'error' | 'interrupted'
 *   commit          whether the turn goes into the local chat history
 *   assistantContent the assistant text to commit (only ever the authoritative message)
 *   displayMarkdown markdown to (re)render in the bubble, or null to leave the bubble as it is
 *   notice          a warning line to show under the bubble, or null
 *
 * Loaded in the browser before app.js; also exported for the node-based test
 * (tests/test_chat_turn_js.py).
 */
(function (root) {
    'use strict';

    const NO_OUTPUT = 'Workflow completed with no specific output.';

    function finalizeTurn({ sawDone = false, turnError = null, finalMessage = '', draft = '' } = {}) {
        const hasFinal = typeof finalMessage === 'string' && finalMessage.length > 0;
        const hasDraft = typeof draft === 'string' && draft.length > 0;

        if (turnError) {
            // The error event already replaced an answerless bubble with the error. If the final
            // answer had arrived, keep it on screen and in history, and add the error under it.
            return {
                status: 'error',
                commit: hasFinal,
                assistantContent: hasFinal ? finalMessage : null,
                displayMarkdown: hasFinal ? finalMessage : null,
                notice: hasFinal ? `Error after the answer: ${turnError}` : null,
            };
        }

        if (sawDone) {
            return {
                status: 'done',
                commit: true,
                assistantContent: hasFinal ? finalMessage : 'Workflow completed.',
                displayMarkdown: hasFinal ? finalMessage : NO_OUTPUT,
                notice: null,
            };
        }

        // Neither `done` nor `error`: the stream was cut off.
        if (hasFinal) {
            return {
                status: 'interrupted',
                commit: true,
                assistantContent: finalMessage,
                displayMarkdown: finalMessage,
                notice: 'The connection closed before the turn finished; the answer is complete, but the turn may not have been saved.',
            };
        }
        return {
            status: 'interrupted',
            commit: false,
            assistantContent: null,
            displayMarkdown: hasDraft ? draft : null,
            notice: hasDraft
                ? 'The response was interrupted. The text above is an unverified draft and was not saved to the conversation.'
                : 'The response was interrupted before any answer arrived. Please try again.',
        };
    }

    const api = { finalizeTurn };
    if (typeof module !== 'undefined' && module.exports) {
        module.exports = api;
    }
    root.finalizeTurn = finalizeTurn;
})(typeof globalThis !== 'undefined' ? globalThis : this);
