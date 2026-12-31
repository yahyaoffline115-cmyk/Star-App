import { AnimatePresence, motion } from 'framer-motion';
import { count, money, risk } from '../format';
import { spring, usePrefersReducedMotion } from '../motion';

export default function ReviewQueue({ queue, waiting, onPick, onReview, selectedId }) {
  const reduced = usePrefersReducedMotion();
  const total = Math.max(waiting ?? 0, queue.length);
  return (
    <section className="card queue" aria-labelledby="queue-title">
      <div className="card-head">
        <h2 id="queue-title">Review queue</h2>
        <span className="pill tone-amber">{count(total)} waiting</span>
      </div>
      <p className="muted small">Held payments move no money until someone approves them.</p>
      {queue.length === 0 ? (
        <div className="empty">Nothing waiting. Send a fraud attempt to see one land here.</div>
      ) : (
        <ul className="queue-list">
          <AnimatePresence initial={false} mode="popLayout">
            {queue.slice(0, 6).map((t) => (
              <motion.li
                key={t.id}
                layout={!reduced}
                initial={reduced ? false : { opacity: 0, x: -16 }}
                animate={{ opacity: 1, x: 0 }}
                exit={reduced ? { opacity: 0 } : { opacity: 0, x: 40 }}
                transition={spring}
                className={t.id === selectedId ? 'queue-row is-selected' : 'queue-row'}
              >
                <button type="button" className="queue-pick" onClick={() => onPick(t)}>
                  <span className="risk-chip tone-amber">{risk(t.risk)}</span>
                  <span className="feed-main">
                    <span className="feed-title">
                      {t.from.name} → {t.to.name}
                    </span>
                    <span className="muted small num">{money(t.amount_cents)}</span>
                  </span>
                </button>
                <div className="queue-actions">
                  <button type="button" className="btn btn-small btn-primary" onClick={() => onReview(t.id, true)}>
                    Approve
                  </button>
                  <button type="button" className="btn btn-small btn-glass" onClick={() => onReview(t.id, false)}>
                    Reject
                  </button>
                </div>
              </motion.li>
            ))}
          </AnimatePresence>
        </ul>
      )}
    </section>
  );
}
