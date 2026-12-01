/**
 * Electron Main Process for the Notch Desktop Copilot.
 *
 * Rules:
 * - Frameless, transparent, always-on-top window centred at top of primary display.
 * - Collapsed: ~200×36 px pill. Expanded: at most 480×360 px.
 * - Multi-monitor origin support (display.x, display.y).
 * - Never fullscreen, no taskbar entry, non-resizable by user.
 * - On Linux, launch under XWayland (--ozone-platform=x11).
 * - Spawns the backend sidecar (sidecar.cjs) with a random VOICEBOT_LAUNCH_TOKEN on
 *   the port from VOICEBOT_PORT (config.cjs) and waits for its VOICEBOT_READY line.
 * - The renderer always calls the backend same-origin: the Vite proxy in dev, the
 *   app:// protocol (appProtocol.cjs) in production.
 * - Sandboxed renderer, context isolation on, node integration off, navigation and
 *   new windows blocked, token only handed to the app's own pages.
 */

let electron = {};
try {
  electron = require('electron');
} catch {
  // Allows testing main.cjs pure functions in Node/Vitest without GUI binary
}
const { app, BrowserWindow, ipcMain, screen, protocol, net } = electron;
const fs = require('node:fs');
const path = require('node:path');
const { pathToFileURL } = require('node:url');
const { getCompanionBounds, getNotchBounds } = require('./bounds.cjs');
const { generateLaunchToken } = require('./token.cjs');
const { startBackendSidecar } = require('./sidecar.cjs');
const { resolveBackendPort, backendOrigin, devServerUrl } = require('./config.cjs');
const {
  APP_SCHEME,
  APP_ORIGIN,
  CONTENT_SECURITY_POLICY,
  isAllowedAppUrl,
  resolveAppRequest,
  buildWebPreferences,
} = require('./appProtocol.cjs');

// On Linux, launch under XWayland so always-on-top and positioning work on GNOME Wayland
if (app && process.platform === 'linux') {
  // Electron's X11 path can't create windows on GNOME 50 + this hybrid GPU, so use
  // native Wayland (GNOME then picks the position; drag the knot to move it, and
  // Alt+Space > "Always on Top" pins it). JARVIS_OZONE=x11 forces the old path.
  app.commandLine.appendSwitch(
    'ozone-platform',
    process.env.JARVIS_OZONE || (process.env.WAYLAND_DISPLAY ? 'wayland' : 'x11')
  );
  // Hybrid Intel+NVIDIA laptops crash Electron's GPU process under XWayland; the
  // companion is tiny, so software rendering is fine.
  if (process.env.JARVIS_GPU === '0') app.disableHardwareAcceleration();
}

if (protocol && typeof protocol.registerSchemesAsPrivileged === 'function') {
  protocol.registerSchemesAsPrivileged([
    {
      scheme: APP_SCHEME,
      privileges: { standard: true, secure: true, supportFetchAPI: true, corsEnabled: true },
    },
  ]);
}

// Per-launch token: kept in this process and passed to the sidecar explicitly.
const launchToken = process.env.JARVIS_TOKEN || generateLaunchToken();
const backendPort = resolveBackendPort(process.env);
const backendUrl = backendOrigin(backendPort);
const distDir = path.join(__dirname, '../dist');
const devUrl = process.env.VITE_DEV_SERVER_URL || devServerUrl();
const allowedOrigins = [devUrl, APP_ORIGIN];

let mainWindow = null;
let sidecarHandle = null;
let isExpanded = false;
let isBackendReadyState = false;

function startBackend(options = {}) {
  const backendDir = options.backendDir || path.resolve(__dirname, '../../backend');
  const spawnFn = options.spawnFn;

  // JARVIS_BACKEND_LOG (set by jarvis.ps1): keep the backend's output in a file as well.
  const backendLog = process.env.JARVIS_BACKEND_LOG
    ? fs.createWriteStream(process.env.JARVIS_BACKEND_LOG, { flags: 'a' })
    : null;
  sidecarHandle = startBackendSidecar({
    backendDir,
    token: launchToken,
    port: backendPort,
    spawnFn,
    onReady: () => {
      isBackendReadyState = true;
      if (mainWindow && !mainWindow.isDestroyed()) {
        mainWindow.webContents.send('voicebot:ready');
      }
      options.onReady?.();
    },
    onLog: (line) => {
      process.stdout.write(`[backend] ${line}`);
      backendLog?.write(line);
      options.onLog?.(line);
    },
    onError: (err) => {
      console.error('[sidecar error]', err.message);
      options.onError?.(err);
    },
  });

  return sidecarHandle;
}

