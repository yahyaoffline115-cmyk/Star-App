import { motion } from 'framer-motion';
import { useState } from 'react';
import { KIND, STATUS, featureLabel, hourOfDay, money, risk } from '../format';
import { usePrefersReducedMotion } from '../motion';
import Gauge from './Gauge';

function verdict(t) {
  if (t.label_fraud == null) return null;
  const flagged =
    t.status === 'held' || t.reason === 'blocked_by_rule' || t.review_decision === 'rejected' || t.review_decision === 'approved';
  if (t.label_fraud && flagged) return { text: 'In the dataset this was fraud, so Star caught it.', tone: 'good' };
  if (t.label_fraud) return { text: 'In the dataset this was fraud, and it slipped through.', tone: 'bad' };
  if (flagged) return { text: 'In the dataset this was a real customer, so this hold is a false alarm.', tone: 'meh' };
  return { text: 'In the dataset this was a real customer, so letting it through was right.', tone: 'good' };
}

function explain(t, threshold) {
  const score = risk(t.risk);
  const rule = t.rule?.name;
  if (t.review_decision) return `A reviewer ${t.review_decision} it.`;
  if (t.reason === 'blocked_by_rule') return `Blocked by the rule "${rule}". No money moved.`;
  if (t.reason === 'rule_review') return `Matched the rule "${rule}", so it waits for a person whatever the score.`;
  if (t.reason === 'allowed_by_rule') return `Allowed by the rule "${rule}", so it posted even with a score of ${score}.`;
  if (t.status === 'held') return `Score ${score} is at or above the line of ${Math.round(threshold)}, so nothing moved yet.`;
  if (t.status === 'declined') return `${t.from.name} didn't have enough money.`;
  return `Score ${score} is under the line of ${Math.round(threshold)}, so it posted instantly.`;
}

function Refunds({ t, detail, onRefund }) {
  const [amount, setAmount] = useState('');
  const [busy, setBusy] = useState(false);
  const mine = detail && detail.id === t.id ? detail : null;
  const left = mine ? mine.refundable_cents : null;
  const cents = amount ? Math.round(Number(amount) * 100) : null;
  const submit = async (e) => {
    e.preventDefault();
    if (busy || (cents != null && !(cents > 0))) return;
    setBusy(true);
    const ok = await onRefund(t.id, cents);
    setBusy(false);
    if (ok) setAmount('');
  };
  return (
    <div className="refunds">
      <div className="refunds-head">
        <h3>Refunds</h3>
        <span className="muted small">{left == null ? 'Checking…' : left > 0 ? `${money(left)} can still go back` : 'Fully returned to the customer'}</span>
      </div>
      {mine && mine.reversals.length > 0 && (
        <ul className="refund-history">
          {mine.reversals.map((r) => (
            <li key={r.id}>
              <span className={r.kind === 'refund' ? 'strong' : 'strong amber'}>{KIND[r.kind] || r.kind}</span>
              <span className="muted small">{r.kind === 'chargeback_fee' ? `${r.from.name} pays the card network` : `${r.from.name} → ${r.to.name}`}</span>
              <span className="num">{money(r.amount_cents)}</span>
            </li>
          ))}
        </ul>
      )}
      {left > 0 && (
        <form className="refund-form" onSubmit={submit}>
          <input
            aria-label="Refund amount in dollars, empty for all of it"
            type="number"
            inputMode="decimal"
            min="0.01"
            step="0.01"
            max={left / 100}
            placeholder={`All ${money(left)}`}
            value={amount}
            onChange={(e) => setAmount(e.target.value)}
          />
          <button type="submit" className="btn btn-small btn-glass" disabled={busy}>
            {cents ? `Refund ${money(cents)}` : 'Refund all'}
          </button>
        </form>
      )}
    </div>
  );
}

export default function PaymentDetail({ t, detail, threshold, onReview, onRefund }) {
  const reduced = usePrefersReducedMotion();
  if (!t) {
    return (
      <section className="card detail" aria-labelledby="detail-title">
        <h2 id="detail-title" className="eyebrow-title">Payment details</h2>
        <p className="muted">Pick a payment to see why it scored the way it did.</p>
      </section>
    );
  }
  const s = STATUS[t.status] || STATUS.posted;
  const held = t.status === 'held';
  const maxImpact = Math.max(1, ...t.reasons.map((r) => Math.abs(r.impact)));
  const v = verdict(t);
  return (
    <section className="card detail" aria-labelledby="detail-title">
      <div className="detail-top">
        <div className="detail-id">
          <h2 id="detail-title" className="eyebrow-title">
            Payment #{t.id}
          </h2>
          <span className="detail-merchant">{t.to.name}</span>
          <span className="detail-amount num">{money(t.amount_cents)}</span>
          <span className="muted small">
            From {t.from.name}
            {t.hour != null ? ` · ${hourOfDay(t.hour)}` : ''}
            {t.latency_ms != null ? ` · decided in ${t.latency_ms.toFixed(1)} ms` : ''}
          </span>
        </div>
        <Gauge value={(t.risk ?? 0) / 100} color={held || t.status === 'rejected' ? '#FF9F0A' : '#64D2FF'} label={`Risk score ${risk(t.risk)} out of 100`}>
          <span className="gauge-value num">{risk(t.risk)}</span>
          <span className="muted small">Risk score</span>
        </Gauge>
      </div>

      <div className={`decision tone-${s.tone}`}>
        <div className="decision-text">
          <strong>{s.label}</strong>
          <span>{explain(t, threshold)}</span>
          {v && <span className={`verdict verdict-${v.tone}`}>{v.text}</span>}
        </div>
        {held && (
          <div className="decision-actions">
            <button type="button" className="btn btn-primary" onClick={() => onReview(t.id, true)}>
              Approve
            </button>
            <button type="button" className="btn btn-glass" onClick={() => onReview(t.id, false)}>
              Reject
            </button>
          </div>
        )}
      </div>

      {t.kind === 'card_payment' && t.status === 'posted' && <Refunds key={t.id} t={t} detail={detail} onRefund={onRefund} />}

      <div className="reasons">
        <h3>Why this score</h3>
        <ul>
          {t.reasons.map((r) => {
            const label = featureLabel(r);
            const up = r.impact >= 0;
            return (
              <li key={r.feature}>
                <div className="reason-row">
                  <span>
                    {label.name} <span className="muted small">{label.detail}</span>
                  </span>
                  <span className={up ? 'effect up' : 'effect down'}>{up ? 'Raises risk' : 'Lowers risk'}</span>
                </div>
                <div className="bar-track">
                  <motion.div
                    className={up ? 'bar-fill up' : 'bar-fill down'}
                    initial={false}
                    animate={{ width: `${Math.max(4, (Math.abs(r.impact) / maxImpact) * 100)}%` }}
                    transition={reduced ? { duration: 0 } : { type: 'spring', stiffness: 160, damping: 24 }}
                  />
                </div>
              </li>
            );
          })}
        </ul>
        <p className="muted small">Signals V1 to V28 come from the bank already anonymized, so only their effect can be shown.</p>
      </div>
    </section>
  );
}
