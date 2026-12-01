// The connection to the local Jarvis backend (W5 bridge, contracts.md):
// ws://127.0.0.1:<port>/api/bridge, first message {"type":"hello","token",...}.
// It connects only to 127.0.0.1, sends the token only in hello, never logs it,
// and reconnects with exponential backoff. Dependencies are injected for tests.
(function (root) {
  const VERSION = '1.0.0';
  const BACKOFF_MS = [1000, 2000, 4000, 8000, 16000, 30000];

  function bridgeUrl(port) {
    const p = Number(port);
    if (!Number.isInteger(p) || p < 1 || p > 65535) return null;
    return `ws://127.0.0.1:${p}/api/bridge`;
  }

  function createBridge({ WebSocketImpl, getConfig, onAction, setStatus, setTimer, log }) {
    let ws = null;
    let attempt = 0;
    let stopped = false;
    let timer = null;
    const say = (msg) => log && log(`[jarvis] ${msg}`); // never pass the token here

    function scheduleReconnect() {
      if (stopped || timer) return;
      const wait = BACKOFF_MS[Math.min(attempt, BACKOFF_MS.length - 1)];
      attempt += 1;
      timer = setTimer(() => {
        timer = null;
        connect();
      }, wait);
    }

    async function connect() {
      if (stopped || ws) return;
      const cfg = (await getConfig()) || {};
      const url = bridgeUrl(cfg.port);
      if (!url || typeof cfg.token !== 'string' || !cfg.token) {
        setStatus('setup');
        say('not configured: set the port and token in the extension options');
        return;
      }
      let socket;
      try {
        socket = new WebSocketImpl(url);
      } catch {
        scheduleReconnect();
        return;
      }
      ws = socket;
      socket.onopen = () => {
        socket.send(JSON.stringify({ type: 'hello', token: cfg.token, version: VERSION }));
        attempt = 0;
        setStatus('on');
        say('connected');
      };
      socket.onmessage = async (event) => {
        let msg;
        try {
          msg = JSON.parse(event.data);
        } catch {
          return;
        }
        if (!msg || msg.type !== 'action' || !msg.action) return;
        const result = await onAction(msg.action);
        if (ws === socket && socket.readyState === 1) {
          socket.send(JSON.stringify({ type: 'result', result }));
        }
      };
      socket.onclose = () => {
        if (ws === socket) ws = null;
        setStatus('off');
        scheduleReconnect();
      };
      socket.onerror = () => {};
    }

    function stop() {
      stopped = true;
      if (ws && ws.readyState === 1) ws.send(JSON.stringify({ type: 'bye' }));
      if (ws) ws.close();
      ws = null;
    }

    return { connect, stop, get attempt() { return attempt; } };
  }

  root.JarvisExt = Object.assign(root.JarvisExt || {}, {
    bridge: { createBridge, bridgeUrl, BACKOFF_MS, VERSION },
  });
})(globalThis);
