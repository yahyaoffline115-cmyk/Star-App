import { AnimatePresence, motion } from 'framer-motion';
import { useMemo } from 'react';
import { money } from '../format';
import { usePrefersReducedMotion } from '../motion';

const W = 640;
const H = 380;
const CENTER = { x: 300, y: 190 };
const CUSTOMER_X = 92;
const MERCHANT_X = 500;

const TONES = ['#1F6FFF', '#D35A12', '#138A75', '#9B3FD9', '#C8244C', '#0B7BA8', '#7A5A10', '#4B44D6'];

function layout(accounts) {
  const customers = accounts.filter((a) => a.kind === 'customer');
  const merchants = accounts.filter((a) => a.kind === 'merchant');
  const spots = {};
  customers.forEach((a, i) => {
    spots[a.id] = { x: CUSTOMER_X, y: 34 + (i * (H - 68)) / Math.max(1, customers.length - 1), tone: TONES[i % TONES.length] };
  });
  merchants.forEach((a, i) => {
    spots[a.id] = { x: MERCHANT_X, y: 56 + (i * (H - 112)) / Math.max(1, merchants.length - 1) };
  });
  return { customers, merchants, spots };
}

const toCenter = (a) => `M ${a.x} ${a.y} C ${a.x + 110} ${a.y}, ${CENTER.x - 110} ${CENTER.y}, ${CENTER.x} ${CENTER.y}`;
const throughCenter = (a, b) => `${toCenter(a)} C ${CENTER.x + 110} ${CENTER.y}, ${b.x - 110} ${b.y}, ${b.x} ${b.y}`;

/** Customers on the left, merchants on the right, and every payment passing through Star's check. */
export default function FlowMap({ accounts, flows }) {
  const reduced = usePrefersReducedMotion();
  const { customers, merchants, spots } = useMemo(() => layout(accounts), [accounts]);
  const active = new Set(flows.slice(0, 3).flatMap((f) => [f.from.id, f.to.id]));
  const heldNow = flows.slice(0, 2).some((f) => f.status === 'held');

  return (
    <svg className="flowmap" viewBox={`0 0 ${W} ${H}`} role="img" aria-label="Payments flowing from customers through Star's fraud check to merchants">
      <defs>
        <linearGradient id="flowBlue" x1="0" y1="0" x2="1" y2="0">
          <stop offset="0%" stopColor="#4DA3FF" stopOpacity="0.15" />
          <stop offset="45%" stopColor="#4DA3FF" stopOpacity="0.95" />
          <stop offset="100%" stopColor="#9B8CFF" stopOpacity="0.95" />
        </linearGradient>
        <radialGradient id="hub" cx="50%" cy="35%" r="70%">
          <stop offset="0%" stopColor="#5B9DFF" />
          <stop offset="100%" stopColor="#4B2FC9" />
        </radialGradient>
      </defs>

      <AnimatePresence initial={false}>
        {flows.map((f) => {
          const a = spots[f.from.id];
          const b = spots[f.to.id];
          if (!a || !b) return null;
          const held = f.status === 'held';
          return (
            <motion.path
              key={f.flowKey}
              d={held ? toCenter(a) : throughCenter(a, b)}
              fill="none"
              stroke={held ? '#FF9F0A' : 'url(#flowBlue)'}
              strokeWidth={held ? 2.5 : 2}
              strokeLinecap="round"
              initial={reduced ? { pathLength: 1, opacity: 0.9 } : { pathLength: 0, opacity: 1 }}
              animate={reduced ? { pathLength: 1, opacity: 0.9 } : { pathLength: 1, opacity: [1, 1, 0.18] }}
              exit={{ opacity: 0, transition: { duration: 0.4 } }}
              transition={{ pathLength: { duration: held ? 0.6 : 1.0, ease: [0.3, 0.7, 0.2, 1] }, opacity: { duration: 2.6, times: [0, 0.6, 1] } }}
            />
          );
        })}
      </AnimatePresence>

      <AnimatePresence>
        {heldNow && !reduced && (
          <motion.circle
            key={flows[0] && flows[0].flowKey}
            cx={CENTER.x}
            cy={CENTER.y}
            fill="none"
            stroke="#FF9F0A"
            strokeWidth="2"
            initial={{ r: 34, opacity: 0.9 }}
            animate={{ r: 62, opacity: 0 }}
            exit={{ opacity: 0 }}
            transition={{ duration: 1.1, ease: 'easeOut' }}
          />
        )}
      </AnimatePresence>

      <g>
        <circle cx={CENTER.x} cy={CENTER.y} r="36" fill="url(#hub)" stroke="rgba(255,255,255,0.25)" strokeWidth="2" />
        <path
          d={`M ${CENTER.x} ${CENTER.y - 17} l 5 11 12.2 1.4 -9.1 8.3 2.6 12 -10.7 -6 -10.7 6 2.6 -12 -9.1 -8.3 12.2 -1.4 z`}
          fill="#FFFFFF"
        />
        <text x={CENTER.x} y={CENTER.y + 58} textAnchor="middle" className="fm-hub-label">
          Star checks every payment
        </text>
      </g>

      {customers.map((c) => {
        const s = spots[c.id];
        return (
          <g key={c.id} className={active.has(c.id) ? 'fm-node is-active' : 'fm-node'}>
            <circle cx={s.x} cy={s.y} r="13" fill={s.tone} stroke="rgba(255,255,255,0.22)" strokeWidth="1.5" />
            <text x={s.x} y={s.y + 0.5} textAnchor="middle" dominantBaseline="middle" className="fm-initial">
              {c.name[0]}
            </text>
            <text x={s.x - 22} y={s.y - 5} textAnchor="end" className="fm-name">
              {c.name}
            </text>
            <text x={s.x - 22} y={s.y + 9} textAnchor="end" className="fm-balance">
              {money(c.balance_cents, { compact: true })}
            </text>
          </g>
        );
      })}

      {merchants.map((m) => {
        const s = spots[m.id];
        return (
          <g key={m.id} className={active.has(m.id) ? 'fm-node is-active' : 'fm-node'}>
            <rect x={s.x - 12} y={s.y - 12} width="24" height="24" rx="7" fill="rgba(255,255,255,0.1)" stroke="rgba(255,255,255,0.22)" />
            <path d={`M ${s.x - 5} ${s.y - 1} h 10 l -1 6 h -8 z M ${s.x - 3} ${s.y - 1} v -2 a 3 3 0 0 1 6 0 v 2`} fill="none" stroke="#F5F5F7" strokeWidth="1.4" strokeLinejoin="round" />
            <text x={s.x + 22} y={s.y - 5} className="fm-name">
              {m.name}
            </text>
            <text x={s.x + 22} y={s.y + 9} className="fm-balance">
              {money(m.balance_cents, { compact: true })}
            </text>
          </g>
        );
      })}
    </svg>
  );
}
