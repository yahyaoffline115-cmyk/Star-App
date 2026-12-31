import { motion } from 'framer-motion';
import { usePrefersReducedMotion } from '../motion';

/** A ring that fills to `value` (0-1). */
export default function Gauge({ value, size = 128, stroke = 10, color = '#64D2FF', children, label }) {
  const reduced = usePrefersReducedMotion();
  const r = (size - stroke) / 2;
  const c = 2 * Math.PI * r;
  const v = Math.max(0, Math.min(1, value ?? 0));
  return (
    <div className="gauge" style={{ width: size, height: size }}>
      <svg width={size} height={size} viewBox={`0 0 ${size} ${size}`} role="img" aria-label={label}>
        <circle cx={size / 2} cy={size / 2} r={r} fill="none" stroke="rgba(255,255,255,0.08)" strokeWidth={stroke} />
        <motion.circle
          cx={size / 2}
          cy={size / 2}
          r={r}
          fill="none"
          stroke={color}
          strokeWidth={stroke}
          strokeLinecap="round"
          strokeDasharray={c}
          initial={false}
          animate={{ strokeDashoffset: c * (1 - v), stroke: color }}
          transition={reduced ? { duration: 0 } : { type: 'spring', stiffness: 120, damping: 22 }}
          transform={`rotate(-90 ${size / 2} ${size / 2})`}
          style={{ opacity: v > 0 ? 1 : 0 }}
        />
      </svg>
      <div className="gauge-center">{children}</div>
    </div>
  );
}
