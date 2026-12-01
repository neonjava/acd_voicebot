// Builds a PageSnapshot (contracts.md, app/contracts/browser.py) of the current tab:
// visible text plus the interactive elements, each with a unique ref.
// Page content is untrusted data; this file only reads it.
(function (root) {
  const MAX_ELEMENTS = 300;
  const MAX_TEXT = 20000;
  const MAX_NAME = 200;
  const MAX_TITLE = 300;
  const REF_ATTR = 'data-jarvis-ref';
  const INTERACTIVE = [
    'a[href]',
    'button',
    'input:not([type=hidden])',
    'textarea',
    'select',
    'summary',
    '[contenteditable=""]',
    '[contenteditable=true]',
    '[role=button]',
    '[role=link]',
    '[role=tab]',
    '[role=menuitem]',
    '[role=option]',
    '[role=checkbox]',
    '[role=searchbox]',
    '[role=textbox]',
  ].join(',');
  // Fields whose content must never be typed by the agent (password, card, one-time code).
  const SENSITIVE_AUTOCOMPLETE = /^(cc-|one-time-code|current-password|new-password)/i;
  const SENSITIVE_HINT = /pass(word|code)?|pwd|card|cvv|cvc|otp|one.?time|pin\b|ssn|security.?code/i;

  function clip(text, max) {
    const t = String(text || '').replace(/\s+/g, ' ').trim();
    return t.length > max ? t.slice(0, max) : t;
  }

  function isVisible(el, win) {
    if (el.hidden || el.closest('[hidden],[aria-hidden=true]')) return false;
    const style = win.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden') return false;
    if (el.getClientRects().length === 0) return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  }

  function roleOf(el) {
    const aria = el.getAttribute('role');
    if (aria) return clip(aria, 40);
    const tag = el.tagName.toLowerCase();
    if (tag === 'a') return 'link';
    if (tag === 'input') {
      const type = (el.getAttribute('type') || 'text').toLowerCase();
      if (['button', 'submit', 'reset'].includes(type)) return 'button';
      if (['checkbox', 'radio'].includes(type)) return type;
      return 'textbox';
    }
    if (tag === 'textarea' || el.isContentEditable || el.getAttribute('contenteditable') !== null)
      return 'textbox';
    if (tag === 'select') return 'combobox';
    return tag;
  }

  function nameOf(el, doc) {
    const label =
      el.getAttribute('aria-label') ||
      (el.getAttribute('aria-labelledby') &&
        el
          .getAttribute('aria-labelledby')
          .split(/\s+/)
          .map((id) => doc.getElementById(id)?.textContent || '')
          .join(' ')) ||
      (el.labels && el.labels.length ? el.labels[0].textContent : '') ||
      (el.tagName === 'INPUT' && ['button', 'submit', 'reset'].includes(el.type) ? el.value : '') ||
      (el.tagName === 'SELECT' ? el.selectedOptions?.[0]?.textContent || '' : el.textContent) ||
      el.getAttribute('placeholder') ||
      el.getAttribute('alt') ||
      el.getAttribute('title') ||
      el.getAttribute('name') ||
      '';
    return clip(label, MAX_NAME);
  }

  function isEditable(el) {
    const tag = el.tagName.toLowerCase();
    if (tag === 'textarea' || tag === 'select') return !el.disabled;
    if (tag === 'input') {
      const type = (el.getAttribute('type') || 'text').toLowerCase();
      return !['button', 'submit', 'reset', 'checkbox', 'radio', 'file', 'image'].includes(type) && !el.disabled;
    }
    const role = el.getAttribute('role');
    return el.isContentEditable || el.getAttribute('contenteditable') === 'true' ||
      el.getAttribute('contenteditable') === '' || role === 'textbox' || role === 'searchbox';
  }

  function isSensitive(el) {
    if (el.tagName !== 'INPUT' && el.tagName !== 'TEXTAREA') return false;
    if ((el.getAttribute('type') || '').toLowerCase() === 'password') return true;
    if (SENSITIVE_AUTOCOMPLETE.test(el.getAttribute('autocomplete') || '')) return true;
    const hints = [el.name, el.id, el.getAttribute('aria-label'), el.getAttribute('placeholder')]
      .filter(Boolean)
      .join(' ');
    return SENSITIVE_HINT.test(hints);
  }

  // A link's absolute URL (so Jarvis can tell videos, results and pages apart), else null.
  function hrefOf(el) {
    if (el.tagName !== 'A') return null;
    const href = String(el.href || '');
    return /^https?:/i.test(href) ? href.slice(0, 2048) : null;
  }

  function inView(el, win) {
    const r = el.getBoundingClientRect();
    return r.bottom > 0 && r.right > 0 && r.top < (win.innerHeight || 0) && r.left < (win.innerWidth || 0);
  }

  function box(el) {
    const r = el.getBoundingClientRect();
    const n = (v) => Math.max(0, Math.round(v || 0));
    return { x: n(r.left), y: n(r.top), width: n(r.width), height: n(r.height) };
  }

  function buildSnapshot(doc, win, tabId) {
    doc.querySelectorAll(`[${REF_ATTR}]`).forEach((el) => el.removeAttribute(REF_ATTR));
    const elements = [];
    let next = 1;
    for (const el of doc.querySelectorAll(INTERACTIVE)) {
      if (elements.length >= MAX_ELEMENTS) break;
      if (!isVisible(el, win)) continue;
      const ref = `e${next++}`;
      el.setAttribute(REF_ATTR, ref);
      elements.push({
        ref,
        role: roleOf(el),
        name: nameOf(el, doc),
        ...box(el),
        editable: isEditable(el),
        sensitive: isSensitive(el),
        href: hrefOf(el),
        in_view: inView(el, win),
      });
    }
    const text = clip(doc.body ? doc.body.innerText ?? doc.body.textContent : '', MAX_TEXT);
    return {
      tab_id: Math.max(0, Number(tabId) || 0),
      url: String(win.location.href).slice(0, 2048),
      title: clip(doc.title, MAX_TITLE),
      text,
      elements,
      viewport_width: Math.max(1, win.innerWidth || 1),
      viewport_height: Math.max(1, win.innerHeight || 1),
      captured_at: new Date().toISOString(),
    };
  }

  function findByRef(doc, ref) {
    if (typeof ref !== 'string' || !/^[A-Za-z0-9_-]{1,32}$/.test(ref)) return null;
    return doc.querySelector(`[${REF_ATTR}="${ref}"]`);
  }

  const api = { buildSnapshot, findByRef, isSensitive, MAX_ELEMENTS, MAX_TEXT };
  root.JarvisExt = Object.assign(root.JarvisExt || {}, { snapshot: api });
})(globalThis);
