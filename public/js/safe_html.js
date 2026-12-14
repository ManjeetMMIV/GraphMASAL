/*
 * Allowlist HTML sanitizer for rendered Markdown (Phase 4 audit fix #7).
 *
 * marked.parse() passes raw HTML through, and the tutor's answers are LLM output built from
 * retrieved documents and stored memories, so the chat bubble must never receive markup that
 * can run script. sanitizeHtml() does not filter the input: it rebuilds the output from scratch.
 *
 *   - Only tags in ALLOWED_TAGS are re-emitted, with only the attributes ALLOWED_ATTRS lists for
 *     that tag (never an on* handler, never style). Attribute values are re-escaped.
 *   - href/src must be http(s), mailto (href only), or a relative/fragment URL. Before the check
 *     the value is entity-decoded (named and numeric, with or without ';') and stripped of
 *     whitespace and control characters, as browsers do; a value with an entity left undecoded is
 *     rejected. A rejected URL drops the attribute.
 *   - script, style, iframe, object, embed and similar elements are removed with their content.
 *   - HTML comments are removed. Any other tag, and any '<' that does not start a tag, is escaped
 *     and shows as text.
 *
 * Usage:  bubble.innerHTML = renderMarkdown(markdownText);   // sanitizeHtml(marked.parse(...))
 *
 * Loaded in the browser before app.js; also exported for the node-based test
 * (tests/test_safe_html_js.py).
 */
