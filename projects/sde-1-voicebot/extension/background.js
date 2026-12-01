// Jarvis Co-pilot service worker: connects to the local Jarvis bridge and runs
// one BrowserAction at a time in the active tab. Talks only to 127.0.0.1.
importScripts('src/bridge.js');

const BADGE = { on: ['on', '#10b981'], off: ['', '#000000'], setup: ['set', '#f59e0b'] };

function setStatus(state) {
  const [text, color] = BADGE[state] || BADGE.off;
  chrome.action.setBadgeText({ text });
  chrome.action.setBadgeBackgroundColor({ color });
}

async function getConfig() {
  const { port, token } = await chrome.storage.local.get(['port', 'token']);
  return { port: port ?? 8000, token };
}

async function activeTab() {
  const [tab] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
  return tab;
}

function waitForLoad(tabId, timeoutMs = 15000) {
  return new Promise((resolve) => {
    const finish = () => {
      chrome.tabs.onUpdated.removeListener(listener);
      clearTimeout(timer);
      resolve();
    };
    const listener = (id, info) => {
      if (id === tabId && info.status === 'complete') finish();
    };
    const timer = setTimeout(finish, timeoutMs);
    chrome.tabs.onUpdated.addListener(listener);
  });
}

async function toPage(tabId, action) {
  try {
    return await chrome.tabs.sendMessage(tabId, { type: 'jarvis-action', action, tabId });
  } catch {
    // chrome:// pages, the Web Store and PDF viewers cannot run content scripts.
    return { action_id: action.action_id, ok: false, error_code: 'PAGE_NOT_SCRIPTABLE', snapshot: null };
  }
}

async function onAction(action) {
  const tab = await activeTab();
  if (!tab) return { action_id: action.action_id, ok: false, error_code: 'NO_ACTIVE_TAB', snapshot: null };
  if (action.kind === 'navigate') {
    let url;
    try {
      url = new URL(action.url);
    } catch {
      url = null;
    }
    if (!url || url.protocol !== 'https:') {
      return { action_id: action.action_id, ok: false, error_code: 'INVALID_URL', snapshot: null };
    }
    await chrome.tabs.update(tab.id, { url: url.href });
    await waitForLoad(tab.id);
    return toPage(tab.id, { ...action, kind: 'read_page' }).then((r) => ({ ...r, action_id: action.action_id }));
  }
  return toPage(tab.id, action);
}

const bridge = JarvisExt.bridge.createBridge({
  WebSocketImpl: WebSocket,
  getConfig,
  onAction,
  setStatus,
  setTimer: (fn, ms) => setTimeout(fn, ms),
  log: (msg) => console.info(msg),
});

chrome.alarms.create('jarvis-keepalive', { periodInMinutes: 0.5 });
chrome.alarms.onAlarm.addListener(() => bridge.connect());
chrome.runtime.onStartup.addListener(() => bridge.connect());
chrome.runtime.onInstalled.addListener(() => bridge.connect());
chrome.storage.onChanged.addListener(() => bridge.connect());
bridge.connect();
