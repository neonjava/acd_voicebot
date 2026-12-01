// Jarvis's thread: the knot's own white line, unrolled. It stays tied to the knot in the corner and
// only its free end travels to where Jarvis acts on screen, then rolls back in. No separate creature.
// State comes from Electron main (polled from the backend): {seq, active, kind, x, y, text}.
(() => {
  const cv = document.getElementById('c');
  const ctx = cv.getContext('2d');
  let W = 0, H = 0;
  const dpr = window.devicePixelRatio || 1;
  function resize() {
    W = innerWidth; H = innerHeight;
    cv.width = W * dpr; cv.height = H * dpr;
    cv.style.width = W + 'px'; cv.style.height = H + 'px';
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }
  addEventListener('resize', resize); resize();

  const LINE = '#f7f6ff';            // the knot's line colour
  const GLOW = 'rgba(252,217,119,';  // the knot's "working" accent
  const anchor = () => ({ x: W - 36, y: H - 36 }); // where the knot sits
  const tip = { ...anchor() };       // the free end of the thread
  const bend = { ...anchor() };      // lagging control point: gives the line a soft, rope-like curve
  let vel = { x: 0, y: 0 };
  let target = anchor();
  let alpha = 0, wantVisible = false;
  let kind = 'idle', text = '', typeStart = 0, lastSeq = -1;
  const ripples = [];
  const t0 = performance.now();

  function apply(s) {
    if (!s || s.seq === lastSeq) return;
    lastSeq = s.seq;
    wantVisible = !!s.active;
    if (s.kind === 'start') { Object.assign(tip, anchor()); Object.assign(bend, anchor()); vel = { x: 0, y: 0 }; }
    target = s.kind === 'home' || s.x == null ? anchor() : { x: s.x, y: s.y };
    if (s.kind === 'click') ripples.push({ x: s.x, y: s.y, r: 3, a: 1 });
    if (s.kind === 'type' || s.kind === 'open') { text = s.text || ''; typeStart = performance.now(); }
    else if (s.kind !== 'click') text = '';
    kind = s.kind;
  }
  if (window.worm) window.worm.onState(apply);

  function step(now) {
    const t = (now - t0) / 1000;
    // the free end eases towards the target
    const dx = target.x - tip.x, dy = target.y - tip.y;
    const dist = Math.hypot(dx, dy);
    const sp = Math.min(30, dist * 0.14);
    const ux = dist > 0.01 ? dx / dist : 0, uy = dist > 0.01 ? dy / dist : 0;
    vel.x += (ux * sp - vel.x) * 0.22;
    vel.y += (uy * sp - vel.y) * 0.22;
    tip.x += vel.x; tip.y += vel.y;
    if (dist < 3 && kind === 'type') { tip.x += Math.sin(t * 18) * 0.4; tip.y += Math.cos(t * 14) * 0.4; }
    // the curve's control point trails behind, so the thread sweeps out of the knot like a line paying out
    const a = anchor();
    const mid = { x: (a.x + tip.x) / 2, y: (a.y + tip.y) / 2 };
    const sag = Math.min(80, Math.hypot(tip.x - a.x, tip.y - a.y) * 0.18);
    const want = { x: mid.x + sag * 0.6, y: mid.y + sag };
    bend.x += (want.x - bend.x) * 0.06;
    bend.y += (want.y - bend.y) * 0.06;
    alpha += ((wantVisible ? 1 : 0) - alpha) * 0.08;
    draw(now, t);
    requestAnimationFrame(step);
  }

  function draw(now, t) {
    ctx.clearRect(0, 0, W, H);
    if (alpha < 0.01) return;
    ctx.globalAlpha = alpha;
    for (const r of ripples) {
      r.r += 2; r.a *= 0.92;
      ctx.beginPath(); ctx.arc(r.x, r.y, r.r, 0, Math.PI * 2);
      ctx.strokeStyle = `${GLOW}${r.a})`; ctx.lineWidth = 2; ctx.stroke();
    }
    while (ripples.length && ripples[0].a < 0.03) ripples.shift();

    // one continuous thread from the knot to the free end, with a faint travelling wave
    const a = anchor();
    const len = Math.hypot(tip.x - a.x, tip.y - a.y);
    if (len > 2) {
      const steps = Math.max(8, Math.round(len / 6));
      ctx.beginPath();
      for (let i = 0; i <= steps; i++) {
        const u = i / steps, v = 1 - u;
        let x = v * v * a.x + 2 * v * u * bend.x + u * u * tip.x;
        let y = v * v * a.y + 2 * v * u * bend.y + u * u * tip.y;
        // derivative -> normal, for a small wave that fades at both ends
        const tx = 2 * v * (bend.x - a.x) + 2 * u * (tip.x - bend.x);
        const ty = 2 * v * (bend.y - a.y) + 2 * u * (tip.y - bend.y);
        const tl = Math.hypot(tx, ty) || 1;
        const w = Math.sin(u * Math.PI) * Math.sin(t * 5 - u * 9) * 2.2;
        x += (-ty / tl) * w; y += (tx / tl) * w;
        if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
      }
      ctx.lineCap = 'round'; ctx.lineJoin = 'round';
      ctx.strokeStyle = LINE; ctx.lineWidth = 3.4;
      ctx.shadowColor = `${GLOW}0.9)`; ctx.shadowBlur = 10;
      ctx.stroke();
      ctx.shadowBlur = 0;
    }

    // what it's typing / opening, written out beside the free end
    if (text) {
      const shown = text.slice(0, Math.min(text.length, Math.floor((now - typeStart) / 12)));
      const label = (kind === 'open' ? 'opening ' : '') + shown.replace(/\n/g, ' ⏎') + (Math.floor(now / 400) % 2 ? '▍' : ' ');
      ctx.font = '600 15px ui-monospace, "JetBrains Mono", monospace';
      const tw = ctx.measureText(label).width;
      let bx = tip.x + 14, by = tip.y - 32;
      if (bx + tw + 20 > W) bx = tip.x - tw - 34;
      if (by < 8) by = tip.y + 16;
      ctx.fillStyle = 'rgba(16,16,24,0.88)';
      ctx.strokeStyle = `${GLOW}0.7)`; ctx.lineWidth = 1;
      ctx.beginPath(); ctx.roundRect(bx, by, tw + 20, 26, 8); ctx.fill(); ctx.stroke();
      ctx.fillStyle = LINE; ctx.fillText(label, bx + 10, by + 18);
    }
    ctx.globalAlpha = 1;
  }
  requestAnimationFrame(step);
})();
