// Shared test setup: load a fixture page into jsdom and give elements layout
// boxes (jsdom has no layout engine) from their data-box="x,y,w,h" attribute.
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const here = dirname(fileURLToPath(import.meta.url));

export function loadFixture(name) {
  const html = readFileSync(join(here, 'fixtures', name), 'utf8');
  const parsed = new DOMParser().parseFromString(html, 'text/html');
  document.title = parsed.title;
  document.body.innerHTML = parsed.body.innerHTML;
}

export function installLayout() {
  const boxOf = (el) => {
    const raw = el.getAttribute && el.getAttribute('data-box');
    const [x, y, w, h] = (raw || '0,0,100,20').split(',').map(Number);
    return { left: x, top: y, x, y, width: w, height: h, right: x + w, bottom: y + h };
  };
  Element.prototype.getBoundingClientRect = function () {
    return boxOf(this);
  };
  Element.prototype.getClientRects = function () {
    return [boxOf(this)];
  };
  window.scrollBy = function ({ top }) {
    window.__scrolled = (window.__scrolled || 0) + top;
  };
}

export async function loadExtension() {
  await import('../src/snapshot.js');
  await import('../src/thread.js');
  await import('../src/actions.js');
  await import('../src/bridge.js');
  return globalThis.JarvisExt;
}
