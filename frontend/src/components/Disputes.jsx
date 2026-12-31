import { AnimatePresence, motion } from 'framer-motion';
import { count, money } from '../format';
import { spring, usePrefersReducedMotion } from '../motion';

export default function Disputes({ disputes, stats, settings, onPick }) {
  const reduced = usePrefersReducedMotion();
  const fee = settings.chargeback_fee_cents ?? 0;
  const wait = Math.round(settings.chargeback_after_seconds ?? 30);
  return (
    <section className="card disputes" aria-labelledby="disputes-title">
      <div className="card-head">
        <h2 id="disputes-title">Refunds and chargebacks</h2>
      </div>
      <p className="muted small">
        A fraud that gets through comes back as a chargeback about {wait} seconds later (weeks, in real life), and the merchant pays a {money(fee)} fee. Payments are never edited:
        new transfers send the money back.
      </p>
      <div className="mini-stats">
        <div>
          <span className="stat-num num">{money(stats?.refunded_cents)}</span>
          <span className="muted small">Refunded · {count(stats?.refunds)}</span>
        </div>
        <div>
          <span className="stat-num num amber">{money(stats?.charged_back_cents)}</span>
          <span className="muted small">Charged back · {count(stats?.chargebacks)}</span>
        </div>
        <div>
          <span className="stat-num num">{money(stats?.chargeback_fees_cents)}</span>
          <span className="muted small">Fees paid</span>
        </div>
      </div>
      {disputes.length === 0 ? (
        <div className="empty">Nothing yet. Refund a posted payment, or wait for a missed fraud to come back.</div>
      ) : (
        <ul className="dispute-list">
          <AnimatePresence initial={false} mode="popLayout">
            {disputes.slice(0, 6).map((d) => {
              const chargeback = d.kind === 'chargeback';
              return (
                <motion.li
                  key={d.id}
                  layout={!reduced}
                  initial={reduced ? false : { opacity: 0, y: -10 }}
                  animate={{ opacity: 1, y: 0 }}
                  exit={{ opacity: 0 }}
                  transition={spring}
                >
                  <button type="button" className="dispute-row" onClick={() => onPick(d.parent_id)}>
                    <span className={`pill ${chargeback ? 'tone-amber' : 'tone-blue'}`}>{chargeback ? 'Chargeback' : 'Refund'}</span>
                    <span className="feed-main">
                      <span className="feed-title">
                        {d.from.name} → {d.to.name}
                      </span>
                      <span className="muted small">
                        Payment #{d.parent_id}
                        {chargeback ? ` · plus ${money(d.fee_cents || fee)} fee` : ''}
                      </span>
                    </span>
                    <span className="num strong">{money(d.amount_cents)}</span>
                  </button>
                </motion.li>
              );
            })}
          </AnimatePresence>
        </ul>
      )}
    </section>
  );
}
