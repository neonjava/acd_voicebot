// The thread cursor: a glowing thread whose free end moves to each element Jarvis
// acts on, plus a thin glow border around the page while a task runs. It lives in a
// shadow root so the page's CSS cannot change it, and it never takes clicks.
(function (root) {
  const HOST_ID = 'jarvis-thread-host';

  function overlay(doc) {
    let host = doc.getElementById(HOST_ID);
    if (host) return host.shadowRoot;
    host = doc.createElement('div');
    host.id = HOST_ID;
    host.style.cssText =
      'position:fixed;inset:0;pointer-events:none;z-index:2147483647;';
    const shadow = host.attachShadow({ mode: 'open' });
    shadow.innerHTML = `
      <style>
        .glow { position:fixed; inset:0; border:2px solid rgba(167,139,250,.0);
                border-radius:6px; transition:border-color .3s, box-shadow .3s; }
        .glow.on { border-color:rgba(167,139,250,.75);
                   box-shadow: inset 0 0 18px rgba(110,231,183,.35); }
        svg { position:fixed; inset:0; width:100%; height:100%; overflow:visible; }
        path { fill:none; stroke:url(#jt); stroke-width:2.5; stroke-linecap:round;
               filter: drop-shadow(0 0 4px rgba(167,139,250,.9)); transition: d .45s ease; }
        circle { fill:#ecfeff; filter: drop-shadow(0 0 6px rgba(110,231,183,1)); }
      </style>
      <div class="glow"></div>
      <svg aria-hidden="true">
        <defs><linearGradient id="jt" x1="0" x2="1">
          <stop offset="0" stop-color="#a78bfa"/><stop offset="1" stop-color="#6ee7b7"/>
        </linearGradient></defs>
        <path class="thread" d=""></path>
        <circle class="tip" r="0" cx="0" cy="0"></circle>
      </svg>`;
    (doc.body || doc.documentElement).appendChild(host);
    return shadow;
  }

  // The thread is anchored at the bottom-right corner, where the companion sits.
  function threadPath(win, x, y) {
    const sx = Math.max(0, (win.innerWidth || 0) - 36);
    const sy = Math.max(0, (win.innerHeight || 0) - 36);
    const mx = (sx + x) / 2;
    const sag = Math.min(120, Math.abs(sx - x) / 3 + 30);
    return `M ${sx} ${sy} Q ${Math.round(mx)} ${Math.round(Math.max(sy, y) + sag)} ${Math.round(x)} ${Math.round(y)}`;
  }

  function setActive(doc, active) {
    const shadow = overlay(doc);
    shadow.querySelector('.glow').classList.toggle('on', Boolean(active));
    if (!active) {
      shadow.querySelector('.thread').setAttribute('d', '');
      shadow.querySelector('.tip').setAttribute('r', '0');
    }
  }

  function moveTo(doc, win, el) {
    const shadow = overlay(doc);
    const r = el.getBoundingClientRect();
    const x = r.left + r.width / 2;
    const y = r.top + r.height / 2;
    shadow.querySelector('.thread').setAttribute('d', threadPath(win, x, y));
    const tip = shadow.querySelector('.tip');
    tip.setAttribute('cx', String(Math.round(x)));
    tip.setAttribute('cy', String(Math.round(y)));
    tip.setAttribute('r', '5');
    return { x: Math.round(x), y: Math.round(y) };
  }

  root.JarvisExt = Object.assign(root.JarvisExt || {}, {
    thread: { setActive, moveTo, HOST_ID },
  });
})(globalThis);