/** Serve the built renderer on app://notch and forward app://notch/api/* to the sidecar. */
async function handleAppProtocol(request) {
  const decision = resolveAppRequest(request.url, distDir, backendUrl);
  if (decision.kind === 'proxy') {
    const method = request.method || 'GET';
    const body = method === 'GET' || method === 'HEAD' ? undefined : await request.arrayBuffer();
    try {
      return await net.fetch(decision.target, { method, headers: request.headers, body });
    } catch {
      return new Response(
        JSON.stringify({
          code: 'BACKEND_UNREACHABLE',
          message_safe_for_user: 'The local backend is not reachable.',
          retryable: true,
          correlation_id: 'corr-electron-proxy',
          details_redacted: {},
        }),
        { status: 502, headers: { 'Content-Type': 'application/json' } }
      );
    }
  }
  if (decision.kind === 'file') {
    try {
      const fileResponse = await net.fetch(pathToFileURL(decision.filePath).toString());
      const headers = new Headers(fileResponse.headers);
      headers.set('Content-Security-Policy', CONTENT_SECURITY_POLICY);
      return new Response(fileResponse.body, { status: fileResponse.status, headers });
    } catch {
      return new Response('Not found', { status: 404 });
    }
  }
  return new Response('Forbidden', { status: 403 });
}

function lockDownWindow(win) {
  win.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  win.webContents.on('will-navigate', (event, url) => {
    if (!isAllowedAppUrl(url, allowedOrigins)) {
      event.preventDefault();
    }
  });
  win.webContents.on('will-redirect', (event, url) => {
    if (!isAllowedAppUrl(url, allowedOrigins)) {
      event.preventDefault();
    }
  });
}

function isTrustedSender(event) {
  const url = event && event.senderFrame ? event.senderFrame.url : '';
  return isAllowedAppUrl(url, allowedOrigins);
}

function createWindow() {
  const primaryDisplay = screen.getPrimaryDisplay();
  const targetArea = primaryDisplay.workArea || primaryDisplay.bounds;
  const bounds = getCompanionBounds(targetArea, false);

  mainWindow = new BrowserWindow({
    x: bounds.x,
    y: bounds.y,
    width: bounds.width,
    height: bounds.height,
    frame: false,
    transparent: true,
    alwaysOnTop: true,
    resizable: false,
    maximizable: false,
    fullscreenable: false,
    skipTaskbar: true,
    hasShadow: false,
    webPreferences: buildWebPreferences(path.join(__dirname, 'preload.cjs')),
  });
  lockDownWindow(mainWindow);
  // Keep Jarvis's own panel out of screen captures, so the screen agent never reads its chat
  // (e.g. the user's request bubble) as part of the screen. Windows only; it shows as black there.
  if (process.platform === 'win32') mainWindow.setContentProtection(true);
  mainWindow.webContents.on('did-fail-load', (_e, code, desc, url) => console.log('[jarvis] load failed', code, desc, url));
  mainWindow.webContents.on('console-message', (_e, level, message) => { if (level >= 2) console.log('[renderer]', message); });

  mainWindow.on('closed', () => {
    mainWindow = null;
  });

  const appUrl = `${APP_ORIGIN}/index.html`;
  if (process.env.NODE_ENV === 'production') {
    mainWindow.loadURL(appUrl);
  } else {
    mainWindow.loadURL(devUrl).catch(() => {
      if (mainWindow && !mainWindow.isDestroyed()) {
        mainWindow.loadURL(appUrl);
      }
    });
  }

  // If backend was already ready before window finished loading, notify renderer
  mainWindow.webContents.on('did-finish-load', () => {
    if (isBackendReadyState && mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.webContents.send('voicebot:ready');
    }
  });

  return mainWindow;
}

// ------------------------------------------------------------------ worm overlay
// A transparent, click-through, full-screen window where Jarvis's worm crawls to
// whatever the screen agent is about to click or type into. Shown only while a
// screen task runs; state is polled from the backend (/api/live/worm).
let wormWindow = null;
let wormVisible = false;
let wormLastActive = 0;

// The display the agent works on: the backend reports its monitor in physical pixels ("screen").
let wormScreen = null;
function wormDisplay() {
  if (wormScreen && process.platform === 'win32' && screen.screenToDipPoint) {
    const dip = screen.screenToDipPoint({ x: wormScreen[0] + 1, y: wormScreen[1] + 1 });
    return screen.getDisplayNearestPoint(dip);
  }
  return screen.getPrimaryDisplay();
}