(function (root) {
    'use strict';

    const ALLOWED_TAGS = new Set([
        'p', 'br', 'hr', 'strong', 'b', 'em', 'i', 'u', 's', 'del', 'sup', 'sub', 'kbd', 'code', 'pre',
        'blockquote', 'ul', 'ol', 'li', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'a', 'img',
        'table', 'thead', 'tbody', 'tr', 'th', 'td', 'span', 'div',
    ]);
    const VOID_TAGS = new Set(['br', 'hr', 'img']);
    const ALLOWED_ATTRS = {
        a: ['href', 'title'],
        img: ['src', 'alt', 'title'],
        code: ['class'],
        pre: ['class'],
        span: ['class'],
        th: ['align'],
        td: ['align'],
        ol: ['start'],
    };
    // Removed together with everything up to their closing tag.
    const DROP_WITH_CONTENT = new Set([
        'script', 'style', 'iframe', 'object', 'embed', 'applet', 'frame', 'frameset', 'noscript',
        'template', 'svg', 'math', 'textarea', 'title', 'xmp', 'noembed', 'select',
    ]);
    const URL_SCHEMES = { href: ['http', 'https', 'mailto'], src: ['http', 'https'] };
    const NAMED_ENTITIES = {
        amp: '&', lt: '<', gt: '>', quot: '"', apos: "'", nbsp: '\u00a0', colon: ':', tab: '\t',
        newline: '\n', sol: '/', lpar: '(', rpar: ')', period: '.', comma: ',', excl: '!', num: '#',
    };

    const TAG_RE = /<(\/?)([a-zA-Z][a-zA-Z0-9-]*)((?:\s+[^\s"'>\/=]+(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'=<>`]+))?)*)\s*(\/?)>/y;
    const COMMENT_RE = /<!--[\s\S]*?-->/y;
    const ATTR_RE = /([^\s"'>\/=]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+)))?/g;

    function escapeHtml(text) {
        return String(text)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    function decodeEntities(value) {
        return value
            .replace(/&#x([0-9a-f]+);?/gi, (_, hex) => safeCodePoint(parseInt(hex, 16)))
            .replace(/&#([0-9]+);?/g, (_, dec) => safeCodePoint(parseInt(dec, 10)))
            .replace(/&([a-z]+);/gi, (m, name) => {
                const key = name.toLowerCase();
                return Object.prototype.hasOwnProperty.call(NAMED_ENTITIES, key) ? NAMED_ENTITIES[key] : m;
            });
    }

    function safeCodePoint(cp) {
        if (!Number.isFinite(cp) || cp < 0 || cp > 0x10ffff) return '\ufffd';
        return String.fromCodePoint(cp);
    }

    /* The cleaned URL, or null if it is not allowed for this attribute. */
    function cleanUrl(raw, attr) {
        const decoded = decodeEntities(raw);
        if (/&#?[a-z0-9]+;/i.test(decoded)) return null;          // an entity we could not decode
        // Browsers ignore whitespace and control characters inside a URL's scheme.
        const cleaned = decoded.replace(/[\u0000-\u0020\u007f-\u009f\u00a0\u1680\u180e\u2000-\u200f\u2028\u2029\u205f\u3000\ufeff]/g, '');
        if (!cleaned) return null;
        const scheme = /^([a-z][a-z0-9+.\-]*):/i.exec(cleaned);
        if (scheme) return URL_SCHEMES[attr].includes(scheme[1].toLowerCase()) ? cleaned : null;
        if (cleaned.startsWith('\\')) return null;                // "\\evil" is treated like "//evil"
        return cleaned;                                            // relative path, fragment or query
    }

    function cleanAttr(tag, name, value) {
        if (name === 'href' || name === 'src') return cleanUrl(value, name);
        if (name === 'class') return /^[A-Za-z0-9_\- ]{1,100}$/.test(value) ? value : null;
        if (name === 'align') return /^(left|center|right)$/i.test(value) ? value.toLowerCase() : null;
        if (name === 'start') return /^[0-9]{1,6}$/.test(value) ? value : null;
        return decodeEntities(value);                              // title, alt: plain text
    }

    function rebuildTag(tag, closing, attrText) {
        if (closing) return VOID_TAGS.has(tag) ? '' : `</${tag}>`;
        const allowed = ALLOWED_ATTRS[tag] || [];
        const parts = [];
        const seen = new Set();
        ATTR_RE.lastIndex = 0;
        let m;
        while ((m = ATTR_RE.exec(attrText)) !== null) {
            const name = m[1].toLowerCase();
            if (!allowed.includes(name) || seen.has(name)) continue;
            const value = m[2] !== undefined ? m[2] : m[3] !== undefined ? m[3] : m[4] !== undefined ? m[4] : '';
            const cleaned = cleanAttr(tag, name, value);
            if (cleaned === null) continue;
            seen.add(name);
            parts.push(` ${name}="${escapeHtml(cleaned)}"`);
        }
        if (tag === 'a') parts.push(' rel="noopener noreferrer"');
        return `<${tag}${parts.join('')}>`;
    }

    function sanitizeHtml(html) {
        const input = html == null ? '' : String(html);
        let out = '';
        let i = 0;
        while (i < input.length) {
            const lt = input.indexOf('<', i);
            if (lt === -1) {
                out += input.slice(i);
                break;
            }
            out += input.slice(i, lt);
            i = lt;

            COMMENT_RE.lastIndex = i;
            const comment = COMMENT_RE.exec(input);
            if (comment) {
                i = COMMENT_RE.lastIndex;
                continue;
            }

            TAG_RE.lastIndex = i;
            const tagMatch = TAG_RE.exec(input);
            if (!tagMatch) {
                out += '&lt;';
                i += 1;
                continue;
            }
            const end = TAG_RE.lastIndex;
            const closing = tagMatch[1] === '/';
            const tag = tagMatch[2].toLowerCase();

            if (DROP_WITH_CONTENT.has(tag)) {
                if (closing) {
                    i = end;
                } else {
                    const closeRe = new RegExp(`</${tag}\\s*>`, 'ig');
                    closeRe.lastIndex = end;
                    const close = closeRe.exec(input);
                    i = close ? closeRe.lastIndex : input.length;
                }
                continue;
            }
            out += ALLOWED_TAGS.has(tag) ? rebuildTag(tag, closing, tagMatch[3] || '') : escapeHtml(tagMatch[0]);
            i = end;
        }
        return out;
    }

    function renderMarkdown(markdown, markedLib) {
        const lib = markedLib || root.marked;
        return sanitizeHtml(lib.parse(markdown == null ? '' : String(markdown)));
    }

    const api = { sanitizeHtml, renderMarkdown };
    if (typeof module !== 'undefined' && module.exports) {
        module.exports = api;
    }
    root.sanitizeHtml = sanitizeHtml;
    root.renderMarkdown = renderMarkdown;
})(typeof globalThis !== 'undefined' ? globalThis : this);
