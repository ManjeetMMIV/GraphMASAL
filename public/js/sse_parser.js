/*
 * Incremental Server-Sent Events parser for fetch() response streams (Phase 4).
 *
 * Network chunks can split an event anywhere, even in the middle of a CRLF, so text is buffered
 * and an event is dispatched only once its terminating blank line has arrived. Lines may end in
 * CRLF (sse-starlette's default), LF or CR. Lines starting with ':' are comments (keep-alive
 * pings). Multiple data: lines are joined with '\n', as the SSE spec requires.
 *
 * Usage:
 *   const parser = createSseParser((eventType, dataString) => { ... });
 *   parser.push(decoder.decode(value, { stream: true }));   // for every chunk
 *   parser.end();                                            // when the stream closes
 *
 * Loaded in the browser before app.js; also exported for the node-based test
 * (tests/test_sse_parser_js.py).
 */
(function (root) {
    'use strict';

    function createSseParser(onEvent) {
        let buffer = '';

        function dispatchBlock(block) {
            let eventType = 'message';
            const dataLines = [];
            for (const line of block.split('\n')) {
                if (!line || line.startsWith(':')) continue;
                const colon = line.indexOf(':');
                const field = colon === -1 ? line : line.slice(0, colon);
                let value = colon === -1 ? '' : line.slice(colon + 1);
                if (value.startsWith(' ')) value = value.slice(1);
                if (field === 'event') eventType = value;
                else if (field === 'data') dataLines.push(value);
            }
            if (dataLines.length) onEvent(eventType, dataLines.join('\n'));
        }

        function drain(atEnd) {
            // Keep a trailing CR: it may be the first half of a CRLF split across chunks.
            const keepCR = !atEnd && buffer.endsWith('\r');
            buffer = (keepCR ? buffer.slice(0, -1) : buffer).replace(/\r\n|\r/g, '\n') + (keepCR ? '\r' : '');
            let idx;
            while ((idx = buffer.indexOf('\n\n')) !== -1) {
                const block = buffer.slice(0, idx);
                buffer = buffer.slice(idx + 2);
                dispatchBlock(block);
            }
            if (atEnd) {
                if (buffer.trim()) dispatchBlock(buffer);
                buffer = '';
            }
        }

        return {
            push(text) {
                buffer += text;
                drain(false);
            },
            end(text) {
                if (text) buffer += text;
                drain(true);
            },
        };
    }

    if (typeof module !== 'undefined' && module.exports) {
        module.exports = { createSseParser };
    }
    root.createSseParser = createSseParser;
})(typeof globalThis !== 'undefined' ? globalThis : this);
