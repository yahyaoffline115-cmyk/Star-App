import { useEffect, useRef, useState } from 'react';
import { usePrefersReducedMotion } from '../motion';
import { money, risk as riskText } from '../format';

const WINDOW_MS = 60_000;
const TICKS = [0, 1, 10, 50, 100];
// Most payments score near zero, so a power scale spreads the low end out.
const scale = (r) => Math.pow(Math.min(100, Math.max(0, r)) / 100, 0.4);
const PAD = { left: 40, right: 14, top: 14, bottom: 28 };

// One pre-drawn glowing dot per color. Stamping images is far cheaper than canvas shadows.
function makeSprite(core, glow) {
  const size = 48;
  const c = document.createElement('canvas');
  c.width = c.height = size;
  const g = c.getContext('2d');
  const grad = g.createRadialGradient(size / 2, size / 2, 0, size / 2, size / 2, size / 2);
  grad.addColorStop(0, glow.replace('A', '0.85'));
  grad.addColorStop(0.35, glow.replace('A', '0.35'));
  grad.addColorStop(1, glow.replace('A', '0'));
  g.fillStyle = grad;
  g.fillRect(0, 0, size, size);
  g.fillStyle = core;
  g.beginPath();
  g.arc(size / 2, size / 2, size * 0.12, 0, Math.PI * 2);
  g.fill();
  return c;
}

/**
 * The live risk stream. It draws every frame from a ref, so new payments glide in from
 * the right instead of the whole chart jumping when React updates.
 */
export default function RiskStream({ points, threshold, selectedId, lookup, onPick }) {
  const canvasRef = useRef(null);
  const state = useRef({ threshold, selectedId, shown: threshold, hover: null });
  const [tip, setTip] = useState(null);
  const reduced = usePrefersReducedMotion();
  state.current.threshold = threshold;
  state.current.selectedId = selectedId;

  useEffect(() => {
    const canvas = canvasRef.current;
    const ctx = canvas.getContext('2d');
    const amber = makeSprite('#FFB340', 'rgba(255,159,10,A)');
    const cyan = makeSprite('#9BE3FF', 'rgba(100,210,255,A)');
    let raf = 0;

    const draw = (now) => {
      const s = state.current;
      const dpr = Math.min(2, window.devicePixelRatio || 1);
      const w = canvas.clientWidth;
      const h = canvas.clientHeight;
      if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
        canvas.width = Math.round(w * dpr);
        canvas.height = Math.round(h * dpr);
      }
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, w, h);
      const pw = w - PAD.left - PAD.right;
      const ph = h - PAD.top - PAD.bottom;
      const yOf = (r) => PAD.top + ph * (1 - scale(r));

      s.shown += reduced ? s.threshold - s.shown : (s.threshold - s.shown) * 0.16;
      const ty = yOf(s.shown);
      const zone = ctx.createLinearGradient(0, PAD.top, 0, ty);
      zone.addColorStop(0, 'rgba(255,159,10,0.13)');
      zone.addColorStop(1, 'rgba(255,159,10,0.02)');
      ctx.fillStyle = zone;
      ctx.fillRect(PAD.left, PAD.top, pw, Math.max(0, ty - PAD.top));

      ctx.font = '11px Inter, -apple-system, system-ui, sans-serif';
      ctx.textBaseline = 'middle';
      ctx.textAlign = 'right';
      for (const t of TICKS) {
        const y = Math.round(yOf(t)) + 0.5;
        ctx.strokeStyle = t === 0 ? 'rgba(255,255,255,0.14)' : 'rgba(255,255,255,0.06)';
        ctx.beginPath();
        ctx.moveTo(PAD.left, y);
        ctx.lineTo(w - PAD.right, y);
        ctx.stroke();
        ctx.fillStyle = 'rgba(235,235,245,0.6)';
        ctx.fillText(String(t), PAD.left - 10, y);
      }
      ctx.setLineDash([6, 5]);
      ctx.strokeStyle = 'rgba(255,159,10,0.9)';
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      ctx.moveTo(PAD.left, ty);
      ctx.lineTo(w - PAD.right, ty);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.lineWidth = 1;
      ctx.textAlign = 'left';
      ctx.fillStyle = 'rgba(235,235,245,0.6)';
      ctx.fillText('60 sec ago', PAD.left, h - 10);
      ctx.textAlign = 'right';
      ctx.fillText('Now', w - PAD.right, h - 10);

      const pts = points.current;
      let selectedSpot = null;
      const placed = [];
      for (let i = 0; i < pts.length; i++) {
        const p = pts[i];
        const age = now - p.at;
        if (age > WINDOW_MS || age < -1000) continue;
        const x = PAD.left + pw * (1 - Math.max(0, age) / WINDOW_MS);
        const y = yOf(p.risk);
        const flagged = p.status === 'held' || p.status === 'rejected';
        const grow = reduced ? 1 : Math.min(1, (now - p.born) / 320);
        const ease = 1 - Math.pow(1 - grow, 3);
        const size = (flagged ? 34 : 22) * (0.35 + 0.65 * ease) * (p.id === s.hover ? 1.35 : 1);
        ctx.globalAlpha = 0.3 + 0.7 * (1 - Math.max(0, age) / WINDOW_MS);
        ctx.drawImage(flagged ? amber : cyan, x - size / 2, y - size / 2, size, size);
        placed.push({ id: p.id, x, y });
        if (p.id === s.selectedId) selectedSpot = { x, y };
      }
      ctx.globalAlpha = 1;
      if (selectedSpot) {
        ctx.strokeStyle = '#FFFFFF';
        ctx.lineWidth = 2;
        ctx.beginPath();
        ctx.arc(selectedSpot.x, selectedSpot.y, 9, 0, Math.PI * 2);
        ctx.stroke();
        ctx.lineWidth = 1;
      }
      s.placed = placed;
      raf = requestAnimationFrame(draw);
    };
    raf = requestAnimationFrame(draw);
    return () => cancelAnimationFrame(raf);
  }, [points, reduced]);

  const nearest = (event) => {
    const rect = canvasRef.current.getBoundingClientRect();
    const mx = event.clientX - rect.left;
    const my = event.clientY - rect.top;
    let best = null;
    let bestD = 14 * 14;
    for (const p of state.current.placed || []) {
      const d = (p.x - mx) ** 2 + (p.y - my) ** 2;
      if (d < bestD) {
        bestD = d;
        best = p;
      }
    }
    return best;
  };

  const onMove = (event) => {
    const hit = nearest(event);
    state.current.hover = hit ? hit.id : null;
    const t = hit && lookup(hit.id);
    setTip(t ? { x: hit.x, y: hit.y, t } : null);
  };

  const onClick = (event) => {
    const hit = nearest(event);
    const t = hit && lookup(hit.id);
    if (t) onPick(t);
  };

  return (
    <div className="stream-canvas-wrap">
      <canvas
        ref={canvasRef}
        className="stream-canvas"
        onMouseMove={onMove}
        onMouseLeave={() => {
          state.current.hover = null;
          setTip(null);
        }}
        onClick={onClick}
        role="img"
        aria-label="Live chart of payments by risk score over the last minute. Payments above the dashed line are held for review."
      />
      {tip && (
        <div className="stream-tip" style={{ left: tip.x, top: tip.y }}>
          <strong>{tip.t.to.name}</strong>
          <span>
            {money(tip.t.amount_cents)} · risk {riskText(tip.t.risk)}
          </span>
        </div>
      )}
    </div>
  );
}
