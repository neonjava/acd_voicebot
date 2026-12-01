// Performs one BrowserAction inside the page and returns a BrowserActionResult
// (contracts.md). navigate is done by the background worker (it changes the page).
// Never types into a sensitive field (password, card, one-time code): the user
// types those themselves.
(function (root) {
  const ALLOWED_KEYS = new Set([
    'Enter', 'Tab', 'Escape', 'Backspace', 'ArrowUp', 'ArrowDown', 'ArrowLeft',
    'ArrowRight', 'PageUp', 'PageDown', 'Home', 'End', 'Space',
  ]);

  function result(action, ok, errorCode, snapshot) {
    return { action_id: action.action_id, ok, error_code: ok ? null : errorCode, snapshot };
  }

  function setNativeValue(el, value) {
    const proto = Object.getPrototypeOf(el);
    const desc = Object.getOwnPropertyDescriptor(proto, 'value');
    if (desc && desc.set) desc.set.call(el, value);
    else el.value = value;
  }

  function typeInto(el, text, win) {
    el.focus();
    if (el.isContentEditable) {
      el.textContent = text;
    } else {
      setNativeValue(el, text);
    }
    el.dispatchEvent(new win.Event('input', { bubbles: true }));
    el.dispatchEvent(new win.Event('change', { bubbles: true }));
  }

  function pressKey(target, key, win) {
    const name = key === 'Space' ? ' ' : key;
    const opts = { key: name, code: key, bubbles: true, cancelable: true };
    const down = new win.KeyboardEvent('keydown', opts);
    const notPrevented = target.dispatchEvent(down);
    target.dispatchEvent(new win.KeyboardEvent('keyup', opts));
    if (notPrevented && key === 'Enter' && target.form) {
      if (typeof target.form.requestSubmit === 'function') target.form.requestSubmit();
      else target.form.submit();
    }
  }

  // Scroll an element that is outside the viewport into view before acting on it,
  // so the thread never points off-screen and clicks land on what the user sees.
  function bringIntoView(el, win) {
    const r = el.getBoundingClientRect();
    const inView = r.top >= 0 && r.left >= 0 &&
      r.bottom <= (win.innerHeight || 0) && r.right <= (win.innerWidth || 0);
    if (!inView && typeof el.scrollIntoView === 'function') {
      el.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
    }
  }

  function perform(action, doc, win, tabId) {
    const ext = root.JarvisExt;
    const snap = () => ext.snapshot.buildSnapshot(doc, win, tabId);
    if (!action || typeof action !== 'object' || typeof action.action_id !== 'string') {
      return { action_id: 'invalid', ok: false, error_code: 'INVALID_ACTION', snapshot: null };
    }
    ext.thread.setActive(doc, true);
    const needsTarget = ['click', 'type'].includes(action.kind) ||
      (action.kind === 'press_key' && action.ref);
    let el = null;
    if (needsTarget) {
      el = ext.snapshot.findByRef(doc, action.ref);
      if (!el) return result(action, false, 'ELEMENT_NOT_FOUND', snap());
      bringIntoView(el, win);
      ext.thread.moveTo(doc, win, el);
    }
    switch (action.kind) {
      case 'read_page':
      case 'wait':
        return result(action, true, null, snap());
      case 'click':
        el.click();
        return result(action, true, null, snap());
      case 'type': {
        if (typeof action.text !== 'string') return result(action, false, 'INVALID_ACTION', snap());
        if (ext.snapshot.isSensitive(el)) return result(action, false, 'SENSITIVE_FIELD', snap());
        const editable = el.matches('input, textarea') || el.isContentEditable ||
          el.getAttribute('contenteditable') === 'true';
        if (!editable || el.disabled || el.readOnly) return result(action, false, 'NOT_EDITABLE', snap());
        typeInto(el, action.text, win);
        return result(action, true, null, snap());
      }
      case 'press_key': {
        if (!ALLOWED_KEYS.has(action.key)) return result(action, false, 'KEY_NOT_ALLOWED', snap());
        pressKey(el || doc.activeElement || doc.body, action.key, win);
        return result(action, true, null, snap());
      }
      case 'scroll': {
        const dy = Number(action.scroll_y);
        if (!Number.isInteger(dy) || Math.abs(dy) > 5000) return result(action, false, 'INVALID_ACTION', snap());
        win.scrollBy({ top: dy, behavior: 'instant' });
        return result(action, true, null, snap());
      }
      default:
        return result(action, false, 'UNSUPPORTED_ACTION', snap());
    }
  }

  root.JarvisExt = Object.assign(root.JarvisExt || {}, {
    actions: { perform, ALLOWED_KEYS },
  });
})(globalThis);
