import { AnimatePresence, motion } from 'framer-motion';
import { STATUS, money, risk } from '../format';
import { spring, usePrefersReducedMotion } from '../motion';

export default function Feed({ feed, selectedId, onPick }) {
  const reduced = usePrefersReducedMotion();
  return (
    <section className="card feed" aria-labelledby="feed-title">
      <div className="card-head">
        <h2 id="feed-title">Payments</h2>
        <span className="muted">Newest first. Pick one to see why.</span>
      </div>
      <div className="feed-cols muted" aria-hidden="true">
        <span>Risk</span>
        <span>Payment</span>
        <span className="right">Amount</span>
        <span className="right">Decision</span>
      </div>
      <ul className="feed-list">
        <AnimatePresence initial={false} mode="popLayout">
          {feed.map((t) => {
            const s = STATUS[t.status] || STATUS.posted;
            return (
              <motion.li
                key={t.id}
                layout={!reduced}
                initial={reduced ? false : { opacity: 0, y: -14, scale: 0.98 }}
                animate={{ opacity: 1, y: 0, scale: 1 }}
                exit={reduced ? { opacity: 0 } : { opacity: 0, scale: 0.98 }}
                transition={spring}
              >
                <button
                  type="button"
                  className={t.id === selectedId ? 'feed-row is-selected' : 'feed-row'}
                  aria-pressed={t.id === selectedId}
                  onClick={() => onPick(t)}
                >
                  <span className={`risk-chip tone-${s.tone}`}>{risk(t.risk)}</span>
                  <span className="feed-main">
                    <span className="feed-title">{t.to.name}</span>
                    <span className="muted small">
                      {t.from.name} · #{t.id}
                    </span>
                  </span>
                  <span className="right num strong">{money(t.amount_cents)}</span>
                  <span className={`pill tone-${s.tone}`}>{s.label}</span>
                </button>
              </motion.li>
            );
          })}
        </AnimatePresence>
      </ul>
    </section>
  );
}