function ensureWormWindow() {
  if (wormWindow && !wormWindow.isDestroyed()) return wormWindow;
  const b = wormDisplay().bounds;
  wormWindow = new BrowserWindow({
    x: b.x, y: b.y, width: b.width, height: b.height,
    frame: false, transparent: true, focusable: false, alwaysOnTop: true,
    skipTaskbar: true, hasShadow: false, resizable: false, show: false,
    // Windows: explicit bounds instead of fullscreen, which would steal focus and hide the taskbar.
    fullscreen: process.platform !== 'win32', backgroundColor: '#00000000',
    webPreferences: buildWebPreferences(path.join(__dirname, 'worm-preload.cjs')),
  });
  wormWindow.setIgnoreMouseEvents(true);
  if (process.platform === 'win32') {
    wormWindow.setAlwaysOnTop(true, 'screen-saver');
    // Keep the worm out of screenshots (WDA_EXCLUDEFROMCAPTURE) so the vision model never sees it.
    wormWindow.setContentProtection(true);
  }
  lockDownWindow(wormWindow);
  wormWindow.loadURL(`${APP_ORIGIN}/worm.html`);
  wormWindow.on('closed', () => { wormWindow = null; wormVisible = false; });
  return wormWindow;
}

async function pollWorm() {
  if (!isBackendReadyState) return;
  let state;
  try {
    const res = await fetch(`${backendUrl}/api/live/worm`, { headers: { Authorization: `Bearer ${launchToken}` } });
    if (!res.ok) return;
    state = await res.json();
  } catch {
    return;
  }
  const now = Date.now();
  if (state.active) wormLastActive = now;
  if (JSON.stringify(state.screen || null) !== JSON.stringify(wormScreen)) {
    wormScreen = state.screen || null;  // moved to another monitor: rebuild the overlay there
    if (wormWindow && !wormWindow.isDestroyed()) wormWindow.destroy();
    wormWindow = null;
    wormVisible = false;
  }
  const win = state.active || wormVisible ? ensureWormWindow() : null;
  if (state.active && !wormVisible) {
    win.showInactive();
    win.setIgnoreMouseEvents(true);
    wormVisible = true;
  }
  if (win && !win.isDestroyed()) {
    // The backend works in physical pixels; Electron windows in DIPs (differs at 125%/150% scaling).
    const scale = wormDisplay().scaleFactor || 1;
    win.webContents.send('worm:state', { ...state, x: state.x / scale, y: state.y / scale });
  }
  if (!state.active && wormVisible && now - wormLastActive > 1500) {
    win.hide();
    wormVisible = false;
  }
}

// Register IPC handlers
if (ipcMain) {
  ipcMain.on('voicebot:get-token-sync', (event) => {
    event.returnValue = isTrustedSender(event) ? launchToken : '';
  });

  ipcMain.on('voicebot:is-ready-sync', (event) => {
    event.returnValue = isBackendReadyState;
  });

  ipcMain.handle('voicebot:set-expanded', (event, expanded) => {
    if (!isTrustedSender(event)) return;
    isExpanded = Boolean(expanded);
    if (!mainWindow || mainWindow.isDestroyed()) return;
    const currentDisplay = screen.getPrimaryDisplay();
    const targetArea = currentDisplay.workArea || currentDisplay.bounds;
    const newBounds = getCompanionBounds(targetArea, isExpanded);
    mainWindow.setBounds(newBounds, true);
  });
}

function cleanupBackend() {
  if (sidecarHandle) {
    sidecarHandle.stop();
    sidecarHandle = null;
  }
}

if (app) {
  app.whenReady().then(() => {
    protocol.handle(APP_SCHEME, handleAppProtocol);
    if (process.env.START_SIDECAR !== 'false') {
      startBackend();
    }
    createWindow();
    if (process.env.JARVIS_LIVE === '1') setInterval(pollWorm, 60);

    app.on('activate', () => {
      if (BrowserWindow.getAllWindows().length === 0) {
        createWindow();
      }
    });
  });

  app.on('before-quit', cleanupBackend);
  app.on('will-quit', cleanupBackend);
  app.on('window-all-closed', () => {
    cleanupBackend();
    if (process.platform !== 'darwin') {
      app.quit();
    }
  });
}

module.exports = {
  startBackend,
  createWindow,
  cleanupBackend,
  launchToken,
  backendPort,
  allowedOrigins,
  isBackendReady: () => isBackendReadyState,
};
